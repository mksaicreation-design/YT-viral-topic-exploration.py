"""Phase 2.6d — repository-channel triggers, atomic claims, equivalence.

Covers the final design's testable core: RepoFiles against a fake
GitHub transport; trigger timing/window validation; manual-run
equivalence; the atomic claim (including the concurrent-claim race:
exactly one execution, no partial records, integrity clean); and the
processing engine end-to-end with a stubbed fetch. All tests use
synthetic databases and the REAL current week as the execution
window (the ledger keys duplicate detection on requested_at, which
is real time — the window must contain it).
"""
import base64
import json
import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta, timezone

import yt_research.db as research_db
import yt_research.job_triggers as jt

NOW = datetime.now(timezone.utc)
WEEKDAY = NOW.weekday()
CADENCE = {"type": "weekly", "weekday": WEEKDAY, "time_utc": "00:00"}
PARAMS = {"keywords": ["Mars exploration", "space news this week"],
          "days": 7, "max_per_keyword": 10, "max_subscribers": 3000,
          "min_views": 1000, "region": "United Kingdom",
          "language": "English", "include_hidden_subscribers": False}


def assert_raises(exc_type, fn):
    try:
        fn()
    except exc_type as exc:
        return exc
    raise AssertionError(f"expected {exc_type.__name__} to be raised")


class FakeRepoFiles:
    """In-memory stand-in with RepoFiles' interface and semantics."""

    def __init__(self):
        self.files = {}

    def list_names(self, dir_path):
        prefix = dir_path.rstrip("/") + "/"
        return sorted(p[len(prefix):] for p in self.files
                      if p.startswith(prefix)
                      and "/" not in p[len(prefix):])

    def read(self, path):
        return self.files.get(path)

    def create(self, path, text, message):
        if path in self.files:
            if self.files[path] == text:
                return
            raise jt.RepoConflict(path)
        self.files[path] = text


class FakeGitHub:
    def __init__(self):
        self.files = {}

    def __call__(self, method, url, headers, body):
        path = url.split("/contents/", 1)[1].split("?", 1)[0]
        if method == "GET":
            if path in self.files:
                return 200, json.dumps({
                    "content": base64.b64encode(
                        self.files[path].encode()).decode(),
                    "sha": "fake"}).encode()
            prefix = path.rstrip("/") + "/"
            entries = sorted({p[len(prefix):].split("/", 1)[0]
                              for p in self.files
                              if p.startswith(prefix)})
            if entries:
                return 200, json.dumps(
                    [{"name": e, "type": "file", "path": prefix + e}
                     for e in entries]).encode()
            return 404, b'{"message": "Not Found"}'
        if method == "PUT":
            payload = json.loads(body.decode())
            name = path.rsplit("/", 1)[-1]
            if name.endswith(".json") and "/" in path:
                pass
            self.files[path] = base64.b64decode(
                payload["content"]).decode()
            return 201, b"{}"
        raise AssertionError(method)


def _db(tmp):
    path = os.path.join(tmp, "research.db")
    conn = research_db.connect(path)
    research_db.ensure_profile(conn, "curious-explorer",
                               "The Curious Explorer")
    return path, conn


def _job(conn, enabled=True, cadence=None, params=None, kind="standard_research"):
    job_id = research_db.create_job(
        conn, "curious-standard-weekly", kind, "curious-explorer",
        params if params is not None else PARAMS,
        cadence if cadence is not None else CADENCE,
        created_by="test")
    if enabled:
        research_db.set_job_enabled(conn, job_id, True)
    return research_db.get_job(conn, "curious-standard-weekly")


def _trigger_doc(nonce, job, now, **over):
    start, end, _s = jt.weekly_window(_job_cadence(job), now)
    doc = {"type": "execute", "nonce": nonce,
           "job_key": job["job_key"],
           "window_start": jt._fmt(start),
           "window_end": jt._fmt(end - timedelta(seconds=1)),
           "issued_at": jt._fmt(now - timedelta(minutes=1)),
           "expires_at": jt._fmt(now + timedelta(minutes=29))}
    doc.update(over)
    return doc


def _job_cadence(job):
    return json.loads(job["cadence_json"])


def _file_trigger(files, doc):
    files.create(f"{jt.PENDING_DIR}/trigger-{doc['nonce']}.json",
                 json.dumps(doc), "test trigger")


def _file_command(files, doc):
    files.create(f"{jt.COMMANDS_DIR}/command-{doc['nonce']}.json",
                 json.dumps(doc), "test command")


def _cmd(nonce, now, **fields):
    doc = {"nonce": nonce,
           "issued_at": jt._fmt(now - timedelta(minutes=1)),
           "expires_at": jt._fmt(now + timedelta(minutes=29))}
    doc.update(fields)
    return doc


# --- RepoFiles against the real Contents-API shape -------------------------

def test_repo_files_roundtrip_and_conflict():
    fake = FakeGitHub()
    files = jt.RepoFiles("o", "r", "tok", transport=fake)
    assert files.list_names("job-triggers/pending") == []
    files.create("job-triggers/pending/trigger-a.json", "{}", "m")
    assert files.read("job-triggers/pending/trigger-a.json") == "{}"
    assert files.list_names("job-triggers/pending") == ["trigger-a.json"]
    files.create("job-triggers/pending/trigger-a.json", "{}", "m")  # no-op
    assert_raises(jt.RepoConflict, lambda: files.create(
        "job-triggers/pending/trigger-a.json", "{ }", "m"))


# --- validation ---------------------------------------------------------------

def test_timing_validation_rules():
    job = {"job_key": "curious-standard-weekly",
           "cadence_json": json.dumps(CADENCE)}
    base = _trigger_doc("nonce-12345678", job, NOW)
    assert jt._validate_timing(base, NOW) is None
    future = dict(base, issued_at=jt._fmt(NOW + timedelta(minutes=10)))
    assert jt._validate_timing(future, NOW) == "issued_in_future"
    bad = dict(base, expires_at=base["issued_at"])
    assert jt._validate_timing(bad, NOW) == "bad_interval"
    long_ = dict(base, expires_at=jt._fmt(NOW + timedelta(minutes=31)))
    assert jt._validate_timing(long_, NOW) == "validity_too_long"
    old = _trigger_doc("nonce-12345678", job, NOW - timedelta(hours=2))
    assert jt._validate_timing(old, NOW) == "expired"
    assert jt._validate_trigger_window(base, job, NOW) is None
    shifted = dict(base, window_start=jt._fmt(NOW - timedelta(days=7)))
    assert jt._validate_trigger_window(shifted, job, NOW) == "window_mismatch"


def test_weekly_window_shape():
    start, end, scheduled = jt.weekly_window(CADENCE, NOW)
    assert start.weekday() == 0 and start.hour == 0
    assert end - start == timedelta(days=7)
    assert scheduled.weekday() == WEEKDAY and scheduled.hour == 0
    assert start <= NOW < end


# --- equivalence ----------------------------------------------------------------

def test_params_equivalence():
    job = {"kind": "standard_research", "params_json": json.dumps(PARAMS)}
    run_params = {"days": 7, "max_per_keyword": 10, "max_subscribers": 3000,
                  "min_views": 1000, "region": "United Kingdom",
                  "language": "English", "include_hidden_subscribers": False}
    kw = {"space news this week", "Mars exploration"}  # order-free
    assert jt.params_equivalent(job, run_params, kw)
    assert not jt.params_equivalent(
        job, run_params, {"Mars exploration"})  # subset: not provable
    assert not jt.params_equivalent(job, run_params, set())  # no evidence
    assert not jt.params_equivalent(
        job, dict(run_params, days=30), kw)  # different lookback
    assert not jt.params_equivalent(
        job, dict(run_params, mode="competitor"), kw)  # wrong mode


# --- the atomic claim -------------------------------------------------------------

def test_claim_single_then_duplicate():
    with tempfile.TemporaryDirectory() as tmp:
        path, conn = _db(tmp)
        job = _job(conn)
        window = jt.weekly_window(CADENCE, NOW)
        first = jt.claim_execution(path, job, window, NOW)
        assert first["outcome"] == "claimed", first
        second = jt.claim_execution(path, job, window, NOW)
        assert second["outcome"] == "duplicate", second
        rows = research_db.list_executions(conn, job_id=job["job_id"])
        assert len(rows) == 1 and rows[0]["status"] == "running"
        conn.close()


def test_claim_concurrent_race_exactly_one():
    for _round in range(5):
        with tempfile.TemporaryDirectory() as tmp:
            path, conn = _db(tmp)
            job = _job(conn)
            window = jt.weekly_window(CADENCE, NOW)
            barrier = threading.Barrier(2)
            outcomes = []

            def racer():
                barrier.wait()
                outcomes.append(
                    jt.claim_execution(path, job, window, NOW)["outcome"])

            threads = [threading.Thread(target=racer) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert sorted(outcomes) == ["claimed", "duplicate"], outcomes
            rows = research_db.list_executions(conn, job_id=job["job_id"])
            assert len(rows) == 1, rows
            check = sqlite3.connect(path)
            assert check.execute(
                "PRAGMA integrity_check").fetchone()[0] == "ok"
            assert check.execute(
                "PRAGMA foreign_key_check").fetchall() == []
            check.close()
            conn.close()


def test_claim_satisfied_by_completed_manual_run():
    with tempfile.TemporaryDirectory() as tmp:
        path, conn = _db(tmp)
        job = _job(conn)
        run_id = _seed_manual_run(conn, complete=True)
        window = jt.weekly_window(CADENCE, NOW)
        claim = jt.claim_execution(path, job, window, NOW)
        assert claim["outcome"] == "satisfied_by_manual", claim
        rows = research_db.list_executions(conn, job_id=job["job_id"])
        assert rows[0]["status"] == "skipped_duplicate"
        assert rows[0]["run_id"] == run_id
        conn.close()


def test_claim_deferred_by_running_manual_run():
    with tempfile.TemporaryDirectory() as tmp:
        path, conn = _db(tmp)
        job = _job(conn)
        _seed_manual_run(conn, complete=False)  # stays 'running'
        window = jt.weekly_window(CADENCE, NOW)
        claim = jt.claim_execution(path, job, window, NOW)
        assert claim["outcome"] == "deferred", claim
        assert research_db.list_executions(conn, job_id=job["job_id"]) == []
        conn.close()


def test_claim_contention_when_database_locked():
    with tempfile.TemporaryDirectory() as tmp:
        path, conn = _db(tmp)
        job = _job(conn)
        window = jt.weekly_window(CADENCE, NOW)
        locker = sqlite3.connect(path, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        locker.execute(
            "INSERT INTO job_executions (job_id, requested_at, status,"
            " trigger_source) VALUES (?, ?, 'queued', 'lock')",
            (job["job_id"], jt._fmt(NOW)))
        try:
            claim = jt.claim_execution(path, job, window, NOW)
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        # The claim either waited out the lock (impossible: it is held)
        # and timed out as contention, or — if the lock released in
        # time — saw the (rolled-back) state cleanly. Contention is the
        # designed outcome while the lock is held.
        assert claim["outcome"] == "contention", claim
        conn.close()


# --- the processing engine ---------------------------------------------------------

def _seed_manual_run(conn, complete=True):
    run_params = {"days": 7, "max_per_keyword": 10,
                  "max_subscribers": 3000, "min_views": 1000,
                  "region": "United Kingdom", "language": "English",
                  "include_hidden_subscribers": False}
    run_id = research_db.start_run(conn, "curious-explorer",
                                   run_params, 804)
    for kw in ("Mars exploration", "space news this week"):
        conn.execute("INSERT INTO videos (video_id) VALUES (?)",
                     (f"vid-{kw}",))
        conn.execute(
            "INSERT INTO video_snapshots (run_id, video_id,"
            " captured_at, keyword) VALUES (?, ?, ?, ?)",
            (run_id, f"vid-{kw}", jt._fmt(NOW), kw))
    conn.commit()
    if complete:
        research_db.finish_run(conn, run_id)
    return run_id


def _engine_setup(tmp, enabled=True):
    path, conn = _db(tmp)
    job = _job(conn, enabled=enabled)
    return path, conn, job, FakeRepoFiles()


def test_engine_full_cycle_and_duplicate_and_replay():
    with tempfile.TemporaryDirectory() as tmp:
        path, conn, job, files = _engine_setup(tmp)
        calls = []

        def execute(j):
            calls.append(j["job_key"])
            rid = research_db.start_run(conn, "curious-explorer",
                                        dict(PARAMS), 804)
            research_db.finish_run(conn, rid)
            return rid, 804

        _file_trigger(files, _trigger_doc("nonce-00000001", job, NOW))
        results = jt.process_triggers(conn, path, files, NOW, execute)
        assert [r["outcome"] for r in results] == ["executed"], results
        assert results[0]["run_id"] is not None
        assert results[0]["catch_up"] is True  # first ever run: prior week empty
        rows = research_db.list_executions(conn, job_id=job["job_id"])
        assert rows[0]["status"] == "complete" and rows[0]["quota_cost"] == 804
        # Replay of the same trigger file: nonce consumed, nothing happens.
        results2 = jt.process_triggers(conn, path, files, NOW, execute)
        assert results2 == [] and len(calls) == 1
        # A fresh trigger in the same window: duplicate, no fetch.
        _file_trigger(files, _trigger_doc("nonce-00000002", job, NOW))
        results3 = jt.process_triggers(conn, path, files, NOW, execute)
        assert [r["outcome"] for r in results3] == ["skipped_duplicate"]
        assert len(calls) == 1
        conn.close()


def test_engine_disabled_expired_mismatch_and_quota():
    with tempfile.TemporaryDirectory() as tmp:
        path, conn, job, files = _engine_setup(tmp, enabled=False)

        def execute(j):
            raise AssertionError("must not execute")

        _file_trigger(files, _trigger_doc("nonce-00000011", job, NOW))
        out = jt.process_triggers(conn, path, files, NOW, execute)
        assert out[0]["outcome"] == "skipped_disabled", out
        old = _trigger_doc("nonce-00000012", job, NOW - timedelta(hours=3))
        _file_trigger(files, old)
        out = jt.process_triggers(conn, path, files, NOW, execute)
        assert out[0]["outcome"] == "rejected:expired", out
        bad = _trigger_doc("nonce-00000013", job, NOW,
                           window_start=jt._fmt(NOW - timedelta(days=14)))
        _file_trigger(files, bad)
        out = jt.process_triggers(conn, path, files, NOW, execute)
        assert out[0]["outcome"] == "rejected:window_mismatch", out
        conn.close()
    with tempfile.TemporaryDirectory() as tmp:
        path, conn, job, files = _engine_setup(tmp)

        def refusing(j):
            raise jt.QuotaRefused("Quota guard: cap reached")

        _file_trigger(files, _trigger_doc("nonce-00000014", job, NOW))
        out = jt.process_triggers(conn, path, files, NOW, refusing)
        assert out[0]["outcome"] == "skipped_quota", out
        rows = research_db.list_executions(conn, job_id=job["job_id"])
        assert rows[0]["status"] == "skipped_quota"
        conn.close()


def test_engine_not_due_before_scheduled_time():
    with tempfile.TemporaryDirectory() as tmp:
        path, conn = _db(tmp)
        late = {"type": "weekly", "weekday": WEEKDAY, "time_utc": "23:59"}
        job = _job(conn, cadence=late)
        files = FakeRepoFiles()
        _file_trigger(files, _trigger_doc("nonce-00000021", job, NOW))
        out = jt.process_triggers(conn, path, files, NOW,
                                  lambda j: (1, 1))
        assert out[0]["outcome"] == "not_due", out
        conn.close()


def test_commands_create_enable_and_news_lane_refusal():
    with tempfile.TemporaryDirectory() as tmp:
        path, conn = _db(tmp)
        files = FakeRepoFiles()
        _file_command(files, _cmd("nonce-00000031", NOW, type="create",
                                  job_key="curious-standard-weekly",
                                  kind="standard_research",
                                  profile_key="curious-explorer",
                                  params=PARAMS, cadence=CADENCE,
                                  created_by="owner"))
        out = jt.process_commands(conn, files, NOW)
        assert out[0]["outcome"] == "created_disabled", out
        job = research_db.get_job(conn, "curious-standard-weekly")
        assert job["enabled"] == 0  # born disabled, always
        _file_command(files, _cmd("nonce-00000032", NOW, type="enable",
                                  job_key="curious-standard-weekly"))
        out = jt.process_commands(conn, files, NOW)
        assert out[0]["outcome"] == "enabled", out
        assert research_db.get_job(
            conn, "curious-standard-weekly")["enabled"] == 1
        # News Lane: creatable as a record, never enableable here.
        _file_command(files, _cmd("nonce-00000033", NOW, type="create",
                                  job_key="nl-job", kind="news_lane",
                                  profile_key="curious-explorer",
                                  params={}, cadence=CADENCE))
        jt.process_commands(conn, files, NOW)
        _file_command(files, _cmd("nonce-00000034", NOW, type="enable",
                                  job_key="nl-job"))
        out = jt.process_commands(conn, files, NOW)
        assert out[0]["outcome"] == "rejected:news_lane_excluded", out
        assert research_db.get_job(conn, "nl-job")["enabled"] == 0
        conn.close()


def test_commands_apply_in_issued_order_not_filename_order():
    """Regression (live pilot, 30 Dec 2026): the enable command's UUID
    filename sorted before the create's, so filename order rejected
    the enable as unknown_job. Commands must apply in issued order."""
    with tempfile.TemporaryDirectory() as tmp:
        path, conn = _db(tmp)
        files = FakeRepoFiles()
        create = _cmd("zzzzzzzz-create-nonce", NOW, type="create",
                      job_key="curious-standard-weekly",
                      kind="standard_research",
                      profile_key="curious-explorer",
                      params=PARAMS, cadence=CADENCE, created_by="owner")
        enable = _cmd("aaaaaaaa-enable-nonce",
                      NOW + timedelta(seconds=5), type="enable",
                      job_key="curious-standard-weekly")
        _file_command(files, create)
        _file_command(files, enable)
        out = jt.process_commands(conn, files, NOW)
        assert [r["outcome"] for r in out] == ["created_disabled",
                                               "enabled"], out
        assert research_db.get_job(
            conn, "curious-standard-weekly")["enabled"] == 1
        conn.close()
