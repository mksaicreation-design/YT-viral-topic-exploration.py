"""Phase 2.6c — persistent job records & execution controls (storage only).

All tests run on isolated synthetic databases created with the real
production schema. No production database is read, modified or deleted.
2.6c ships the ledger, not any caller: these tests cover the schema, the
db.py helpers, the duplicate-window guard, and the state-snapshot
integration (9 tables, subset-tolerant restore of pre-2.6c snapshots).
"""
import json
import os
import sqlite3
import tempfile

import yt_research.db as research_db
import yt_research.state_snapshots as ss


def assert_raises(exc_type, fn):
    try:
        fn()
    except exc_type as exc:
        return exc
    raise AssertionError(f"expected {exc_type.__name__} to be raised")


def _fresh_db(tmp, name):
    path = os.path.join(tmp, name)
    return research_db.connect(path), path


def _seed_profile(conn):
    conn.execute(
        "INSERT INTO profiles (profile_key, display_name, platform,"
        " external_id, niche, enabled) VALUES ('curious-explorer',"
        " 'The Curious Explorer', 'youtube', 'UCx', 'science', 1)")
    conn.commit()


PARAMS = {"days": 7, "max_per_keyword": 10, "max_subscribers": 3000,
          "min_views": 1000}
CADENCE = {"type": "weekly", "weekday": 0, "time_utc": "06:00"}


def _make_job(conn):
    return research_db.create_job(
        conn, "curious-standard-weekly", "standard_research",
        "curious-explorer", PARAMS, CADENCE, created_by="owner",
        notes="Monday research cycle")


# --- schema ---------------------------------------------------------------

def test_new_tables_exist_and_start_empty():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "jobs" in tables and "job_executions" in tables
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM job_executions").fetchone()[0] == 0
        conn.close()


def test_pre_2_6c_database_gains_tables_on_connect():
    """A database created before 2.6c (tables absent) gains them empty on
    connect, with its existing data untouched."""
    with tempfile.TemporaryDirectory() as tmp:
        conn, path = _fresh_db(tmp, "old.db")
        _seed_profile(conn)
        conn.execute(
            "INSERT INTO runs (run_id, profile_key, started_at, params_json,"
            " quota_cost, status) VALUES (1, 'curious-explorer',"
            " '2026-12-30T08:00:00+00:00', '{}', 804, 'complete')")
        conn.execute("DROP TABLE job_executions")
        conn.execute("DROP TABLE jobs")
        conn.commit()
        conn.close()
        conn2 = research_db.connect(path)
        assert conn2.execute(
            "SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert conn2.execute(
            "SELECT quota_cost FROM runs WHERE run_id = 1"
        ).fetchone()[0] == 804
        conn2.close()


# --- job definitions ------------------------------------------------------

def test_create_job_defaults_disabled_and_round_trips():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_profile(conn)
        job_id = _make_job(conn)
        job = research_db.get_job(conn, "curious-standard-weekly")
        assert job["job_id"] == job_id
        assert job["enabled"] == 0
        assert job["kind"] == "standard_research"
        assert json.loads(job["params_json"]) == PARAMS
        assert json.loads(job["cadence_json"]) == CADENCE
        assert job["created_by"] == "owner"
        assert job["created_at"]
        assert [j["job_key"] for j in research_db.list_jobs(conn)] == [
            "curious-standard-weekly"]
        conn.close()


def test_create_job_duplicate_key_refused():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_profile(conn)
        _make_job(conn)
        assert_raises(ValueError, lambda: _make_job(conn))
        assert len(research_db.list_jobs(conn)) == 1
        conn.close()


def test_create_job_unknown_kind_refused():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_profile(conn)
        assert_raises(ValueError, lambda: research_db.create_job(
            conn, "x", "hourly_magic", "curious-explorer", PARAMS, CADENCE,
            created_by="owner"))
        conn.close()


def test_set_job_enabled_toggles_only_the_flag():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_profile(conn)
        job_id = _make_job(conn)
        research_db.set_job_enabled(conn, job_id, True)
        job = research_db.get_job(conn, "curious-standard-weekly")
        assert job["enabled"] == 1
        assert json.loads(job["params_json"]) == PARAMS
        research_db.set_job_enabled(conn, job_id, False)
        assert research_db.get_job(
            conn, "curious-standard-weekly")["enabled"] == 0
        conn.close()


# --- execution ledger -----------------------------------------------------

def _seed_run(conn, run_id=1, cost=804):
    conn.execute(
        "INSERT INTO runs (run_id, profile_key, started_at, finished_at,"
        " params_json, quota_cost, status) VALUES (?, 'curious-explorer',"
        " '2026-12-30T08:00:00+00:00', '2026-12-30T08:01:00+00:00', '{}',"
        " ?, 'complete')", (run_id, cost))
    conn.commit()
    return run_id


def test_execution_lifecycle_links_run_and_quota():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_profile(conn)
        job_id = _make_job(conn)
        run_id = _seed_run(conn)
        ex = research_db.record_execution(conn, job_id)
        row = research_db.list_executions(conn, job_id)[0]
        assert row["status"] == "queued" and row["run_id"] is None
        research_db.start_execution(conn, ex)
        assert research_db.list_executions(
            conn, job_id)[0]["status"] == "running"
        research_db.finish_execution(conn, ex, "complete", run_id=run_id,
                                     quota_cost=804)
        row = research_db.list_executions(conn, job_id)[0]
        assert row["status"] == "complete"
        assert row["run_id"] == run_id and row["quota_cost"] == 804
        assert row["finished_at"] is not None
        conn.close()


def test_execution_skip_records_without_a_run():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_profile(conn)
        job_id = _make_job(conn)
        ex = research_db.record_execution(conn, job_id)
        research_db.finish_execution(conn, ex, "skipped_quota")
        row = research_db.list_executions(conn, job_id)[0]
        assert row["status"] == "skipped_quota"
        assert row["run_id"] is None and row["quota_cost"] == 0
        conn.close()


def test_finish_execution_rejects_non_terminal_status():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_profile(conn)
        job_id = _make_job(conn)
        ex = research_db.record_execution(conn, job_id)
        assert_raises(ValueError, lambda: research_db.finish_execution(
            conn, ex, "running"))
        conn.close()


def test_execution_quota_reconciles_with_runs():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_profile(conn)
        job_id = _make_job(conn)
        _seed_run(conn, run_id=1, cost=804)
        _seed_run(conn, run_id=2, cost=23)
        for run_id, cost in ((1, 804), (2, 23)):
            ex = research_db.record_execution(conn, job_id)
            research_db.finish_execution(conn, ex, "complete",
                                         run_id=run_id, quota_cost=cost)
        exec_total = conn.execute(
            "SELECT SUM(quota_cost) FROM job_executions").fetchone()[0]
        run_total = conn.execute(
            "SELECT SUM(quota_cost) FROM runs").fetchone()[0]
        assert exec_total == run_total == 827
        conn.close()


# --- duplicate-window guard ------------------------------------------------

def test_has_execution_in_window():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_profile(conn)
        job_id = _make_job(conn)
        ex = research_db.record_execution(conn, job_id)
        row = research_db.list_executions(conn, job_id)[0]
        inside = row["requested_at"]
        assert research_db.has_execution_in_window(
            conn, job_id, "2026-01-01T00:00:00+00:00",
            "2999-01-01T00:00:00+00:00") is True
        assert research_db.has_execution_in_window(
            conn, job_id, "2020-01-01T00:00:00+00:00",
            "2020-01-02T00:00:00+00:00") is False
        # A cancelled attempt does not block the window.
        research_db.finish_execution(conn, ex, "cancelled")
        assert research_db.has_execution_in_window(
            conn, job_id, "2026-01-01T00:00:00+00:00",
            "2999-01-01T00:00:00+00:00") is False
        assert inside  # requested_at was recorded
        conn.close()


# --- snapshot integration ---------------------------------------------------

def _seed_full(conn):
    _seed_profile(conn)
    _seed_run(conn, run_id=1, cost=804)
    conn.execute(
        "INSERT INTO quota_ledger (date_pt, units_used, units_cap)"
        " VALUES ('2026-12-30', 804, 9000)")
    job_id = research_db.create_job(
        conn, "curious-standard-weekly", "standard_research",
        "curious-explorer", PARAMS, CADENCE, created_by="owner")
    ex = research_db.record_execution(conn, job_id)
    research_db.finish_execution(conn, ex, "complete", run_id=1,
                                 quota_cost=804)
    conn.commit()
    return job_id


def test_export_covers_nine_tables():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_full(conn)
        files = ss.export_state(conn, exported_at="2026-12-30T17:00:00+00:00")
        manifest = json.loads(files["manifest.json"])
        assert set(manifest["tables"]) == set(ss.TABLES)
        assert len(ss.TABLES) == 9
        assert manifest["tables"]["jobs"]["rows"] == 1
        assert manifest["tables"]["job_executions"]["rows"] == 1
        conn.close()


def test_round_trip_preserves_jobs_and_executions():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_full(conn)
        before_jobs = research_db.list_jobs(conn)
        before_exec = research_db.list_executions(conn)
        files = ss.export_state(conn, exported_at="2026-12-30T17:00:00+00:00")
        conn.close()
        conn2, _ = _fresh_db(tmp, "b.db")
        _seed_profile(conn2)
        report = ss.restore_state(conn2, files)
        assert report["total_rows"] == json.loads(
            files["manifest.json"])["record_count"]
        assert research_db.list_jobs(conn2) == before_jobs
        assert research_db.list_executions(conn2) == before_exec
        # Repeat restore into the now non-empty DB is refused.
        assert_raises(ValueError, lambda: ss.restore_state(conn2, files))
        conn2.close()


def test_subset_snapshot_from_before_2_6c_restores():
    """A 7-table snapshot (the pre-2.6c format, e.g. state-000002) parses
    and restores with the job tables empty; every present file is still
    hash-verified."""
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_full(conn)
        files = ss.export_state(conn, exported_at="2026-12-30T17:00:00+00:00")
        # Rebuild the file set as a pre-2.6c snapshot: drop the two new
        # tables from the manifest and the file set, recount.
        manifest = json.loads(files["manifest.json"])
        removed = 0
        for table in ("jobs", "job_executions"):
            removed += manifest["tables"].pop(table)["rows"]
            files.pop(f"{table}.json")
        manifest["record_count"] -= removed
        files["manifest.json"] = json.dumps(manifest)
        conn.close()
        conn2, _ = _fresh_db(tmp, "b.db")
        _seed_profile(conn2)
        report = ss.restore_state(conn2, files)
        assert report["tables"]["jobs"] == 0
        assert report["tables"]["job_executions"] == 0
        assert report["tables"]["runs"] == 1
        assert research_db.list_jobs(conn2) == []
        conn2.close()


def test_manifest_with_unknown_table_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        conn, _ = _fresh_db(tmp, "a.db")
        _seed_full(conn)
        files = ss.export_state(conn, exported_at="2026-12-30T17:00:00+00:00")
        manifest = json.loads(files["manifest.json"])
        manifest["tables"]["mystery_table"] = {
            "file": "mystery_table.json", "rows": 0,
            "sha256": "0" * 64}
        files["manifest.json"] = json.dumps(manifest)
        files["mystery_table.json"] = "[]"
        assert_raises(ValueError, lambda: ss.parse_state_snapshot(files))
        conn.close()
