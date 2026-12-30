"""Phase 2.5b2a — original timestamp preservation on snapshot restore.

Offline: mocked GitHub transport + isolated databases. Verifies that a
snapshot manifest's exported_at becomes the restored import's
imported_at and its metric rows' captured_at; that missing/invalid
exported_at falls back to the restore time; that multiple snapshots
keep their distinct original times; that repetition stays idempotent;
and that Historical Trends read the preserved times.
"""
import json
from datetime import datetime, timezone

import yt_research.facebook_import as fb
from yt_research import db as research_db
from yt_research import facebook_restore as restore_mod
from yt_research import facebook_trends as trends
from yt_research.github_store import GitHubSnapshotStore
from test_github_store import FakeGitHub

PAGE_A = "1341329995730890"
T1 = "2026-12-20T08:30:00+00:00"
T2 = "2026-12-27T09:45:00+00:00"


def _rec(post_id, reactions, reach=100):
    return {"post_id": post_id, "page_id": PAGE_A, "page_name": None,
            "title": f"Post {post_id}", "created_time": "2026-12-01T09:00:00+00:00",
            "post_type": "Photo", "permalink": None, "reach": reach,
            "impressions": None, "reactions": reactions, "comments": 0,
            "shares": 0, "video_views": None}


def _snapshot_files(records, exported_at="keep", drop=False):
    files = fb.build_snapshot(records, {"filename": "export.csv"})
    manifest = json.loads(files["manifest.json"])
    if drop:
        manifest.pop("exported_at", None)
    elif exported_at != "keep":
        manifest["exported_at"] = exported_at
    files["manifest.json"] = json.dumps(manifest, indent=2)
    return files


def _store_with(fake, named_files):
    store = GitHubSnapshotStore("o", "r", "test-token", transport=fake)
    for name, files in named_files.items():
        store.save_snapshot(name, files)
    return store


def _import_times(conn):
    return [r[0] for r in conn.execute(
        "SELECT imported_at FROM fb_imports ORDER BY import_id").fetchall()]


def _captured_times(conn):
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT captured_at FROM fb_post_snapshots ORDER BY captured_at").fetchall()]


def test_valid_exported_at_is_preserved(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {
        "import-000001": _snapshot_files([_rec("p1", 10)], exported_at=T1)})
    report = restore_mod.restore_all(store, conn)
    assert report["complete"] is True
    assert _import_times(conn) == [T1]           # NOT the restore time
    assert _captured_times(conn) == [T1]
    history = research_db.load_fb_post_history(conn)
    assert history[0]["imported_at"] == T1 and history[0]["captured_at"] == T1
    conn.close()


def test_missing_and_invalid_exported_at_fall_back(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {
        "import-000001": _snapshot_files([_rec("p1", 10)], drop=True),
        "import-000002": _snapshot_files([_rec("p1", 20)], exported_at="not-a-date"),
    })
    report = restore_mod.restore_all(store, conn)
    assert report["complete"] is True
    times = _import_times(conn)
    assert len(times) == 2 and all(t not in (T1, T2, "not-a-date") for t in times)
    for t in times:  # both fell back to a real, parseable restore time
        parsed = datetime.fromisoformat(t.replace("Z", "+00:00"))
        assert parsed.year >= 2026
    conn.close()


def test_multiple_snapshots_keep_distinct_original_times(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {
        "import-000001": _snapshot_files([_rec("p1", 10)], exported_at=T1),
        "import-000002": _snapshot_files([_rec("p1", 25)], exported_at=T2),
    })
    report = restore_mod.restore_all(store, conn)
    assert report["complete"] is True
    assert _import_times(conn) == [T1, T2]  # chronological, original
    history = research_db.load_fb_post_history(conn)
    page = trends.page_trends(history)[PAGE_A]
    assert page["gained_engagement_last_two"] == 15
    assert [s["imported_at"] for s in page["series"]] == [T1, T2]
    conn.close()


def test_repeated_restore_keeps_timestamps_and_no_duplicates(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {
        "import-000001": _snapshot_files([_rec("p1", 10)], exported_at=T1)})
    restore_mod.restore_all(store, conn)
    before = (conn.execute("SELECT COUNT(*) FROM fb_imports").fetchone()[0],
              conn.execute("SELECT COUNT(*) FROM fb_post_snapshots").fetchone()[0])
    second = restore_mod.restore_all(store, conn)
    assert len(second["already_restored"]) == 1
    after = (conn.execute("SELECT COUNT(*) FROM fb_imports").fetchone()[0],
             conn.execute("SELECT COUNT(*) FROM fb_post_snapshots").fetchone()[0])
    assert before == after == (1, 1) and _import_times(conn) == [T1]
    conn.close()


def test_trends_read_preserved_timestamps(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {
        "import-000001": _snapshot_files([_rec("p1", 10)], exported_at=T1),
        "import-000002": _snapshot_files([_rec("p1", 25)], exported_at=T2),
    })
    restore_mod.restore_all(store, conn)
    history = research_db.load_fb_post_history(conn)
    fresh = trends.freshness(history, [PAGE_A],
                             now=datetime(2026, 12, 30, tzinfo=timezone.utc))
    # Judged against the PRESERVED time (27 Dec), not the restore time.
    assert fresh[PAGE_A]["last_import_at"] == T2
    assert fresh[PAGE_A]["age_days"] == 2 and fresh[PAGE_A]["status"] == "Fresh"
    monthly = trends.period_comparison(history, "monthly")
    assert [p["period"] for p in monthly["periods"]] == ["2026-12"]
    conn.close()


def test_restore_one_and_db_level_fallback(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {
        "import-000001": _snapshot_files([_rec("p1", 10)], exported_at=T1)})
    one = restore_mod.restore_one(store, conn, "import-000001")
    assert one["status"] == "restored" and _import_times(conn) == [T1]
    # DB level: no timestamp -> now; invalid -> now; valid -> exact.
    research_db.restore_fb_records(conn, [_rec("p2", 5)], PAGE_A, "manual-a")
    research_db.restore_fb_records(conn, [_rec("p3", 5)], PAGE_A, "manual-b", timestamp="junk")
    research_db.restore_fb_records(conn, [_rec("p4", 5)], PAGE_A, "manual-c", timestamp=T2)
    times = _import_times(conn)
    assert times[0] == T1 and times[3] == T2
    assert times[1] != "junk" and times[2] != "junk"
    conn.close()
