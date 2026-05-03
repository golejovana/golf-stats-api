# Golf Rival Stats API

Nordeus Job Fair 2026 — Data Engineering Challenge solution.

A REST API built with **Python + FastAPI + SQLite** that ingests, cleans, and serves statistics from Golf Rival game events.

---

## Stack

| Layer | Technology |
|---|---|
| Language | Python 3.11+ |
| API framework | FastAPI |
| Database | SQLite (persisted to `golf.db`) |
| Server | Uvicorn |

---

## Setup

### 1. Install dependencies

```bash
pip install fastapi uvicorn
```

### 2. Ingest data (run once)

Place `events.jsonl` and `maps.jsonl` in the project folder, then run:

```bash
python ingest.py
```

This reads, cleans, and persists everything to `golf.db`.
You should see a summary log like:

```
INFO: Loaded 5000 raw events, 5 maps
INFO: Cleaning summary: kept 4831 / 5000 events
INFO: Built 412 sessions for 87 users
INFO: Built 318 valid matches, discarded 12 invalid
INFO: === Ingestion complete. Database: golf.db ===
```

### 3. Start the API

```bash
uvicorn main:app --reload
```

The API is now available at `http://localhost:8000`.  
Interactive docs (Swagger UI): `http://localhost:8000/docs`

---

## API Reference

### `GET /user-stats`

Returns player statistics ordered by **total playtime descending**.

**Query Parameters**

| Parameter | Type | Description |
|---|---|---|
| `countries` | list[str] (optional) | Filter by country code(s), e.g. `?countries=SRB&countries=DEU` |
| `os` | list[str] (optional) | Filter by session OS: `iOS` or `Android` |

> Note: The OS filter applies to sessions, not registration device. A player registered on iOS but playing sessions on Android will appear in `?os=Android` results.

**Response** – list of objects:

| Field | Type | Description |
|---|---|---|
| `username` | string | In-game nickname |
| `country` | string | Registration country code |
| `fav_map` | string | Map with highest win ratio |
| `fav_map_win_ratio` | float | Win ratio on favourite map |
| `total_playtime` | int | Total session time in seconds |
| `total_win_ratio` | float | Overall win ratio across all matches |
| `avg_matches_per_session` | float | Average number of matches per session |
| `registration_date` | string | Date of account creation (YYYY-MM-DD) |

**Example**

```
GET /user-stats?countries=SRB&os=Android
```

---

### `GET /map-stats/{map_name}`

Returns per-day statistics for a specific map, ordered by **date descending**.

**Path Parameter**

| Parameter | Description |
|---|---|
| `map_name` | Map name (case-insensitive), e.g. `Lake`, `Inferno` |

**Query Parameters**

| Parameter | Type | Description |
|---|---|---|
| `date_from` | string (optional) | Lower bound `YYYY-MM-DD` (inclusive) |
| `date_to` | string (optional) | Upper bound `YYYY-MM-DD` (inclusive) |

**Response** – list of objects:

| Field | Type | Description |
|---|---|---|
| `date` | string | Match date (YYYY-MM-DD) |
| `avg_playtime` | float | Average match duration in seconds |
| `best_player_username` | string | Player with highest cumulative win ratio up to this date |
| `match_cnt` | int | Number of matches completed on this date |

**Example**

```
GET /map-stats/Lake?date_from=2026-01-01&date_to=2026-04-30
```

---

### `GET /health`

Simple health check.

```json
{"status": "ok"}
```

---

## Data Cleaning

The ingestion pipeline (`ingest.py`) performs the following cleaning steps:

1. **JSON validation** – skips malformed lines.
2. **Event type filtering** – only `registration`, `session_ping`, `match_start`, `match_finish` are kept.
3. **Required field validation** – each event type has mandatory fields; events missing or with invalid values are discarded.
   - `device_os` must be `iOS` or `Android`
   - `session_ping.state` must be `started`, `in_progress`, or `ended`
   - `match_finish.outcome` must be `0`, `0.5`, or `1`
4. **Duplicate event deduplication** – duplicate `id` values are resolved by keeping the earliest timestamp.
5. **Duplicate registration** – only the earliest registration per `user_id` is kept.
6. **Self-match removal** – matches where `user_id == opponent_id` are discarded.
7. **Unknown map filter** – match events referencing map IDs not in `maps.jsonl` are discarded.
8. **Unregistered user filter** – session and match events for users without a registration event are discarded.
9. **Match validity** – a match (identified by `(min_player, max_player, map_id)`) requires at least one `match_start` and one `match_finish` across both players.
10. **Outcome consistency** – if both players reported outcomes, `p1_outcome + p2_outcome` must equal `1` (±0.01 tolerance); inconsistent matches are discarded.
11. **Temporal sanity** – match end time must be ≥ match start time.

## Session Tracking

Sessions are built using the **120-second gap rule** as the primary signal (bonus requirement — not relying solely on the `state` column):

- A new session begins when the gap between consecutive pings exceeds 120 seconds, OR when a `started` state is explicitly detected.
- Session playtime = `end_ts − start_ts` of its ping window.

## Assumptions

- **Favorite map** is determined by highest win ratio. Ties are broken by number of matches played on that map.
- **Match date** is the date the match *ended* (as per spec).
- **`total_playtime`** is computed from sessions only (ping-derived), not match durations.
- **`avg_matches_per_session`** counts matches whose `end_ts` falls within `[session.start_ts, session.end_ts + 120]`.
- Matches where only one player reported an outcome are still counted; the missing player's outcome is inferred as `0.5` (draw) for statistical purposes when computing win ratios.
- All timestamps are treated as UTC.
