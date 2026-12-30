"""Phase 2.6b — startup recovery + backup integration tests.

All tests use synthetic databases (real production schema) in temp
directories and an in-memory fake of the GitHub Contents API. No live
GitHub calls, no production data. Covers the twelve mandated cases:
healthy start, missing-DB restore, missing credentials, missing /
invalid snapshots, corrupt DB protection, hash + schema rejection,
integrity/FK validation, no partial activation, preservation of IDs /
timestamps / provenance / quota, profile initialisation order, and
backup conflict/failure handling.
"""
import base64
import json
import os
import sqlite3
import tempfile

import yt_research.db as research_db
import yt_research.startup as startup
import yt_research.state_snapshots as ss

TOKEN = "fake-token-for-tests"


def assert_raises(exc_type, fn):
    try:
        fn()
    except exc_type as exc:
        return exc
    raise AssertionError(f"expected {exc_type.__name__} to be raised")


class FakeGitHub:
    def __init__(self):
        self.files = {}
        self.put_count = 0

    def __call__(self, method, url, headers, body):
        path = url.split("/contents/", 1)[1].split("?", 1)[0]
        if method == "GET":
            if path in self.files:
                return 200, json.dumps({
                    "content": base64.b64encode(self.files[path].encode()).decode(),
                    "sha": "fake-sha",
                }).encode()
            prefix = path.rstrip("/") + "/"
            entries = sorted({p[len(prefix):].split("/", 1)[0]
                              for p in self.files if p.startswith(prefix)})
            if entries:
                return 200, json.dumps(
                    [{"name": e, "type": "dir", "path": prefix + e} for e in entries]).encode()
            return 404, b'{"message": "Not Found"}'
        if method == "PUT":
            self.put_count += 1
            payload = json.loads(body.decode())
            if path in self.files and "sha" not in payload:
                return 422, b'{"message": "sha was not supplied"}'
            self.files[path] = base64.b64decode(payload["content"]).decode()
            return 201, b"{}"
        raise AssertionError(f"unexpected method {method}")


def _seed(conn):
    # The profile display name deliberately differs from profiles.yaml:
    # after a restore, the profiles row must carry the YAML name —
    # proving profiles were seeded from the YAML, before restoration.
    research_db.ensure_profile(conn, "curious-explorer", "SOURCE NAME")
    conn.execute("INSERT INTO runs (run_id, profile_key, started_at, finished_at, params_json, quota_cost, status) "
                 "VALUES (7, 'curious-explorer', '2026-12-29T08:00:00+00:00', '2026-12-29T08:01:00+00:00', '{}', 804, 'complete')")
    conn.execute("INSERT INTO videos (video_id, channel_id, channel_title, title, published_at, duration_seconds, format_class, first_seen_run, last_seen_run) "
                 "VALUES ('v1', 'UCa', 'Space Lab', 'مریخ کی کہانی', '2026-12-20T00:00:00+00:00', 300, 'long', 7, 7)")
    conn.execute("INSERT INTO quota_ledger (date_pt, units_used, units_cap) VALUES ('2026-12-29', 1008, 9000)")
    conn.execute("INSERT INTO quota_ledger (date_pt, units_used, units_cap) VALUES ('2026-12-30', 202, 9000)")
    conn.commit()


def _dump(conn):
    out = {}
    for table in ss.TABLES:
        columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        rows = [dict(zip(columns, values)) for values in conn.execute(f"SELECT * FROM {table}")]
        rows.sort(key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False))
        out[table] = rows
    return out


def _snapshot_in_repo(fake, tmp, name_suffix="src"):
    src_path = os.path.join(tmp, f"{name_suffix}.db")
    conn = research_db.connect(src_path)
    _seed(conn)
    dump = _dump(conn)
    store = ss.make_store("o", "private-repo", TOKEN, transport=fake)
    name, _files = ss.save_via_store(store, conn)
    conn.close()
    return name, dump


def test_healthy_starts_without_restoration():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "research.db")
        conn = research_db.connect(path)
        _seed(conn)
        before = _dump(conn)
        conn.close()
        result = startup.ensure_database(db_path=path, token=None)
        assert result["status"] == "healthy"
        conn = research_db.connect(path)
        assert _dump(conn) == before
        conn.close()


def test_missing_db_restores_valid_snapshot():
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeGitHub()
        name, dump = _snapshot_in_repo(fake, tmp)
        path = os.path.join(tmp, "research.db")
        result = startup.ensure_database(db_path=path, token=TOKEN, transport=fake)
        assert result["status"] == "restored"
        assert result["snapshot"] == name
        assert result["rows"] == 4
        conn = research_db.connect(path)
        assert _dump(conn) == dump  # IDs, timestamps, provenance, quota preserved
        total = conn.execute("SELECT SUM(units_used) FROM quota_ledger").fetchone()[0]
        assert total == 1210
        conn.close()


def test_profile_initialisation_order():
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeGitHub()
        _snapshot_in_repo(fake, tmp)
        path = os.path.join(tmp, "research.db")
        result = startup.ensure_database(db_path=path, token=TOKEN, transport=fake)
        assert result["status"] == "restored"
        conn = research_db.connect(path)
        row = conn.execute("SELECT display_name FROM profiles WHERE profile_key='curious-explorer'").fetchone()
        assert row[0] == "The Curious Explorer"  # from profiles.yaml, NOT the snapshot's source DB
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.close()


def test_missing_credentials_fail_safely():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "research.db")
        result = startup.ensure_database(db_path=path, token=None)
        assert result["status"] == "no-recovery" and result["reason"] == "credentials"
        assert not os.path.exists(path)  # no silent empty database created


def test_no_snapshots_fail_safely():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "research.db")
        result = startup.ensure_database(db_path=path, token=TOKEN, transport=FakeGitHub())
        assert result["status"] == "no-recovery" and result["reason"] == "no-snapshots"
        assert not os.path.exists(path)


def test_invalid_newest_snapshot_falls_back_to_older_valid():
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeGitHub()
        first, _ = _snapshot_in_repo(fake, tmp, "src1")
        second, _ = _snapshot_in_repo(fake, tmp, "src2")
        # corrupt the newer snapshot's payload (hash no longer matches)
        fake.files[f"state-snapshots/{second}/videos.json"] += " "
        path = os.path.join(tmp, "research.db")
        result = startup.ensure_database(db_path=path, token=TOKEN, transport=fake)
        assert result["status"] == "restored"
        assert result["snapshot"] == first  # the latest VALID snapshot
        assert result["skipped_invalid"]  # the invalid one was reported


def test_only_invalid_snapshot_fails_safely():
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeGitHub()
        name, _ = _snapshot_in_repo(fake, tmp)
        fake.files[f"state-snapshots/{name}/runs.json"] = "[]"
        path = os.path.join(tmp, "research.db")
        result = startup.ensure_database(db_path=path, token=TOKEN, transport=fake)
        assert result["status"] == "no-recovery" and result["reason"] == "no-valid-snapshot"
        assert not os.path.exists(path)


def test_incompatible_schema_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeGitHub()
        name, _ = _snapshot_in_repo(fake, tmp)
        manifest = json.loads(fake.files[f"state-snapshots/{name}/manifest.json"])
        manifest["schema"] = "state-snapshot/99"
        fake.files[f"state-snapshots/{name}/manifest.json"] = json.dumps(manifest)
        path = os.path.join(tmp, "research.db")
        result = startup.ensure_database(db_path=path, token=TOKEN, transport=fake)
        assert result["status"] == "no-recovery" and result["reason"] == "no-valid-snapshot"
        assert not os.path.exists(path)


def test_corrupt_database_is_not_overwritten():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "research.db")
        garbage = b"this is not a sqlite database at all" * 10
        with open(path, "wb") as fh:
            fh.write(garbage)
        result = startup.ensure_database(db_path=path, token=TOKEN, transport=FakeGitHub())
        assert result["status"] == "corrupt"
        assert "guidance" in result
        with open(path, "rb") as fh:
            assert fh.read() == garbage  # preserved exactly for investigation


def test_fk_violating_snapshot_is_not_activated():
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeGitHub()
        name, _ = _snapshot_in_repo(fake, tmp)
        # rewrite runs.json with a dangling profile reference, re-signed
        runs = json.loads(fake.files[f"state-snapshots/{name}/runs.json"])
        runs[0]["profile_key"] = "no-such-profile"
        text = json.dumps(runs, ensure_ascii=False)
        fake.files[f"state-snapshots/{name}/runs.json"] = text
        manifest = json.loads(fake.files[f"state-snapshots/{name}/manifest.json"])
        manifest["tables"]["runs"]["sha256"] = ss._sha256(text)
        fake.files[f"state-snapshots/{name}/manifest.json"] = json.dumps(manifest, indent=2, ensure_ascii=False)
        path = os.path.join(tmp, "research.db")
        result = startup.ensure_database(db_path=path, token=TOKEN, transport=fake)
        assert result["status"] == "no-recovery" and result["reason"] == "restore-failed"
        assert not os.path.exists(path)  # no partially activated database
        assert not os.path.exists(path + ".restore-tmp")


class RacingGitHub(FakeGitHub):
    """Simulates a second writer winning the race for the next snapshot
    name: the conflicting file appears after the listing is computed
    but before the save begins — the store must refuse, not overwrite."""

    def __init__(self):
        super().__init__()
        self.plant_after_listing = False

    def __call__(self, method, url, headers, body):
        result = super().__call__(method, url, headers, body)
        path = url.split("/contents/", 1)[1].split("?", 1)[0]
        if self.plant_after_listing and method == "GET" and path == "state-snapshots":
            self.plant_after_listing = False
            self.files["state-snapshots/state-000002/runs.json"] = '[{"run_id": 999}]'
        return result


def test_backup_saved_conflict_skipped_busy():
    with tempfile.TemporaryDirectory() as tmp:
        fake = RacingGitHub()
        path = os.path.join(tmp, "research.db")
        conn = research_db.connect(path)
        _seed(conn)
        conn.close()
        saved = startup.backup_now(db_path=path, token=TOKEN, transport=fake)
        assert saved["status"] == "saved" and saved["snapshot"] == "state-000001"
        assert saved["records"] == 4
        assert f"state-snapshots/state-000001/quota_ledger.json" in fake.files
        # conflict: a racing writer takes state-000002 with different data
        fake.plant_after_listing = True
        conflict = startup.backup_now(db_path=path, token=TOKEN, transport=fake)
        assert conflict["status"] == "failed" and "GitHubConflict" in conflict["error"]
        assert fake.files["state-snapshots/state-000002/runs.json"] == '[{"run_id": 999}]'  # not overwritten
        # skipped without a token
        assert startup.backup_now(db_path=path, token=None, transport=fake)["status"] == "skipped"
        # busy while another backup holds the lock
        startup._backup_lock.acquire()
        try:
            assert startup.backup_now(db_path=path, token=TOKEN, transport=fake)["status"] == "busy"
        finally:
            startup._backup_lock.release()


def test_backup_never_captures_uncommitted_data():
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeGitHub()
        path = os.path.join(tmp, "research.db")
        conn = research_db.connect(path)
        _seed(conn)
        conn.execute("PRAGMA journal_mode=WAL")
        writer = sqlite3.connect(path)
        writer.execute("BEGIN")
        writer.execute("INSERT INTO quota_ledger (date_pt, units_used, units_cap) VALUES ('2026-12-31', 777, 9000)")
        # (deliberately not committed)
        saved = startup.backup_now(db_path=path, token=TOKEN, transport=fake)
        assert saved["status"] == "saved"
        quota = json.loads(fake.files[f"state-snapshots/{saved['snapshot']}/quota_ledger.json"])
        assert [r["date_pt"] for r in quota] == ["2026-12-29", "2026-12-30"]
        writer.execute("ROLLBACK")
        writer.close()
        conn.close()
