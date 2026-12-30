"""Phase 2.6c hotfix — startup restore of pre-2.6c snapshots.

Regression tests for the defect found at the 2.6c deployment (30 Dec
2026): restore-on-startup rejected every pre-2.6c snapshot because the
store's strict loader demanded the full current file set (including
jobs.json / job_executions.json, which older snapshots do not carry),
before the subset-tolerant parser could run. The centrepiece test
pushes a real-format 7-table snapshot through the STORE and
ensure_database — the path the original 2.6c subset test bypassed.
All tests use synthetic databases and a fake GitHub transport.
"""
import base64
import json
import os
import tempfile

import yt_research.db as research_db
import yt_research.startup as startup
import yt_research.state_snapshots as ss
from yt_research.github_store import GitHubNotFound

TOKEN = "fake-token"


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
                    "content": base64.b64encode(
                        self.files[path].encode()).decode(),
                    "sha": "fake-sha",
                }).encode()
            prefix = path.rstrip("/") + "/"
            entries = sorted({p[len(prefix):].split("/", 1)[0]
                              for p in self.files if p.startswith(prefix)})
            if entries:
                return 200, json.dumps(
                    [{"name": e, "type": "dir", "path": prefix + e}
                     for e in entries]).encode()
            return 404, b'{"message": "Not Found"}'
        if method == "PUT":
            self.put_count += 1
            payload = json.loads(body.decode())
            if path in self.files and "sha" not in payload:
                return 422, b'{"message": "sha was not supplied"}'
            self.files[path] = base64.b64decode(payload["content"]).decode()
            return 201, b"{}"
        raise AssertionError(f"unexpected method {method}")


def _seed_source(tmp):
    """A database with real-shaped data, exported as a snapshot."""
    path = os.path.join(tmp, "source.db")
    conn = research_db.connect(path)
    conn.execute(
        "INSERT INTO profiles (profile_key, display_name, platform,"
        " external_id, niche, enabled) VALUES ('curious-explorer',"
        " 'The Curious Explorer', 'youtube', 'UCx', 'science', 1)")
    conn.execute(
        "INSERT INTO runs (run_id, profile_key, started_at, finished_at,"
        " params_json, quota_cost, status) VALUES (1, 'curious-explorer',"
        " '2026-12-30T13:34:18+00:00', '2026-12-30T13:34:18+00:00',"
        " '{\"days\": 7}', 2008, 'complete')")
    conn.execute(
        "INSERT INTO quota_ledger (date_pt, units_used, units_cap)"
        " VALUES ('2026-12-30', 2812, 9000)")
    conn.commit()
    return conn


def _subset_files(conn):
    """The export, rewritten as a pre-2.6c (7-table) snapshot: the two
    newest tables removed from the file set and the manifest, recounted
    — exactly the shape state-000001/2/3 have in the private repo."""
    files = ss.export_state(conn, exported_at="2026-12-30T16:01:35+00:00")
    manifest = json.loads(files["manifest.json"])
    removed = 0
    for table in ("jobs", "job_executions"):
        removed += manifest["tables"].pop(table)["rows"]
        files.pop(f"{table}.json")
    manifest["record_count"] -= removed
    files["manifest.json"] = json.dumps(manifest)
    return files


def _serve(fake, name, files):
    for filename, text in files.items():
        fake.files[f"state-snapshots/{name}/{filename}"] = text


# --- the regression test: store + startup + subset snapshot ---------------

def test_startup_restores_pre_2_6c_snapshot_through_store():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _seed_source(tmp)
        files = _subset_files(conn)
        conn.close()
        fake = FakeGitHub()
        _serve(fake, "state-000001", files)
        db_path = os.path.join(tmp, "research.db")  # missing, as post-reboot
        result = startup.ensure_database(
            db_path=db_path, token=TOKEN, transport=fake)
        assert result["status"] == "restored", result
        assert result["snapshot"] == "state-000001"
        assert result["rows"] == 2  # 1 run + 1 quota row
        restored = research_db.connect(db_path)
        assert restored.execute(
            "SELECT quota_cost FROM runs WHERE run_id = 1"
        ).fetchone()[0] == 2008
        assert restored.execute(
            "SELECT units_used FROM quota_ledger WHERE date_pt = '2026-12-30'"
        ).fetchone()[0] == 2812
        # The 2.6c tables exist (created by the schema) and are empty.
        assert restored.execute(
            "SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert restored.execute(
            "SELECT COUNT(*) FROM job_executions").fetchone()[0] == 0
        restored.close()


def test_startup_still_restores_full_current_snapshot():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _seed_source(tmp)
        job_id = research_db.create_job(
            conn, "curious-standard-weekly", "standard_research",
            "curious-explorer", {"days": 7}, {"type": "weekly"},
            created_by="owner")
        conn.commit()
        fake = FakeGitHub()
        store = ss.make_store("o", "private-repo", TOKEN, transport=fake)
        name, _files = ss.save_via_store(
            store, conn, exported_at="2026-12-30T17:00:00+00:00")
        conn.close()
        db_path = os.path.join(tmp, "research.db")
        result = startup.ensure_database(
            db_path=db_path, token=TOKEN, transport=fake)
        assert result["status"] == "restored", result
        restored = research_db.connect(db_path)
        jobs = research_db.list_jobs(restored)
        assert [j["job_id"] for j in jobs] == [job_id]
        assert jobs[0]["enabled"] == 0
        restored.close()


# --- the lenient loader -----------------------------------------------------

def test_lenient_loader_verifies_what_the_manifest_claims():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _seed_source(tmp)
        files = _subset_files(conn)
        conn.close()
        fake = FakeGitHub()
        store = ss.make_store("o", "private-repo", TOKEN, transport=fake)
        _serve(fake, "state-000001", files)
        data, manifest = ss.load_via_store_lenient(store, "state-000001")
        assert manifest["record_count"] == 2
        assert data["jobs"] == [] and data["job_executions"] == []
        assert len(data["runs"]) == 1
        # Tamper with a served file: the hash check still bites.
        fake.files["state-snapshots/state-000001/runs.json"] = "[]"
        assert_raises(ValueError, lambda: ss.load_via_store_lenient(
            store, "state-000001"))
        # A file the manifest names but GitHub lacks: hard error.
        _serve(fake, "state-000001", files)
        del fake.files["state-snapshots/state-000001/quota_ledger.json"]
        assert_raises(GitHubNotFound, lambda: ss.load_via_store_lenient(
            store, "state-000001"))


def test_strict_loader_contract_unchanged():
    """Facebook's store semantics are untouched: the strict loader still
    rejects a snapshot that lacks any configured file."""
    with tempfile.TemporaryDirectory() as tmp:
        conn = _seed_source(tmp)
        files = _subset_files(conn)
        conn.close()
        fake = FakeGitHub()
        store = ss.make_store("o", "private-repo", TOKEN, transport=fake)
        _serve(fake, "state-000001", files)
        exc = assert_raises(GitHubNotFound, lambda: store.load_snapshot(
            "state-000001"))
        assert "jobs.json" in str(exc)


def test_load_files_fetches_exactly_the_named_files():
    fake = FakeGitHub()
    store = ss.make_store("o", "private-repo", TOKEN, transport=fake)
    _serve(fake, "state-000007", {"manifest.json": "{}", "runs.json": "[]",
                                  "videos.json": "[]"})
    got = store.load_files("state-000007", ["manifest.json"])
    assert got == {"manifest.json": "{}"}
    assert_raises(GitHubNotFound, lambda: store.load_files(
        "state-000007", ["manifest.json", "quota_ledger.json"]))


# --- the health check --------------------------------------------------------

def test_health_check_accepts_pre_2_6c_database():
    """An existing database without the 2.6c tables is healthy, not
    corrupt: connect() creates the new tables on first use."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "research.db")
        conn = research_db.connect(path)
        conn.execute(
            "INSERT INTO profiles (profile_key, display_name, platform)"
            " VALUES ('curious-explorer', 'The Curious Explorer', 'youtube')")
        conn.execute("DROP TABLE job_executions")
        conn.execute("DROP TABLE jobs")
        conn.commit()
        conn.close()
        result = startup.ensure_database(
            db_path=path, token=TOKEN, transport=FakeGitHub())
        assert result["status"] == "healthy", result
        conn2 = research_db.connect(path)
        assert conn2.execute(
            "SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        conn2.close()
