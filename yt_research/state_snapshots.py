"""Phase 2.6a — durable snapshots for the application's operational state.

Exports the seven non-Facebook operational tables of research.db to a
set of JSON files plus a hash manifest, and restores them into an empty
database — the same snapshot discipline as the Facebook mechanism
(verify everything before writing, manifest last, original timestamps
preserved, create-only storage), generalised through
GitHubSnapshotStore's snapshot_files/label configuration. This module
is a library: nothing here is wired into the app, writes to GitHub, or
runs at startup (activation is Phase 2.6b).

TABLE COVERAGE MANIFEST (verified against db.py's schema, 30 Dec 2026)

Included (7) — operational state with no other durable home:
  runs, videos, video_snapshots            (research history)
  competitor_channels, competitor_snapshots, competitor_videos
  quota_ledger                             (daily quota accounting)

Excluded (5), deliberately:
  fb_pages, fb_imports, fb_posts, fb_post_snapshots
      — Facebook has its own independent snapshot/restore mechanism
        (facebook_import / github_store fb-snapshots); duplicating it
        here would create two competing sources of truth.
  profiles
      — profiles.yaml in git is the authoritative source; the table is
        a runtime mirror and is re-seeded from the YAML on any restore.

The intended storage destination is the PRIVATE facebook-automation-
system repository under "state-snapshots/" (BASE_PATH below). Snapshots
must never be written to the public research repository. No table
outside the seven above is ever read, so application secrets (which
live only in Streamlit Secrets, never in the database) cannot leak
into a snapshot.
"""
import hashlib
import json
from datetime import datetime, timezone

SNAPSHOT_SCHEMA = "state-snapshot/1"
BASE_PATH = "state-snapshots"
STORE_LABEL = "App state"

# Dependency order for restore: parents before the tables that
# reference them (foreign keys are enforced by db.connect()).
TABLES = (
    "runs",
    "videos",
    "video_snapshots",
    "competitor_channels",
    "competitor_snapshots",
    "competitor_videos",
    "quota_ledger",
    # Phase 2.6c: job definitions and their execution ledger. jobs
    # references profiles (seeded from profiles.yaml, never snapshotted);
    # job_executions references jobs and runs, so both come last.
    "jobs",
    "job_executions",
)

SNAPSHOT_FILES = tuple(f"{table}.json" for table in TABLES) + ("manifest.json",)


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _table_columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def export_state(conn, exported_at=None):
    """Build the snapshot files {filename: text} for the seven tables.

    All tables are read inside one read transaction, so the snapshot is
    a single consistent view. Rows are emitted in a deterministic order
    (sorted by their JSON encoding), with values as stored: nulls stay
    null, integers and floats keep their types, text is unescaped
    Unicode. The manifest is placed LAST in the returned mapping.
    Raises on any read failure — a failed export produces no snapshot.
    """
    exported_at = exported_at or _utc_now()
    files = {}
    manifest_tables = {}
    total = 0
    started_here = not conn.in_transaction
    if started_here:
        conn.execute("BEGIN")
    try:
        for table in TABLES:
            columns = _table_columns(conn, table)
            if not columns:
                raise ValueError(f"Table '{table}' is missing from the database.")
            cursor = conn.execute(f"SELECT * FROM {table}")
            rows = [dict(zip(columns, values)) for values in cursor.fetchall()]
            rows.sort(key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False))
            text = json.dumps(rows, ensure_ascii=False)
            filename = f"{table}.json"
            files[filename] = text
            manifest_tables[table] = {
                "file": filename, "rows": len(rows), "sha256": _sha256(text),
            }
            total += len(rows)
    finally:
        if started_here:
            conn.execute("COMMIT")
    manifest = {
        "schema": SNAPSHOT_SCHEMA,
        "exported_at": exported_at,
        "tables": manifest_tables,
        "record_count": total,
    }
    files["manifest.json"] = json.dumps(manifest, indent=2, ensure_ascii=False)
    return files


def parse_state_snapshot(files):
    """Validate a snapshot file set completely and return (data, manifest)
    where data is {table: [row, ...]}. Raises ValueError on a missing
    manifest, an incompatible schema, a missing table file, a hash
    mismatch or a row-count mismatch. Nothing is written anywhere."""
    if "manifest.json" not in files:
        raise ValueError("A state snapshot needs manifest.json.")
    try:
        manifest = json.loads(files["manifest.json"])
    except ValueError:
        raise ValueError("Snapshot manifest.json is not valid JSON.")
    if manifest.get("schema") != SNAPSHOT_SCHEMA:
        raise ValueError(
            f"Incompatible snapshot schema: {manifest.get('schema')!r} "
            f"(expected {SNAPSHOT_SCHEMA!r}).")
    tables_meta = manifest.get("tables")
    if not isinstance(tables_meta, dict) or not set(tables_meta) <= set(TABLES):
        raise ValueError("Snapshot manifest names tables outside the expected set.")
    data = {}
    total = 0
    for table in TABLES:
        if table not in tables_meta:
            # Subset tolerance (Phase 2.6c): a snapshot written before a
            # table existed does not carry it; the table restores empty.
            # Every file the manifest DOES name is still fully verified
            # below — tolerance never weakens integrity checks.
            data[table] = []
            continue
        meta = tables_meta[table]
        filename = meta.get("file")
        if filename not in files:
            raise ValueError(f"Snapshot is missing {filename}.")
        text = files[filename]
        if _sha256(text) != meta.get("sha256"):
            raise ValueError(f"Snapshot integrity check failed: {filename} "
                             "does not match its manifest hash.")
        try:
            rows = json.loads(text)
        except ValueError:
            raise ValueError(f"Snapshot file {filename} is not valid JSON.")
        if not isinstance(rows, list) or len(rows) != meta.get("rows"):
            raise ValueError(f"Snapshot file {filename} row count does not "
                             "match its manifest.")
        data[table] = rows
        total += len(rows)
    if total != manifest.get("record_count"):
        raise ValueError("Snapshot record count does not match its manifest.")
    return data, manifest


def restore_state(conn, files):
    """Restore a verified snapshot into an EMPTY database.

    Verification of every file precedes the first write. Restore is
    refused (ValueError) when any target table already holds rows — a
    healthy database is never silently overwritten. All inserts run in
    one transaction in dependency order, preserving original IDs,
    timestamps and provenance; any failure rolls the whole restore
    back, leaving the target untouched. Returns a report dict.
    """
    data, manifest = parse_state_snapshot(files)
    for table in TABLES:
        (count,) = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        if count:
            raise ValueError(
                f"Refusing to restore into a non-empty database: table "
                f"'{table}' already holds {count} rows.")
    report_tables = {}
    conn.execute("BEGIN")
    try:
        for table in TABLES:
            columns = _table_columns(conn, table)
            rows = data[table]
            if rows:
                placeholders = ", ".join("?" for _ in columns)
                conn.executemany(
                    f"INSERT INTO {table} ({', '.join(columns)}) "
                    f"VALUES ({placeholders})",
                    ([row.get(column) for column in columns] for row in rows),
                )
            report_tables[table] = len(rows)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {
        "snapshot_schema": manifest["schema"],
        "snapshot_exported_at": manifest["exported_at"],
        "tables": report_tables,
        "total_rows": manifest["record_count"],
    }


def next_snapshot_name(existing_names):
    """The next immutable snapshot name: state-NNNNNN after the highest
    existing numeric suffix (state-000001 when none exist)."""
    highest = 0
    for name in existing_names:
        if name.startswith("state-") and name[6:].isdigit():
            highest = max(highest, int(name[6:]))
    return f"state-{highest + 1:06d}"


def select_latest(manifests):
    """Given {name: manifest}, the name of the newest snapshot: latest
    original exported_at wins, ties broken by the higher numeric
    suffix — the Facebook Restore All ordering rule."""
    def sort_key(item):
        name, manifest = item
        suffix = int(name[6:]) if name.startswith("state-") and name[6:].isdigit() else 0
        return (manifest.get("exported_at") or "", suffix)
    return max(manifests.items(), key=sort_key)[0]


def make_store(owner, repo, token, transport=None):
    """A GitHubSnapshotStore configured for state snapshots in the
    private repository. Construction only — no network activity."""
    from yt_research.github_store import GitHubSnapshotStore
    return GitHubSnapshotStore(
        owner, repo, token, base_path=BASE_PATH, transport=transport,
        snapshot_files=SNAPSHOT_FILES, label=STORE_LABEL)


def save_via_store(store, conn, exported_at=None):
    """Export and save through a configured store; returns (name, files).
    The caller supplies the store (and its snapshot listing)."""
    files = export_state(conn, exported_at=exported_at)
    name = next_snapshot_name(store.list_snapshots())
    store.save_snapshot(name, files)
    return name, files


def load_via_store(store, name):
    """Load and fully verify a snapshot through a configured store;
    returns (data, manifest). Raises on any integrity problem."""
    files = store.load_snapshot(name)
    return parse_state_snapshot(files)


def load_snapshot_files_lenient(store, name):
    """Fetch a state snapshot's files following its OWN manifest.

    The manifest is fetched first and names exactly the table files the
    snapshot carries; only those are fetched. Snapshots written before
    a table existed (e.g. pre-2.6c snapshots without jobs.json) load
    completely this way, while the store's strict load_snapshot —
    which demands the full current file set — would reject them.
    A file the manifest names but GitHub lacks is still a hard error
    (GitHubNotFound from the store): leniency covers files the
    manifest never claimed, never files it did. Full verification
    (schema, hashes, row counts, totals) happens in
    parse_state_snapshot, unchanged."""
    manifest_files = store.load_files(name, ["manifest.json"])
    try:
        manifest = json.loads(manifest_files["manifest.json"])
    except ValueError:
        raise ValueError("Snapshot manifest.json is not valid JSON.")
    tables_meta = manifest.get("tables")
    if not isinstance(tables_meta, dict):
        raise ValueError("Snapshot manifest does not describe its tables.")
    wanted = []
    for meta in tables_meta.values():
        filename = meta.get("file") if isinstance(meta, dict) else None
        if not filename:
            raise ValueError("Snapshot manifest names a table without a file.")
        wanted.append(filename)
    files = dict(manifest_files)
    files.update(store.load_files(name, wanted))
    return files


def load_via_store_lenient(store, name):
    """Leniently load and fully verify a state snapshot (see
    load_snapshot_files_lenient); returns (data, manifest)."""
    return parse_state_snapshot(load_snapshot_files_lenient(store, name))
