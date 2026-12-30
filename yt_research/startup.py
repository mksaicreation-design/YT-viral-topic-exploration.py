"""Phase 2.6b — application integration for durable state snapshots.

Wires the Phase 2.6a libraries (state_snapshots + the generalised
GitHubSnapshotStore) into the application's startup and backup paths.
This module holds ALL of the logic so it can be tested offline with
synthetic databases and a mocked GitHub transport; app.py only calls
these functions and renders their results.

Startup recovery contract (ensure_database):

- Profiles are initialised FIRST: profiles.yaml is loaded before any
  database work, and on a restore the profiles are seeded into the new
  database (via db.ensure_profile) before any snapshot rows are
  inserted — the order the rest of the application already uses.
- HEALTHY database (file exists, integrity check passes, expected
  tables present): start normally. Nothing is restored, nothing is
  overwritten, no GitHub contact is made.
- CORRUPT database (file exists but fails integrity/schema checks):
  the file is left exactly as found for investigation and a "corrupt"
  status with guidance is returned. It is NEVER automatically
  overwritten or replaced.
- MISSING database: the latest VALID snapshot in the private repo is
  located (candidates are verified newest-first; an invalid newest
  snapshot falls back to an older valid one), restored into a
  TEMPORARY database, validated (snapshot hashes, schema, integrity
  check, foreign keys) and only then atomically moved into place with
  os.replace. A failed restoration leaves no database behind — never a
  partially activated one. When credentials are absent, GitHub is
  unreachable, or no valid snapshot exists, a "no-recovery" status
  with the precise reason is returned and NO database is created by
  this function: the caller starts fresh and must surface the warning —
  an empty start is never reported as a successful recovery.

Backup contract (backup_now):

- Manual trigger only — no schedule is invented here (scheduling is
  Phase 2.6d). Export reads all tables inside one transaction, so a
  backup never captures partially committed data; a module-level lock
  refuses a second concurrent backup ("busy"). Storage is the
  create-only, conflict-safe store; failures are returned as
  {"status": "failed", "error": ...}, never swallowed. Without a
  token the result is {"status": "skipped", ...} — reported, not an
  error. The token is supplied by the caller from the app's Secrets
  (key: github_snapshots_token) and is never logged or stored here.
"""
import os
import sqlite3
import threading

import yt_research.db as research_db
import yt_research.profiles as profiles_mod
import yt_research.state_snapshots as ss

_GITHUB_OWNER = "mksaicreation-design"
_GITHUB_REPO = "facebook-automation-system"  # PRIVATE — the only snapshot destination

_backup_lock = threading.Lock()


# Tables a database must hold to be considered healthy: the original
# core set plus profiles. Tables added by later phases (Phase 2.6c's
# jobs / job_executions) are NOT required here — db.connect() creates
# them on first use, so an older database that lacks them is healthy,
# never "corrupt". (Requiring them would stop the app on any in-place
# code update over an older database.)
_CORE_TABLES = (
    "runs", "videos", "video_snapshots",
    "competitor_channels", "competitor_snapshots", "competitor_videos",
    "quota_ledger", "profiles",
)


def _check_health(db_path):
    """(healthy, detail): read-only integrity + schema check."""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            if not row or row[0] != "ok":
                return False, f"integrity_check reported: {row[0] if row else 'no result'}"
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            missing = [t for t in _CORE_TABLES if t not in tables]
            if missing:
                return False, f"missing expected tables: {', '.join(missing)}"
            return True, "integrity ok"
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return False, str(exc)


def _foreign_key_violations(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        conn.close()


def _remove_quietly(path):
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except OSError:
            pass


def ensure_database(db_path="research.db", token=None, transport=None):
    """Apply the startup recovery contract. Returns a status dict:
    {"status": "healthy" | "restored" | "no-recovery" | "corrupt", ...}.
    Creates a database ONLY on a fully validated restore."""
    # 1. Profiles initialised before any database restoration.
    profiles = profiles_mod.profile_list()

    if os.path.exists(db_path):
        healthy, detail = _check_health(db_path)
        if healthy:
            return {"status": "healthy", "detail": detail,
                    "profiles": len(profiles)}
        return {
            "status": "corrupt", "detail": detail, "profiles": len(profiles),
            "guidance": (
                "The existing database failed its integrity check and has "
                "been left untouched for investigation. It has NOT been "
                "overwritten. To recover: rename the corrupt file aside, "
                "restart the app, and it will restore the latest valid "
                "GitHub snapshot (when configured); or restore a snapshot "
                "manually."),
        }

    # Missing database — recovery requires configured credentials.
    if not token:
        return {"status": "no-recovery", "reason": "credentials",
                "profiles": len(profiles),
                "detail": "No github_snapshots_token is configured, so "
                          "durable recovery is unavailable."}
    store = ss.make_store(_GITHUB_OWNER, _GITHUB_REPO, token, transport=transport)
    try:
        names = store.list_snapshots()
    except Exception as exc:
        return {"status": "no-recovery", "reason": "github-unavailable",
                "profiles": len(profiles), "detail": str(exc)}
    if not names:
        return {"status": "no-recovery", "reason": "no-snapshots",
                "profiles": len(profiles),
                "detail": "No state snapshots exist in the private repo yet."}

    verified, failures = [], []
    for name in sorted(names, reverse=True):
        try:
            # Lenient, manifest-driven load (2.6c hotfix): snapshots
            # written before a table existed carry fewer files and are
            # valid; the store's strict loader would reject them all.
            files = ss.load_snapshot_files_lenient(store, name)
            _data, manifest = ss.parse_state_snapshot(files)
            verified.append((name, files, manifest))
        except Exception as exc:
            failures.append(f"{name}: {exc}")
    if not verified:
        return {"status": "no-recovery", "reason": "no-valid-snapshot",
                "profiles": len(profiles), "detail": "; ".join(failures)}
    name, files, manifest = max(
        verified, key=lambda item: (item[2].get("exported_at") or "", item[0]))

    tmp_path = db_path + ".restore-tmp"
    _remove_quietly(tmp_path)
    try:
        conn = research_db.connect(tmp_path)
        try:
            for profile in profiles:  # profiles seeded BEFORE restoration
                research_db.ensure_profile(
                    conn, profile["key"],
                    profile.get("display_name") or profile["key"],
                    profile.get("platform") or "youtube")
            report = ss.restore_state(conn, files)
        finally:
            conn.close()
        healthy, detail = _check_health(tmp_path)
        if not healthy:
            raise ValueError(f"restored database failed validation: {detail}")
        violations = _foreign_key_violations(tmp_path)
        if violations:
            raise ValueError(
                f"restored database has {len(violations)} foreign-key violations")
        os.replace(tmp_path, db_path)  # atomic activation, only after validation
        return {"status": "restored", "snapshot": name,
                "exported_at": manifest.get("exported_at"),
                "rows": report["total_rows"], "profiles": len(profiles),
                "skipped_invalid": failures}
    except Exception as exc:
        _remove_quietly(tmp_path)  # never leave a partially activated database
        return {"status": "no-recovery", "reason": "restore-failed",
                "profiles": len(profiles), "detail": str(exc)}


def backup_now(db_path="research.db", token=None, transport=None):
    """One manual, create-only backup of the current state. Returns a
    status dict; failures are reported, never swallowed."""
    if not token:
        return {"status": "skipped",
                "reason": "GitHub persistence is not configured "
                          "(no github_snapshots_token in Secrets)."}
    if not _backup_lock.acquire(blocking=False):
        return {"status": "busy",
                "reason": "Another backup is already in progress."}
    try:
        store = ss.make_store(_GITHUB_OWNER, _GITHUB_REPO, token,
                              transport=transport)
        conn = research_db.connect(db_path)
        try:
            name, files = ss.save_via_store(store, conn)
        finally:
            conn.close()
        import json
        manifest = json.loads(files["manifest.json"])
        return {"status": "saved", "snapshot": name,
                "records": manifest["record_count"],
                "exported_at": manifest["exported_at"]}
    except Exception as exc:
        return {"status": "failed",
                "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _backup_lock.release()
