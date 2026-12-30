"""Phase A — implemented 29 Dec 2026 on branch work/phase-a.

SQLite persistence for the research engine. New in Phase A: the current app
keeps results only in Streamlit session state, so nothing survives a run.
This module adds storage WITHOUT changing any scoring behaviour: snapshots
store the scores exactly as the existing formulas produce them, which is
what later makes week-over-week momentum measurable (Phase B).

The database file (research.db) is local-only and gitignored. On Streamlit
Cloud's free tier the filesystem is ephemeral, so the DB is treated as a
local-first store; Phase D addresses durable snapshots via Actions.
"""
import json
import sqlite3

import pandas as pd
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    profile_key   TEXT PRIMARY KEY,
    display_name  TEXT NOT NULL,
    platform      TEXT NOT NULL,          -- 'youtube' | 'facebook'
    external_id   TEXT,                   -- channel ID or Page ID (public)
    niche         TEXT,
    enabled       INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS runs (
    run_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_key   TEXT NOT NULL REFERENCES profiles(profile_key),
    started_at    TEXT NOT NULL,          -- ISO 8601 UTC
    finished_at   TEXT,
    params_json   TEXT NOT NULL,          -- days, max_per_keyword, filters...
    quota_cost    INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'running'  -- running|complete|error
);

CREATE TABLE IF NOT EXISTS videos (
    video_id         TEXT PRIMARY KEY,
    channel_id       TEXT,
    channel_title    TEXT,
    title            TEXT,
    description_snippet TEXT,
    published_at     TEXT,                -- ISO 8601 UTC
    thumbnail_url    TEXT,
    duration_seconds INTEGER,             -- NEW in Phase A (was fetched, unused)
    width            INTEGER,             -- NEW: aspect evidence; NULL when no source supplies it (Data API v3 returns none)
    height           INTEGER,             -- NEW: as above
    format_class     TEXT,                -- 'short' | 'long' | 'unknown' (see duration.py; never feeds scoring)
    first_seen_run   INTEGER REFERENCES runs(run_id),
    last_seen_run    INTEGER REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS video_snapshots (
    snapshot_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            INTEGER NOT NULL REFERENCES runs(run_id),
    video_id          TEXT NOT NULL REFERENCES videos(video_id),
    captured_at       TEXT NOT NULL,
    keyword           TEXT,
    views             INTEGER,
    likes             INTEGER,
    comments          INTEGER,
    subscribers       INTEGER,            -- NULL when the channel hides counts
    views_per_day     REAL,
    views_per_sub     REAL,
    viral_score       REAL,
    viral_potential   INTEGER,
    opportunity_score INTEGER,
    opportunity_label TEXT,
    topic_competition TEXT,
    UNIQUE (run_id, video_id)
);

CREATE TABLE IF NOT EXISTS quota_ledger (
    date_pt     TEXT PRIMARY KEY,         -- quota day, Pacific Time (YouTube resets midnight PT)
    units_used  INTEGER NOT NULL DEFAULT 0,
    units_cap   INTEGER NOT NULL DEFAULT 9000
);

CREATE TABLE IF NOT EXISTS competitor_channels (
    profile_key TEXT NOT NULL,
    channel_id  TEXT NOT NULL,
    name        TEXT,
    source      TEXT,                       -- how the channel was discovered
    added_at    TEXT NOT NULL,
    PRIMARY KEY (profile_key, channel_id)
);

CREATE TABLE IF NOT EXISTS competitor_snapshots (
    run_id      INTEGER NOT NULL REFERENCES runs(run_id),
    channel_id  TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    subscribers INTEGER,                    -- NULL when the channel hides counts
    total_views INTEGER,
    video_count INTEGER,
    PRIMARY KEY (run_id, channel_id)
);

CREATE TABLE IF NOT EXISTS competitor_videos (
    run_id      INTEGER NOT NULL REFERENCES runs(run_id),
    channel_id  TEXT NOT NULL,
    video_id    TEXT NOT NULL,
    title       TEXT,
    published_at TEXT,
    views       INTEGER,
    subscribers INTEGER,                    -- the channel's count at capture
    views_per_day REAL,
    PRIMARY KEY (run_id, video_id)
);

CREATE TABLE IF NOT EXISTS fb_pages (
    page_id     TEXT PRIMARY KEY,
    profile_key TEXT,
    name        TEXT,
    enabled     INTEGER NOT NULL DEFAULT 0,
    added_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fb_imports (
    import_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id          TEXT,
    source           TEXT NOT NULL,         -- 'csv' | 'snapshot-restore'
    filename         TEXT,
    imported_at      TEXT NOT NULL,
    records_imported INTEGER NOT NULL DEFAULT 0,
    duplicates       INTEGER NOT NULL DEFAULT 0,
    rejected         INTEGER NOT NULL DEFAULT 0,
    status           TEXT NOT NULL,         -- 'complete' | 'partial' | 'failed'
    warnings         TEXT                   -- JSON list of validation warnings
);

CREATE TABLE IF NOT EXISTS fb_posts (
    post_id      TEXT PRIMARY KEY,
    page_id      TEXT NOT NULL,
    created_time TEXT,
    post_type    TEXT,
    title        TEXT,
    permalink    TEXT
);

CREATE TABLE IF NOT EXISTS fb_post_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id   INTEGER NOT NULL REFERENCES fb_imports(import_id),
    post_id     TEXT NOT NULL REFERENCES fb_posts(post_id),
    captured_at TEXT NOT NULL,
    reach       INTEGER,
    impressions INTEGER,
    reactions   INTEGER,
    comments    INTEGER,
    shares      INTEGER,
    video_views INTEGER,
    UNIQUE (import_id, post_id)
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key      TEXT NOT NULL UNIQUE,      -- human-stable key, e.g. 'curious-standard-weekly'
    kind         TEXT NOT NULL,             -- standard_research | news_lane | competitor_cycle
    profile_key  TEXT NOT NULL REFERENCES profiles(profile_key),
    params_json  TEXT NOT NULL,             -- same shape as runs.params_json
    cadence_json TEXT NOT NULL,             -- stored scheduling INTENT only; nothing executes it in 2.6c
    enabled      INTEGER NOT NULL DEFAULT 0, -- jobs are always created disabled
    created_at   TEXT NOT NULL,             -- ISO 8601 UTC
    created_by   TEXT NOT NULL,             -- 'owner' | 'muse' (provenance)
    notes        TEXT
);

CREATE TABLE IF NOT EXISTS job_executions (
    execution_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id         INTEGER NOT NULL REFERENCES jobs(job_id),
    requested_at   TEXT NOT NULL,           -- ISO 8601 UTC
    started_at     TEXT,
    finished_at    TEXT,
    status         TEXT NOT NULL DEFAULT 'queued', -- queued|running|complete|error|skipped_quota|skipped_disabled|skipped_duplicate|cancelled
    run_id         INTEGER REFERENCES runs(run_id), -- set only when the attempt became a real run
    quota_cost     INTEGER NOT NULL DEFAULT 0,      -- mirrors the linked run's cost; 0 for skips
    trigger_source TEXT NOT NULL DEFAULT 'manual',  -- 'manual' | 'external' (2.6d); recorded, never acted on here
    error          TEXT
);

CREATE INDEX IF NOT EXISTS idx_snap_video ON video_snapshots(video_id);
CREATE INDEX IF NOT EXISTS idx_runs_profile ON runs(profile_key, started_at);
CREATE INDEX IF NOT EXISTS idx_exec_job ON job_executions(job_id, requested_at);
"""


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path="research.db"):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    # News Lane (additive): snapshots gain a nullable regions column for
    # regional provenance. CREATE TABLE IF NOT EXISTS cannot add it to a
    # database created earlier, so migrate in place when missing.
    _snap_cols = {r[1] for r in conn.execute("PRAGMA table_info(video_snapshots)")}
    if "regions" not in _snap_cols:
        conn.execute("ALTER TABLE video_snapshots ADD COLUMN regions TEXT")
    return conn


def start_run(conn, profile_key, params, quota_cost):
    cur = conn.execute(
        "INSERT INTO runs (profile_key, started_at, params_json, quota_cost) VALUES (?,?,?,?)",
        (profile_key, datetime.now(timezone.utc).isoformat(timespec="seconds"),
         json.dumps(params), quota_cost),
    )
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id, status="complete"):
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ? WHERE run_id = ?",
        (datetime.now(timezone.utc).isoformat(timespec="seconds"), status, run_id),
    )
    conn.commit()


def list_runs(conn, limit=20):
    """Recent research runs for the history view (Stage 1 improvement).

    Read-only. Returns a list of dicts, newest first, each with the run's
    metadata and its recorded result count. Never raises on a missing
    table beyond what connect() already guarantees.
    """
    cur = conn.execute(
        """SELECT r.run_id, r.profile_key,
                  COALESCE(p.display_name, r.profile_key) AS display_name,
                  r.started_at, r.finished_at, r.status, r.quota_cost,
                  r.params_json,
                  COUNT(s.snapshot_id) AS results_count
           FROM runs r
           LEFT JOIN profiles p ON p.profile_key = r.profile_key
           LEFT JOIN video_snapshots s ON s.run_id = r.run_id
           GROUP BY r.run_id
           ORDER BY r.run_id DESC
           LIMIT ?""",
        (int(limit),),
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# Phase 2.6c — persistent job records & execution controls (storage only).
# Jobs are stored intentions; executions are the ledger of attempts,
# including attempts that never became a run. Nothing in this section
# executes a job, schedules anything, or touches the quota guard.
# ---------------------------------------------------------------------------

JOB_KINDS = ("standard_research", "news_lane", "competitor_cycle")

EXECUTION_STATUSES = (
    "queued", "running", "complete", "error",
    "skipped_quota", "skipped_disabled", "skipped_duplicate", "cancelled",
)

_EXECUTION_TERMINAL = (
    "complete", "error",
    "skipped_quota", "skipped_disabled", "skipped_duplicate", "cancelled",
)


def _as_json_text(value):
    """Accept a dict (serialised) or a pre-serialised JSON string."""
    if isinstance(value, str):
        return value
    return json.dumps(value)


def create_job(conn, job_key, kind, profile_key, params, cadence,
               created_by, notes=None):
    """Store a new job definition, ALWAYS disabled. Returns the job_id.

    A duplicate job_key is a named ValueError — an existing job is never
    silently overwritten. `params` and `cadence` may be dicts or JSON
    strings; they are stored verbatim (cadence is intent only).
    """
    if kind not in JOB_KINDS:
        raise ValueError(
            f"Unknown job kind: {kind!r} (expected one of {JOB_KINDS}).")
    try:
        cur = conn.execute(
            "INSERT INTO jobs (job_key, kind, profile_key, params_json,"
            " cadence_json, enabled, created_at, created_by, notes)"
            " VALUES (?,?,?,?,?,0,?,?,?)",
            (job_key, kind, profile_key, _as_json_text(params),
             _as_json_text(cadence), _utc_now(), created_by, notes),
        )
    except sqlite3.IntegrityError as exc:
        raise ValueError(
            f"Cannot create job {job_key!r}: {exc}") from exc
    conn.commit()
    return cur.lastrowid


def set_job_enabled(conn, job_id, enabled):
    """The only writer of a job's enabled flag."""
    conn.execute(
        "UPDATE jobs SET enabled = ? WHERE job_id = ?",
        (1 if enabled else 0, job_id),
    )
    conn.commit()


def _job_row(cur):
    row = cur.fetchone()
    if row is None:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))


def get_job(conn, job_key):
    """One job by its stable key, or None. Read-only."""
    cur = conn.execute("SELECT * FROM jobs WHERE job_key = ?", (job_key,))
    return _job_row(cur)


def list_jobs(conn):
    """All job definitions, oldest first. Read-only."""
    cur = conn.execute("SELECT * FROM jobs ORDER BY job_id")
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def record_execution(conn, job_id, trigger_source="manual"):
    """Open a 'queued' execution record for a job. Returns execution_id."""
    cur = conn.execute(
        "INSERT INTO job_executions (job_id, requested_at, status,"
        " trigger_source) VALUES (?,?, 'queued', ?)",
        (job_id, _utc_now(), trigger_source),
    )
    conn.commit()
    return cur.lastrowid


def start_execution(conn, execution_id):
    conn.execute(
        "UPDATE job_executions SET status = 'running', started_at = ?"
        " WHERE execution_id = ?",
        (_utc_now(), execution_id),
    )
    conn.commit()


def finish_execution(conn, execution_id, status, run_id=None,
                     quota_cost=0, error=None):
    """Close an execution with a terminal status. When the attempt became
    a real research run, pass its run_id and quota cost so the ledger
    reconciles against runs and quota_ledger."""
    if status not in _EXECUTION_TERMINAL:
        raise ValueError(
            f"Not a terminal execution status: {status!r} "
            f"(expected one of {_EXECUTION_TERMINAL}).")
    conn.execute(
        "UPDATE job_executions SET status = ?, finished_at = ?,"
        " run_id = ?, quota_cost = ?, error = ? WHERE execution_id = ?",
        (status, _utc_now(), run_id, int(quota_cost), error, execution_id),
    )
    conn.commit()


def list_executions(conn, job_id=None, limit=50):
    """Execution records, newest first; optionally for one job. Read-only."""
    if job_id is None:
        cur = conn.execute(
            "SELECT * FROM job_executions ORDER BY execution_id DESC"
            " LIMIT ?", (int(limit),))
    else:
        cur = conn.execute(
            "SELECT * FROM job_executions WHERE job_id = ?"
            " ORDER BY execution_id DESC LIMIT ?",
            (job_id, int(limit)))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def has_execution_in_window(conn, job_id, window_start, window_end):
    """True when the job already has a non-cancelled execution requested
    in [window_start, window_end). The duplicate-window guard a future
    executor (Phase 2.6d) consults before starting a job; in 2.6c it is
    a tested query with no caller."""
    (count,) = conn.execute(
        "SELECT COUNT(*) FROM job_executions WHERE job_id = ?"
        " AND status != 'cancelled'"
        " AND requested_at >= ? AND requested_at < ?",
        (job_id, window_start, window_end),
    ).fetchone()
    return count > 0


def ensure_profile(conn, profile_key, display_name, platform="youtube"):
    conn.execute(
        "INSERT OR IGNORE INTO profiles (profile_key, display_name, platform) VALUES (?,?,?)",
        (profile_key, display_name, platform),
    )
    conn.commit()


def save_results(conn, run_id, df):
    """Persist one run's results: videos (from df.attrs["video_meta"]) and
    per-video snapshots (scores exactly as computed — never recomputed here).
    Likes/comments are stored as NULL: the app does not collect them."""
    meta = {}
    for m in getattr(df, "attrs", {}).get("video_meta", []):
        meta[m["video_id"]] = m
        conn.execute(
            """INSERT INTO videos (video_id, channel_id, channel_title, title,
                   description_snippet, published_at, thumbnail_url,
                   duration_seconds, width, height, format_class,
                   first_seen_run, last_seen_run)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(video_id) DO UPDATE SET
                   last_seen_run = excluded.last_seen_run,
                   duration_seconds = excluded.duration_seconds,
                   width = excluded.width, height = excluded.height,
                   format_class = excluded.format_class""",
            (m["video_id"], m.get("channel_id"), m.get("channel_title"),
             m.get("title"), m.get("description_snippet"), m.get("published_at"),
             m.get("thumbnail_url"), m.get("duration_seconds"), m.get("width"),
             m.get("height"), m.get("format_class"), run_id, run_id),
        )
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for _, row in df.iterrows():
        vid = row.get("Video ID")
        conn.execute(
            """INSERT OR REPLACE INTO video_snapshots
               (run_id, video_id, captured_at, keyword, views, likes, comments,
                subscribers, views_per_day, views_per_sub, viral_score,
                viral_potential, opportunity_score, opportunity_label,
                topic_competition, regions)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (run_id, vid, now, row.get("Keyword"),
             int(row["Views"]) if pd.notna(row.get("Views")) else None,
             None, None,
             int(row["Subscribers"]) if pd.notna(row.get("Subscribers")) else None,
             float(row["Views/day"]) if pd.notna(row.get("Views/day")) else None,
             float(row["Views/subscribers"]) if pd.notna(row.get("Views/subscribers")) else None,
             float(row["Viral score"]) if pd.notna(row.get("Viral score")) else None,
             int(row["Viral Potential Score"]) if pd.notna(row.get("Viral Potential Score")) else None,
             int(row["Opportunity Score"]) if pd.notna(row.get("Opportunity Score")) else None,
             row.get("Opportunity label"), row.get("Topic competition"),
             row.get("Regions")),
        )
    conn.commit()


# --- Phase 2.4: competitor watchlist, snapshots and videos -------------------
# All additive. The watchlist lives in the database (not profiles.yaml) so
# it sits where a future durable store will keep it, and every entry keeps
# its discovery source. Snapshots are dated evidence: trends are computed
# only between two real snapshots, never inferred from one.

def add_competitor(conn, profile_key, channel_id, name=None, source="manual"):
    conn.execute(
        "INSERT OR REPLACE INTO competitor_channels"
        " (profile_key, channel_id, name, source, added_at) VALUES (?,?,?,?,?)",
        (profile_key, channel_id, name, source, _utc_now()),
    )
    conn.commit()


def remove_competitor(conn, profile_key, channel_id):
    conn.execute(
        "DELETE FROM competitor_channels WHERE profile_key=? AND channel_id=?",
        (profile_key, channel_id),
    )
    conn.commit()


def list_competitors(conn, profile_key):
    rows = conn.execute(
        "SELECT channel_id, name, source, added_at FROM competitor_channels"
        " WHERE profile_key=? ORDER BY added_at, channel_id",
        (profile_key,),
    ).fetchall()
    return [
        {"channel_id": r[0], "name": r[1], "source": r[2], "added_at": r[3]}
        for r in rows
    ]


def save_competitor_snapshot(conn, run_id, channel_id, stats):
    conn.execute(
        "INSERT OR REPLACE INTO competitor_snapshots"
        " (run_id, channel_id, captured_at, subscribers, total_views, video_count)"
        " VALUES (?,?,?,?,?,?)",
        (run_id, channel_id, _utc_now(),
         stats.get("subscribers"), stats.get("total_views"), stats.get("video_count")),
    )
    conn.commit()


def save_competitor_videos(conn, run_id, df):
    if df is None or df.empty:
        return
    for _, row in df.iterrows():
        conn.execute(
            "INSERT OR REPLACE INTO competitor_videos"
            " (run_id, channel_id, video_id, title, published_at, views,"
            "  subscribers, views_per_day) VALUES (?,?,?,?,?,?,?,?)",
            (run_id, row.get("Channel ID"), row.get("Video ID"), row.get("Title"),
             row.get("Published"),
             int(row["Views"]) if pd.notna(row.get("Views")) else None,
             int(row["Subscribers"]) if pd.notna(row.get("Subscribers")) else None,
             float(row["Views/day"]) if pd.notna(row.get("Views/day")) else None),
        )
    conn.commit()


def list_competitor_snapshots(conn, profile_key):
    """All competitor snapshots for a profile, oldest first, with run dates."""
    rows = conn.execute(
        "SELECT s.run_id, r.finished_at, s.channel_id, s.subscribers,"
        " s.total_views, s.video_count FROM competitor_snapshots s"
        " JOIN runs r ON r.run_id = s.run_id WHERE r.profile_key=?"
        " ORDER BY s.run_id, s.channel_id",
        (profile_key,),
    ).fetchall()
    return [
        {"run_id": r[0], "finished_at": r[1], "channel_id": r[2],
         "subscribers": r[3], "total_views": r[4], "video_count": r[5]}
        for r in rows
    ]


def previous_competitor_run(conn, profile_key, before_run_id):
    """The most recent competitor run for the profile before `before_run_id`,
    or None when this is the baseline cycle (no historical data)."""
    row = conn.execute(
        "SELECT run_id FROM runs WHERE profile_key=? AND run_id<?"
        " AND params_json LIKE '%\"mode\": \"competitor\"%' ORDER BY run_id DESC LIMIT 1",
        (profile_key, before_run_id),
    ).fetchone()
    return row[0] if row else None


# --- Phase 2.5a: Facebook CSV import -------------------------------------------
# Additive. Facebook data lives in its own tables, never in the YouTube
# tables. Posts are upserted by post_id (duplicates detected, never
# double-stored); metrics are stored per import as dated snapshots.

import json as _json


def ensure_fb_page(conn, page_id, profile_key=None, name=None):
    conn.execute(
        "INSERT OR IGNORE INTO fb_pages (page_id, profile_key, name, enabled, added_at)"
        " VALUES (?,?,?,?,?)",
        (page_id, profile_key, name, 0, _utc_now()),
    )
    conn.commit()


def set_fb_page_enabled(conn, page_id, enabled):
    conn.execute("UPDATE fb_pages SET enabled=? WHERE page_id=?",
                 (1 if enabled else 0, page_id))
    conn.commit()


def list_fb_pages(conn):
    rows = conn.execute(
        "SELECT page_id, profile_key, name, enabled FROM fb_pages ORDER BY name"
    ).fetchall()
    return [{"page_id": r[0], "profile_key": r[1], "name": r[2], "enabled": bool(r[3])}
            for r in rows]


def record_fb_import(conn, page_id, source, filename, imported, duplicates,
                     rejected, status, warnings):
    cursor = conn.execute(
        "INSERT INTO fb_imports (page_id, source, filename, imported_at,"
        " records_imported, duplicates, rejected, status, warnings)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (page_id, source, filename, _utc_now(), imported, duplicates,
         rejected, status, _json.dumps(warnings or [])),
    )
    conn.commit()
    return cursor.lastrowid


def upsert_fb_post(conn, record):
    """Insert the post if new. Returns True when newly added, False when
    the post_id already existed (a duplicate — never stored twice)."""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO fb_posts (post_id, page_id, created_time, post_type, title, permalink)"
        " VALUES (?,?,?,?,?,?)",
        (record["post_id"], record["page_id"], record.get("created_time"),
         record.get("post_type"), record.get("title"), record.get("permalink")),
    )
    conn.commit()
    return cursor.rowcount > 0


def find_fb_import(conn, source, filename):
    """The import_id of a recorded import with this (source, filename),
    or None. Restore provenance labels ('github:<snapshot name>') make
    this the idempotency check for snapshot restoration."""
    row = conn.execute(
        "SELECT import_id FROM fb_imports WHERE source=? AND filename=?"
        " ORDER BY import_id LIMIT 1", (source, filename)).fetchone()
    return row[0] if row else None


def _coerce_timestamp(value):
    """Return `value` unchanged when it is a parseable ISO timestamp,
    else the current UTC time. Used so a snapshot's ORIGINAL export
    time is preserved on restore, with the restore time only as a
    fallback for a missing or invalid manifest timestamp."""
    if value:
        try:
            datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return str(value)
        except ValueError:
            pass
    return _utc_now()


def restore_fb_records(conn, records, page_label, filename_label,
                       source="snapshot-restore", timestamp=None):
    """Persist one restored snapshot ATOMICALLY: the import-history row,
    the post-registry rows and the per-post metric snapshots are written
    in a single transaction, so a failure part-way rolls the whole
    snapshot back and leaves no partial restore behind. (The individual
    helpers commit per call, so this function performs the same writes
    inside one transaction instead of composing them.)

    `timestamp` is the snapshot's original export time (the manifest's
    exported_at): when valid it becomes the import's imported_at and
    every metric row's captured_at, so restored history keeps its
    original measurement time. When missing or invalid, the restore
    time is used. No schema change is needed — both columns are TEXT.
    Returns (import_id, added, duplicates)."""
    stamp = _coerce_timestamp(timestamp)
    added = 0
    duplicates = 0
    with conn:
        cursor = conn.execute(
            "INSERT INTO fb_imports (page_id, source, filename, imported_at,"
            " records_imported, duplicates, rejected, status, warnings)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (page_label, source, filename_label, stamp, len(records),
             0, 0, "complete", _json.dumps([])))
        import_id = cursor.lastrowid
        for record in records:
            cur = conn.execute(
                "INSERT OR IGNORE INTO fb_posts (post_id, page_id, created_time, post_type, title, permalink)"
                " VALUES (?,?,?,?,?,?)",
                (record["post_id"], record["page_id"], record.get("created_time"),
                 record.get("post_type"), record.get("title"), record.get("permalink")))
            if cur.rowcount > 0:
                added += 1
            else:
                duplicates += 1
            conn.execute(
                "INSERT OR REPLACE INTO fb_post_snapshots"
                " (import_id, post_id, captured_at, reach, impressions, reactions, comments, shares, video_views)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (import_id, record["post_id"], stamp, record.get("reach"),
                 record.get("impressions"), record.get("reactions"), record.get("comments"),
                 record.get("shares"), record.get("video_views")))
        conn.execute("UPDATE fb_imports SET duplicates=? WHERE import_id=?",
                     (duplicates, import_id))
    return import_id, added, duplicates


def save_fb_snapshot_row(conn, import_id, record):
    conn.execute(
        "INSERT OR REPLACE INTO fb_post_snapshots"
        " (import_id, post_id, captured_at, reach, impressions, reactions, comments, shares, video_views)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (import_id, record["post_id"], _utc_now(), record.get("reach"),
         record.get("impressions"), record.get("reactions"), record.get("comments"),
         record.get("shares"), record.get("video_views")),
    )
    conn.commit()


def list_fb_imports(conn, limit=50):
    rows = conn.execute(
        "SELECT import_id, page_id, source, filename, imported_at, records_imported,"
        " duplicates, rejected, status, warnings FROM fb_imports ORDER BY import_id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [{"import_id": r[0], "page_id": r[1], "source": r[2], "filename": r[3],
             "imported_at": r[4], "records_imported": r[5], "duplicates": r[6],
             "rejected": r[7], "status": r[8],
             "warnings": _json.loads(r[9]) if r[9] else []} for r in rows]


def load_fb_post_history(conn, page_id=None):
    """The FULL per-post metric history: one record per post per import,
    in import order, each carrying its import's timestamp. This is the
    read path for trend analytics (Phase 2.5b2) — load_fb_posts remains
    the latest-only view. Read-only: never writes."""
    query = (
        "SELECT p.post_id, p.page_id, p.created_time, p.post_type, p.title, p.permalink,"
        " s.import_id, i.imported_at, s.captured_at, s.reach, s.impressions,"
        " s.reactions, s.comments, s.shares, s.video_views"
        " FROM fb_post_snapshots s"
        " JOIN fb_posts p ON p.post_id = s.post_id"
        " JOIN fb_imports i ON i.import_id = s.import_id"
    )
    params = ()
    if page_id:
        query += " WHERE p.page_id=?"
        params = (page_id,)
    query += " ORDER BY s.import_id, p.post_id"
    columns = ["post_id", "page_id", "created_time", "post_type", "title",
               "permalink", "import_id", "imported_at", "captured_at", "reach",
               "impressions", "reactions", "comments", "shares", "video_views"]
    return [dict(zip(columns, row)) for row in conn.execute(query, params).fetchall()]


def load_fb_posts(conn, page_id=None):
    """All stored posts with their LATEST snapshot metrics, as record
    dicts in the facebook_import module's canonical shape."""
    query = (
        "SELECT p.post_id, p.page_id, p.created_time, p.post_type, p.title, p.permalink,"
        " s.reach, s.impressions, s.reactions, s.comments, s.shares, s.video_views"
        " FROM fb_posts p LEFT JOIN fb_post_snapshots s ON s.post_id = p.post_id"
        " AND s.snapshot_id = (SELECT MAX(snapshot_id) FROM fb_post_snapshots WHERE post_id = p.post_id)"
    )
    params = ()
    if page_id:
        query += " WHERE p.page_id=?"
        params = (page_id,)
    query += " ORDER BY p.created_time"
    rows = conn.execute(query, params).fetchall()
    return [{"post_id": r[0], "page_id": r[1], "created_time": r[2], "post_type": r[3],
             "title": r[4], "permalink": r[5], "reach": r[6], "impressions": r[7],
             "reactions": r[8], "comments": r[9], "shares": r[10], "video_views": r[11],
             "page_name": None} for r in rows]
