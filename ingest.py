"""
ingest.py - Reads, cleans, and loads events.jsonl + maps.jsonl into SQLite.
Run once before starting the API: python ingest.py
"""

import json
import sqlite3
import logging
from pathlib import Path
from collections import defaultdict

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
log = logging.getLogger(__name__)

EVENTS_FILE = Path(__file__).parent / "events.jsonl"
MAPS_FILE   = Path(__file__).parent / "maps.jsonl"
DB_FILE     = Path(__file__).parent / "golf.db"

VALID_OS     = {"iOS", "Android"}
VALID_STATES = {"started", "in_progress", "ended"}
VALID_OUTCOMES = {0.0, 0.5, 1.0}
PING_INTERVAL  = 120  # seconds


# ─────────────────────────── helpers ────────────────────────────────────────

def load_jsonl(path: Path) -> list[dict]:
    rows = []
    with open(path) as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                log.warning("Skipping invalid JSON on line %d: %s", lineno, exc)
    return rows


def validate_registration(ed: dict) -> bool:
    return (
        isinstance(ed.get("country"), str) and len(ed["country"]) > 0
        and ed.get("device_os") in VALID_OS
        and isinstance(ed.get("username"), str) and len(ed["username"]) > 0
    )


def validate_session_ping(ed: dict) -> bool:
    return (
        ed.get("state") in VALID_STATES
        and ed.get("device_os") in VALID_OS
    )


def validate_match_start(ed: dict) -> bool:
    return (
        isinstance(ed.get("map_id"), str) and len(ed["map_id"]) > 0
        and isinstance(ed.get("opponent_id"), str) and len(ed["opponent_id"]) > 0
    )


def validate_match_finish(ed: dict) -> bool:
    try:
        outcome = float(ed.get("outcome", -1))
    except (TypeError, ValueError):
        return False
    return (
        isinstance(ed.get("map_id"), str) and len(ed["map_id"]) > 0
        and isinstance(ed.get("opponent_id"), str) and len(ed["opponent_id"]) > 0
        and outcome in VALID_OUTCOMES
    )


VALIDATORS = {
    "registration":  validate_registration,
    "session_ping":  validate_session_ping,
    "match_start":   validate_match_start,
    "match_finish":  validate_match_finish,
}


# ─────────────────────────── cleaning ───────────────────────────────────────

def clean_events(raw: list[dict]) -> list[dict]:
    """
    Steps:
    1. Keep only known event types.
    2. Validate required event_data fields.
    3. Deduplicate by (id) – keep earliest timestamp.
    4. Discard registration events for a user_id that already has one
       (keep earliest).
    5. Discard match-related events referencing unknown maps.
    6. Self-match check: a user cannot be their own opponent.
    """
    known_types = set(VALIDATORS.keys())
    cleaned: list[dict] = []
    discarded = defaultdict(int)

    # ── step 1 & 2: type + field validation ──
    for ev in raw:
        et = ev.get("event_type")
        if et not in known_types:
            discarded["unknown_type"] += 1
            continue
        ed = ev.get("event_data")
        if not isinstance(ed, dict):
            discarded["missing_event_data"] += 1
            continue
        if not VALIDATORS[et](ed):
            discarded["invalid_fields"] += 1
            continue
        # must have required top-level fields
        if not (isinstance(ev.get("id"), int)
                and isinstance(ev.get("timestamp"), int)
                and isinstance(ev.get("user_id"), str)):
            discarded["missing_top_level_fields"] += 1
            continue
        cleaned.append(ev)

    # ── step 3: deduplicate by event id (keep earliest) ──
    by_id: dict[int, dict] = {}
    for ev in cleaned:
        eid = ev["id"]
        if eid not in by_id or ev["timestamp"] < by_id[eid]["timestamp"]:
            by_id[eid] = ev
    before = len(cleaned)
    cleaned = list(by_id.values())
    discarded["duplicate_event_id"] += before - len(cleaned)

    # ── step 4: one registration per user (keep earliest) ──
    first_reg: dict[str, dict] = {}
    keep = []
    for ev in cleaned:
        if ev["event_type"] == "registration":
            uid = ev["user_id"]
            if uid not in first_reg:
                first_reg[uid] = ev
                keep.append(ev)
            elif ev["timestamp"] < first_reg[uid]["timestamp"]:
                # replace with earlier
                keep.remove(first_reg[uid])
                first_reg[uid] = ev
                keep.append(ev)
            else:
                discarded["duplicate_registration"] += 1
        else:
            keep.append(ev)
    cleaned = keep

    # ── step 5: self-match check ──
    keep = []
    for ev in cleaned:
        if ev["event_type"] in ("match_start", "match_finish"):
            if ev["event_data"].get("opponent_id") == ev["user_id"]:
                discarded["self_match"] += 1
                continue
        keep.append(ev)
    cleaned = keep

    log.info("Cleaning summary: kept %d / %d events", len(cleaned), len(raw))
    for reason, cnt in discarded.items():
        log.info("  discarded[%s] = %d", reason, cnt)

    return cleaned


# ─────────────────────────── session building ────────────────────────────────

def build_sessions(events: list[dict]) -> list[dict]:
    """
    Group session_ping events per user into sessions.
    A new session starts when gap > 120 s between consecutive pings,
    OR when a 'started' state is seen after a previous session ended.

    We track sessions WITHOUT relying solely on the 'state' column —
    using the 120-second gap rule as primary signal (bonus requirement).

    Returns list of session dicts:
      {user_id, session_id, start_ts, end_ts, device_os}
    """
    # group pings by user, sorted by timestamp
    user_pings: dict[str, list[dict]] = defaultdict(list)
    for ev in events:
        if ev["event_type"] == "session_ping":
            user_pings[ev["user_id"]].append(ev)

    sessions = []
    session_id = 0

    for uid, pings in user_pings.items():
        pings.sort(key=lambda e: e["timestamp"])

        session_start = None
        session_end   = None
        session_os    = None
        prev_ts       = None

        for ping in pings:
            ts = ping["timestamp"]
            os = ping["event_data"]["device_os"]
            state = ping["event_data"]["state"]

            # determine if a new session starts here
            new_session = (
                prev_ts is None
                or (ts - prev_ts) > PING_INTERVAL
                or state == "started"
            )

            if new_session:
                # save previous session if exists
                if session_start is not None:
                    sessions.append({
                        "session_id": session_id,
                        "user_id":    uid,
                        "start_ts":   session_start,
                        "end_ts":     session_end,
                        "device_os":  session_os,
                    })
                    session_id += 1

                session_start = ts
                session_end   = ts
                session_os    = os
            else:
                session_end = ts
                # keep OS of first ping in session (registration OS may differ)

            prev_ts = ts

        # flush last session
        if session_start is not None:
            sessions.append({
                "session_id": session_id,
                "user_id":    uid,
                "start_ts":   session_start,
                "end_ts":     session_end,
                "device_os":  session_os,
            })
            session_id += 1

    log.info("Built %d sessions for %d users", len(sessions), len(user_pings))
    return sessions


# ─────────────────────────── match building ──────────────────────────────────

def build_matches(events: list[dict], valid_map_ids: set[str]) -> list[dict]:
    """
    A match is identified by the pair (min(user_id, opponent_id), max(...), map_id).
    Valid if at least one match_start + one match_finish exist collectively.

    Returns list of match dicts:
      {match_key, player1_id, player2_id, map_id,
       start_ts (or None), end_ts, p1_outcome, p2_outcome}
    """
    # group by canonical match key
    starts:  dict[tuple, list[dict]] = defaultdict(list)
    finishes: dict[tuple, list[dict]] = defaultdict(list)

    for ev in events:
        et = ev["event_type"]
        if et not in ("match_start", "match_finish"):
            continue
        ed = ev["event_data"]
        map_id = ed["map_id"]
        if map_id not in valid_map_ids:
            continue
        uid  = ev["user_id"]
        opp  = ed["opponent_id"]
        key  = (min(uid, opp), max(uid, opp), map_id)

        if et == "match_start":
            starts[key].append(ev)
        else:
            finishes[key].append(ev)

    # all candidate keys
    all_keys = set(starts) | set(finishes)

    matches = []
    invalid = 0

    for key in all_keys:
        s_list = starts.get(key, [])
        f_list = finishes.get(key, [])

        if not s_list or not f_list:
            invalid += 1
            continue  # need at least one of each

        p1, p2, map_id = key

        # match start time = earliest start event
        start_ts = min(e["timestamp"] for e in s_list) if s_list else None
        # match end time = latest finish event
        end_ts   = max(e["timestamp"] for e in f_list)

        # sanity: end must be >= start
        if start_ts and end_ts < start_ts:
            invalid += 1
            continue

        # outcomes per player from finish events
        outcomes: dict[str, float] = {}
        for ev in f_list:
            uid = ev["user_id"]
            out = float(ev["event_data"]["outcome"])
            # if duplicate finishes for same player, average them (edge case)
            if uid in outcomes:
                outcomes[uid] = (outcomes[uid] + out) / 2
            else:
                outcomes[uid] = out

        # validate outcome consistency: if both players reported, they must sum ~1
        if p1 in outcomes and p2 in outcomes:
            total = outcomes[p1] + outcomes[p2]
            if not (0.99 <= total <= 1.01):
                # inconsistent outcomes - discard
                invalid += 1
                continue

        matches.append({
            "match_key":  str(key),
            "player1_id": p1,
            "player2_id": p2,
            "map_id":     map_id,
            "start_ts":   start_ts,
            "end_ts":     end_ts,
            "p1_outcome": outcomes.get(p1),
            "p2_outcome": outcomes.get(p2),
        })

    log.info("Built %d valid matches, discarded %d invalid", len(matches), invalid)
    return matches


# ─────────────────────────── database ───────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS maps (
    map_id   TEXT PRIMARY KEY,
    map_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id           TEXT PRIMARY KEY,
    username          TEXT NOT NULL,
    country           TEXT NOT NULL,
    device_os         TEXT NOT NULL,
    registration_date TEXT NOT NULL   -- YYYY-MM-DD in UTC
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id  INTEGER PRIMARY KEY,
    user_id     TEXT NOT NULL,
    start_ts    INTEGER NOT NULL,
    end_ts      INTEGER NOT NULL,
    device_os   TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE IF NOT EXISTS matches (
    match_key  TEXT PRIMARY KEY,
    player1_id TEXT NOT NULL,
    player2_id TEXT NOT NULL,
    map_id     TEXT NOT NULL,
    start_ts   INTEGER,
    end_ts     INTEGER NOT NULL,
    p1_outcome REAL,
    p2_outcome REAL,
    FOREIGN KEY (map_id) REFERENCES maps(map_id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_user    ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_os      ON sessions(device_os);
CREATE INDEX IF NOT EXISTS idx_matches_player1  ON matches(player1_id);
CREATE INDEX IF NOT EXISTS idx_matches_player2  ON matches(player2_id);
CREATE INDEX IF NOT EXISTS idx_matches_map      ON matches(map_id);
CREATE INDEX IF NOT EXISTS idx_matches_end_ts   ON matches(end_ts);
"""


def create_db(conn: sqlite3.Connection):
    conn.executescript(SCHEMA)
    conn.commit()


def load_maps(conn: sqlite3.Connection, maps: list[dict]):
    rows = [(m["id"], m["name"]) for m in maps if "id" in m and "name" in m]
    conn.executemany(
        "INSERT OR IGNORE INTO maps (map_id, map_name) VALUES (?, ?)", rows
    )
    conn.commit()
    log.info("Loaded %d maps", len(rows))
    return {r[0] for r in rows}


def load_users(conn: sqlite3.Connection, events: list[dict]):
    from datetime import datetime, timezone
    rows = []
    for ev in events:
        if ev["event_type"] != "registration":
            continue
        ed = ev["event_data"]
        reg_date = datetime.fromtimestamp(ev["timestamp"], tz=timezone.utc).strftime("%Y-%m-%d")
        rows.append((
            ev["user_id"],
            ed["username"],
            ed["country"],
            ed["device_os"],
            reg_date,
        ))
    conn.executemany(
        "INSERT OR IGNORE INTO users (user_id, username, country, device_os, registration_date) "
        "VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    log.info("Loaded %d users", len(rows))
    return {r[0] for r in rows}


def load_sessions(conn: sqlite3.Connection, sessions: list[dict]):
    rows = [
        (s["session_id"], s["user_id"], s["start_ts"], s["end_ts"], s["device_os"])
        for s in sessions
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO sessions (session_id, user_id, start_ts, end_ts, device_os) "
        "VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    log.info("Loaded %d sessions", len(rows))


def load_matches(conn: sqlite3.Connection, matches: list[dict]):
    rows = [
        (m["match_key"], m["player1_id"], m["player2_id"], m["map_id"],
         m["start_ts"], m["end_ts"], m["p1_outcome"], m["p2_outcome"])
        for m in matches
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO matches "
        "(match_key, player1_id, player2_id, map_id, start_ts, end_ts, p1_outcome, p2_outcome) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    log.info("Loaded %d matches", len(rows))


# ─────────────────────────── main ───────────────────────────────────────────

def main():
    log.info("=== Golf Rival Data Ingestion ===")

    # 1. Load raw data
    raw_events = load_jsonl(EVENTS_FILE)
    raw_maps   = load_jsonl(MAPS_FILE)
    log.info("Loaded %d raw events, %d maps", len(raw_events), len(raw_maps))

    # 2. Clean events
    clean = clean_events(raw_events)

    # 3. Init DB
    if DB_FILE.exists():
        DB_FILE.unlink()
    conn = sqlite3.connect(DB_FILE)
    create_db(conn)

    # 4. Load maps
    valid_map_ids = load_maps(conn, raw_maps)

    # 5. Load users (from registration events)
    valid_user_ids = load_users(conn, clean)

    # 6. Filter events: only keep session/match events for registered users
    registered = {
        ev["user_id"]
        for ev in clean
        if ev["event_type"] == "registration"
    }
    clean = [
        ev for ev in clean
        if ev["event_type"] == "registration"
        or ev["user_id"] in registered
    ]

    # 7. Build and load sessions
    sessions = build_sessions(clean)
    # Only keep sessions for registered users
    sessions = [s for s in sessions if s["user_id"] in registered]
    load_sessions(conn, sessions)

    # 8. Build and load matches (only valid maps + registered players)
    matches = build_matches(clean, valid_map_ids)
    matches = [
        m for m in matches
        if m["player1_id"] in registered and m["player2_id"] in registered
    ]
    load_matches(conn, matches)

    conn.close()
    log.info("=== Ingestion complete. Database: %s ===", DB_FILE)


if __name__ == "__main__":
    main()
