"""
main.py - Golf Rival REST API
Start with: uvicorn main:app --reload
"""

import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

DB_FILE = Path(__file__).parent / "golf.db"

app = FastAPI(
    title="Golf Rival Stats API",
    description="Nordeus Job Fair 2026 — Data Engineering Challenge",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@contextmanager
def get_db():
    if not DB_FILE.exists():
        raise HTTPException(
            status_code=503,
            detail="Database not initialised. Run: python ingest.py",
        )
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


# ─────────────────────────── /user-stats ─────────────────────────────────────

@app.get("/user-stats", summary="Get player statistics")
def user_stats(
    countries: Optional[list[str]] = Query(None, description="Filter by country codes"),
    oss: Optional[list[str]]       = Query(None, alias="os", description="Filter by session OS (iOS / Android)"),
):
    """
    Returns per-user statistics ordered by total_playtime descending.

    - **countries**: optional list of country codes (e.g. SRB, DEU)
    - **os**: optional list of OS names (iOS, Android) — applied to sessions, not registration
    """
    with get_db() as conn:
        # ── base user filter ──────────────────────────────────────────────────
        user_where = "1=1"
        user_params: list = []
        if countries:
            placeholders = ",".join("?" * len(countries))
            user_where += f" AND u.country IN ({placeholders})"
            user_params.extend(countries)

        # ── session OS filter ─────────────────────────────────────────────────
        os_where = "1=1"
        os_params: list = []
        if oss:
            placeholders = ",".join("?" * len(oss))
            os_where += f" AND s.device_os IN ({placeholders})"
            os_params.extend(oss)

        # ── total playtime per user (filtered sessions) ───────────────────────
        playtime_sql = f"""
            SELECT s.user_id,
                   SUM(s.end_ts - s.start_ts) AS total_playtime,
                   COUNT(*)                    AS session_count
            FROM sessions s
            WHERE {os_where}
            GROUP BY s.user_id
        """

        # ── matches per user (only sessions matching OS filter apply) ─────────
        # We pair matches with sessions: a match is attributed to a session if
        # the match ended within the session window of the player.
        # For simplicity (and per spec: "statistics achieved during sessions
        # played on the specified OS"), we count matches whose end_ts falls
        # within at least one qualifying session of that player.

        if oss:
            os_ph = ",".join("?" * len(oss))
            os_match_filter = f"""
                AND EXISTS (
                    SELECT 1 FROM sessions s2
                    WHERE s2.user_id = player_id
                      AND s2.device_os IN ({os_ph})
                      AND m.end_ts BETWEEN s2.start_ts AND s2.end_ts + 120
                )
            """
            os_match_params = oss
        else:
            os_match_filter = ""
            os_match_params = []

        match_stats_sql = f"""
            WITH player_matches AS (
                SELECT player1_id AS player_id, map_id,
                       COALESCE(p1_outcome, 0.5) AS outcome, end_ts
                FROM matches
                UNION ALL
                SELECT player2_id, map_id,
                       COALESCE(p2_outcome, 0.5), end_ts
                FROM matches
            )
            SELECT player_id,
                   COUNT(*)           AS total_matches,
                   SUM(outcome)       AS total_wins,
                   SUM(outcome)*1.0/COUNT(*) AS total_win_ratio
            FROM player_matches m
            WHERE 1=1 {os_match_filter}
            GROUP BY player_id
        """

        # ── favorite map per user ─────────────────────────────────────────────
        fav_map_sql = f"""
            WITH player_matches AS (
                SELECT player1_id AS player_id, map_id,
                       COALESCE(p1_outcome, 0.5) AS outcome, end_ts
                FROM matches
                UNION ALL
                SELECT player2_id, map_id,
                       COALESCE(p2_outcome, 0.5), end_ts
                FROM matches
            ),
            map_stats AS (
                SELECT player_id, map_id,
                       COUNT(*)          AS cnt,
                       SUM(outcome)*1.0/COUNT(*) AS win_ratio
                FROM player_matches m
                WHERE 1=1 {os_match_filter}
                GROUP BY player_id, map_id
            ),
            ranked AS (
                SELECT ms.*, mp.map_name,
                       ROW_NUMBER() OVER (
                           PARTITION BY player_id
                           ORDER BY win_ratio DESC, cnt DESC
                       ) AS rn
                FROM map_stats ms
                JOIN maps mp ON mp.map_id = ms.map_id
            )
            SELECT player_id, map_name AS fav_map, win_ratio AS fav_map_win_ratio
            FROM ranked WHERE rn = 1
        """

        # ── avg matches per session ───────────────────────────────────────────
        avg_matches_sql = f"""
            WITH player_matches AS (
                SELECT player1_id AS player_id, end_ts FROM matches
                UNION ALL
                SELECT player2_id, end_ts FROM matches
            ),
            session_match_counts AS (
                SELECT s.session_id, s.user_id, COUNT(pm.player_id) AS match_cnt
                FROM sessions s
                LEFT JOIN player_matches pm
                    ON pm.player_id = s.user_id
                    AND pm.end_ts BETWEEN s.start_ts AND s.end_ts + 120
                WHERE {os_where}
                GROUP BY s.session_id, s.user_id
            )
            SELECT user_id,
                   ROUND(AVG(match_cnt), 4) AS avg_matches_per_session
            FROM session_match_counts
            GROUP BY user_id
        """

        # ── assemble ──────────────────────────────────────────────────────────
        playtime_rows = conn.execute(playtime_sql, os_params).fetchall()
        if not playtime_rows:
            return []

        user_ids_with_sessions = [r["user_id"] for r in playtime_rows]

        # UNION ALL has 2 branches, each with EXISTS needing os_match_params
        match_stats = {
            r["player_id"]: r
            for r in conn.execute(
                match_stats_sql, os_match_params
            ).fetchall()
        }

        fav_maps = {
            r["player_id"]: r
            for r in conn.execute(
                fav_map_sql, os_match_params
            ).fetchall()
        }

        avg_matches = {
            r["user_id"]: r["avg_matches_per_session"]
            for r in conn.execute(avg_matches_sql, os_params).fetchall()
        }

        # fetch user info
        placeholders = ",".join("?" * len(user_ids_with_sessions))
        extra_where = ""
        extra_params: list = list(user_ids_with_sessions)
        if countries:
            cph = ",".join("?" * len(countries))
            extra_where = f" AND u.country IN ({cph})"
            extra_params.extend(countries)

        users = {
            r["user_id"]: r
            for r in conn.execute(
                f"SELECT user_id, username, country, registration_date FROM users u "
                f"WHERE u.user_id IN ({placeholders}){extra_where}",
                extra_params,
            ).fetchall()
        }

        results = []
        for pt_row in playtime_rows:
            uid = pt_row["user_id"]
            if uid not in users:
                continue  # filtered out by country

            u  = users[uid]
            ms = match_stats.get(uid)
            fm = fav_maps.get(uid)

            results.append({
                "username":             u["username"],
                "country":              u["country"],
                "fav_map":              fm["fav_map"] if fm else None,
                "fav_map_win_ratio":    round(fm["fav_map_win_ratio"], 4) if fm else None,
                "total_playtime":       pt_row["total_playtime"],
                "total_win_ratio":      round(ms["total_win_ratio"], 4) if ms else None,
                "avg_matches_per_session": avg_matches.get(uid),
                "registration_date":    u["registration_date"],
            })

        results.sort(key=lambda r: r["total_playtime"], reverse=True)
        return results


# ─────────────────────────── /map-stats/{map_name} ───────────────────────────

@app.get("/map-stats/{map_name}", summary="Get map statistics by date")
def map_stats(
    map_name:  str,
    date_from: Optional[str] = Query(None, description="Start date YYYY-MM-DD (inclusive)"),
    date_to:   Optional[str] = Query(None, description="End date YYYY-MM-DD (inclusive)"),
):
    """
    Returns per-day statistics for a specific map, ordered by date descending.

    - **map_name**: name of the golf map (e.g. Lake, Inferno)
    - **date_from**: optional lower bound (inclusive)
    - **date_to**: optional upper bound (inclusive)
    """
    with get_db() as conn:
        map_row = conn.execute(
            "SELECT map_id, map_name FROM maps WHERE LOWER(map_name) = LOWER(?)",
            (map_name,),
        ).fetchone()
        if not map_row:
            raise HTTPException(status_code=404, detail=f"Map '{map_name}' not found")

        map_id   = map_row["map_id"]
        map_display = map_row["map_name"]

        # parse date filters → unix timestamps (day boundaries UTC)
        def date_to_ts(d_str: str, end_of_day: bool = False) -> int:
            d = date.fromisoformat(d_str)
            dt = datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc) if end_of_day \
                 else datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=timezone.utc)
            return int(dt.timestamp())

        ts_from = date_to_ts(date_from) if date_from else None
        ts_to   = date_to_ts(date_to, end_of_day=True) if date_to else None

        # build WHERE clause
        where_clauses = ["map_id = ?"]
        params: list = [map_id]
        if ts_from:
            where_clauses.append("end_ts >= ?")
            params.append(ts_from)
        if ts_to:
            where_clauses.append("end_ts <= ?")
            params.append(ts_to)
        where = " AND ".join(where_clauses)

        # ── per-day match stats ───────────────────────────────────────────────
        daily_sql = f"""
            SELECT
                DATE(end_ts, 'unixepoch') AS match_date,
                COUNT(*) AS match_cnt,
                AVG(
                    CASE WHEN start_ts IS NOT NULL
                         THEN end_ts - start_ts
                         ELSE NULL END
                ) AS avg_playtime
            FROM matches
            WHERE {where}
            GROUP BY match_date
            ORDER BY match_date DESC
        """
        daily_rows = conn.execute(daily_sql, params).fetchall()

        if not daily_rows:
            return []

        # all dates in result
        all_dates = [r["match_date"] for r in daily_rows]
        min_date = min(all_dates)

        # ── best player up to and including each date ─────────────────────────
        # We compute cumulative wins/matches per player for each result date.
        # To avoid N queries, we fetch all match outcomes for this map up to ts_to
        # and compute per-date in Python.

        all_matches_sql = f"""
            WITH pm AS (
                SELECT player1_id AS player_id,
                       COALESCE(p1_outcome, 0.5) AS outcome,
                       DATE(end_ts, 'unixepoch') AS match_date
                FROM matches WHERE map_id = ? {f'AND end_ts >= ?' if ts_from else ''}
                UNION ALL
                SELECT player2_id,
                       COALESCE(p2_outcome, 0.5),
                       DATE(end_ts, 'unixepoch')
                FROM matches WHERE map_id = ? {f'AND end_ts >= ?' if ts_from else ''}
            )
            SELECT pm.player_id, pm.match_date, pm.outcome, u.username
            FROM pm
            JOIN users u ON u.user_id = pm.player_id
            ORDER BY pm.match_date
        """
        if ts_from:
            am_params = [map_id, ts_from, map_id, ts_from]
        else:
            am_params = [map_id, map_id]

        all_match_rows = conn.execute(all_matches_sql, am_params).fetchall()

        # group by player: running totals keyed by date
        from collections import defaultdict
        player_wins:    dict[str, float] = defaultdict(float)
        player_matches: dict[str, int]   = defaultdict(int)
        player_username: dict[str, str]  = {}

        # sort all match rows by date
        sorted_matches = sorted(all_match_rows, key=lambda r: r["match_date"])

        # build a mapping: date → best player (cumulative up to that date)
        result_date_set = set(all_dates)

        # We iterate day by day; when we hit a result date, record best player
        def best_player_at(pw, pm_cnt, pu) -> Optional[str]:
            if not pm_cnt:
                return None
            best = max(pm_cnt.keys(), key=lambda pid: pw[pid] / pm_cnt[pid])
            return pu.get(best)

        date_best: dict[str, Optional[str]] = {}
        mi = 0
        n  = len(sorted_matches)

        # get sorted unique dates from matches (≤ ts_to)
        # We need cumulative up to AND INCLUDING each result date.
        # For ts_to filtered: sorted_matches already excludes future dates.
        for target_date in sorted(result_date_set):
            # consume all matches up to target_date
            while mi < n and sorted_matches[mi]["match_date"] <= target_date:
                row = sorted_matches[mi]
                pid = row["player_id"]
                player_wins[pid]    += row["outcome"]
                player_matches[pid] += 1
                player_username[pid] = row["username"]
                mi += 1
            date_best[target_date] = best_player_at(
                player_wins, player_matches, player_username
            )

        # ── assemble response ─────────────────────────────────────────────────
        results = []
        for row in daily_rows:
            d = row["match_date"]
            results.append({
                "date":                 d,
                "avg_playtime":         round(row["avg_playtime"], 2) if row["avg_playtime"] else None,
                "best_player_username": date_best.get(d),
                "match_cnt":            row["match_cnt"],
            })

        return results


# ─────────────────────────── health check ────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok"}
