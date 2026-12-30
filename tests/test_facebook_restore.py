"""Phase 2.5b1 Restore All — offline tests.

Mocked GitHub transport (the FakeGitHub Contents-API fake) + isolated
temporary databases. Covers every mandated scenario: none/one/many
snapshots, corrupt CSV, invalid hash, missing manifest, missing
posts.csv, duplicates, repeated Restore All (idempotency), interrupted
restoration, GitHub retrieval failure, database write failure
(transaction rollback), mixed Pages, ordering by manifest export time,
analytics rebuild, and the individual restore path.
"""
import json
from unittest import mock

import yt_research.facebook_import as fb
from yt_research import db as research_db
from yt_research import facebook_restore as restore_mod
from yt_research.github_store import GitHubSnapshotStore
from test_github_store import FakeGitHub

PAGE_A = "1341329995730890"
PAGE_B = "103383494714955"


def _rec(post_id, page, reach, reactions, comments=0, shares=0, day="20"):
    return {"post_id": post_id, "page_id": page, "page_name": None,
            "title": f"Post {post_id}", "created_time": f"2026-12-{day}T10:00:00+00:00",
            "post_type": "Photo", "permalink": f"https://fb/{post_id}",
            "reach": reach, "impressions": None, "reactions": reactions,
            "comments": comments, "shares": shares, "video_views": None}


def _store_with(fake, snapshots):
    """snapshots: {name: (records, exported_at_override or None)}"""
    store = GitHubSnapshotStore("o", "r", "test-token", transport=fake)
    for name, (records, exported) in snapshots.items():
        files = fb.build_snapshot(records, {"filename": "export.csv"})
        if exported:
            manifest = json.loads(files["manifest.json"])
            manifest["exported_at"] = exported
            files["manifest.json"] = json.dumps(manifest, indent=2)
        store.save_snapshot(name, files)
    return store


def _counts(conn):
    imports = conn.execute("SELECT COUNT(*) FROM fb_imports").fetchone()[0]
    snaps = conn.execute("SELECT COUNT(*) FROM fb_post_snapshots").fetchone()[0]
    posts = conn.execute("SELECT COUNT(*) FROM fb_posts").fetchone()[0]
    return imports, snaps, posts


def test_no_snapshots(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    report = restore_mod.restore_all(_store_with(FakeGitHub(), {}), conn)
    assert report["discovered"] == 0 and report["complete"] is True
    assert report["operation_error"] is None and _counts(conn) == (0, 0, 0)
    conn.close()


def test_one_valid_snapshot(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {"import-000001": ([_rec("p1", PAGE_A, 1000, 50)], None)})
    report = restore_mod.restore_all(store, conn)
    assert report["complete"] is True and len(report["restored"]) == 1
    assert report["total_records"] == 1 and _counts(conn) == (1, 1, 1)
    analytics = fb.page_analytics(research_db.load_fb_posts(conn))
    assert analytics[PAGE_A]["best_post"]["value"] == 50
    conn.close()


def test_multiple_snapshots_mixed_pages_and_history(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {
        "import-000001": ([_rec("p1", PAGE_A, 1000, 50), _rec("p2", PAGE_A, 500, 10)], "2026-12-21T00:00:00+00:00"),
        "import-000002": ([_rec("p1", PAGE_A, 2500, 130), _rec("p2", PAGE_A, 700, 20)], "2026-12-28T00:00:00+00:00"),
        "import-000003": ([_rec("q1", PAGE_B, 900, 40)], "2026-12-28T01:00:00+00:00"),
    })
    report = restore_mod.restore_all(store, conn)
    assert report["complete"] is True and len(report["restored"]) == 3
    assert _counts(conn) == (3, 5, 3)  # 3 imports, 5 metric rows, 3 posts
    latest = {r["post_id"]: r for r in research_db.load_fb_posts(conn)}
    assert latest["p1"]["reach"] == 2500 and latest["p1"]["reactions"] == 130  # latest wins
    assert latest["q1"]["page_id"] == PAGE_B  # Pages never mixed
    conn.close()


def test_ordering_follows_manifest_time_not_name(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    # Names deliberately crossed against export times: import-000001 is
    # the LATER export. Restoration must follow the manifest times, so
    # the final "latest" metrics come from import-000001.
    store = _store_with(FakeGitHub(), {
        "import-000002": ([_rec("p1", PAGE_A, 100, 5)], "2026-12-01T00:00:00+00:00"),
        "import-000001": ([_rec("p1", PAGE_A, 999, 99)], "2026-12-05T00:00:00+00:00"),
    })
    report = restore_mod.restore_all(store, conn)
    assert [r["name"] for r in report["restored"]] == ["import-000002", "import-000001"]
    latest = research_db.load_fb_posts(conn)
    assert latest[0]["reach"] == 999
    conn.close()


def test_corrupt_csv_and_invalid_hash_fail_safely(tmp_path):
    fake = FakeGitHub()
    store = _store_with(fake, {
        "import-000001": ([_rec("p1", PAGE_A, 1000, 50)], None),
        "import-000002": ([_rec("p2", PAGE_A, 1000, 50)], None),
        "import-000003": ([_rec("p3", PAGE_A, 1000, 50)], None),
    })
    fake.files["fb-snapshots/import-000002/posts.csv"] += "tampered,row,here\n"  # hash mismatch
    manifest = json.loads(fake.files["fb-snapshots/import-000003/manifest.json"])
    manifest["posts_sha256"] = "0" * 64  # invalid hash
    fake.files["fb-snapshots/import-000003/manifest.json"] = json.dumps(manifest)
    conn = research_db.connect(str(tmp_path / "t.db"))
    report = restore_mod.restore_all(store, conn)
    assert report["complete"] is False
    assert [r["name"] for r in report["restored"]] == ["import-000001"]
    assert {f["name"] for f in report["failed"]} == {"import-000002", "import-000003"}
    assert _counts(conn) == (1, 1, 1)  # corrupt data never entered the DB
    conn.close()


def test_incomplete_pairs_are_skipped_not_restored(tmp_path):
    fake = FakeGitHub()
    store = _store_with(fake, {"import-000001": ([_rec("p1", PAGE_A, 1000, 50)], None)})
    # Hand-craft two incomplete snapshots directly in the store.
    files = fb.build_snapshot([_rec("p2", PAGE_A, 5, 1)], {"filename": "x.csv"})
    fake.files["fb-snapshots/import-000002/posts.csv"] = files["posts.csv"]      # manifest missing
    fake.files["fb-snapshots/import-000003/manifest.json"] = files["manifest.json"]  # posts.csv missing
    conn = research_db.connect(str(tmp_path / "t.db"))
    report = restore_mod.restore_all(store, conn)
    assert report["complete"] is False
    assert {s["name"] for s in report["skipped"]} == {"import-000002", "import-000003"}
    assert len(report["restored"]) == 1 and _counts(conn) == (1, 1, 1)
    conn.close()


def test_repeated_restore_all_is_idempotent(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {
        "import-000001": ([_rec("p1", PAGE_A, 1000, 50)], None),
        "import-000002": ([_rec("p1", PAGE_A, 2000, 90)], None),
    })
    first = restore_mod.restore_all(store, conn)
    assert first["complete"] is True
    before = _counts(conn)
    second = restore_mod.restore_all(store, conn)
    assert len(second["restored"]) == 0 and len(second["already_restored"]) == 2
    assert _counts(conn) == before  # no duplicate history, no new imports
    conn.close()


def test_individual_restore_and_its_idempotency(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {"import-000001": ([_rec("p1", PAGE_A, 1000, 50)], None)})
    one = restore_mod.restore_one(store, conn, "import-000001")
    assert one["status"] == "restored" and one["records"] == 1
    again = restore_mod.restore_one(store, conn, "import-000001")
    assert again["status"] == "already_restored" and _counts(conn) == (1, 1, 1)
    missing = restore_mod.restore_one(store, conn, "import-999999")
    assert missing["status"] == "skipped"
    conn.close()


def test_interrupted_restoration_continues_and_reports(tmp_path):
    fake = FakeGitHub()
    store = _store_with(fake, {
        "import-000001": ([_rec("p1", PAGE_A, 100, 5)], "2026-12-01T00:00:00+00:00"),
        "import-000002": ([_rec("p2", PAGE_A, 100, 5)], "2026-12-02T00:00:00+00:00"),
        "import-000003": ([_rec("p3", PAGE_A, 100, 5)], "2026-12-03T00:00:00+00:00"),
    })
    fake.fail_next("GET", "import-000002/manifest.json", "network")  # retrieval dies mid-run
    conn = research_db.connect(str(tmp_path / "t.db"))
    report = restore_mod.restore_all(store, conn)
    assert report["complete"] is False
    assert {r["name"] for r in report["restored"]} == {"import-000001", "import-000003"}
    assert {f["name"] for f in report["failed"]} == {"import-000002"}
    assert _counts(conn) == (2, 2, 2)  # failed snapshot left nothing behind
    conn.close()


def test_github_list_failure_is_an_operation_error(tmp_path):
    fake = FakeGitHub()
    store = _store_with(fake, {"import-000001": ([_rec("p1", PAGE_A, 100, 5)], None)})
    fake.fail_next("GET", "fb-snapshots", "500")
    conn = research_db.connect(str(tmp_path / "t.db"))
    report = restore_mod.restore_all(store, conn)
    assert report["operation_error"] and report["complete"] is False
    assert _counts(conn) == (0, 0, 0)
    conn.close()


def test_database_write_failure_rolls_back_whole_snapshot(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    good = _rec("p1", PAGE_A, 100, 5)
    bad = _rec("p2", PAGE_A, 100, 5)
    bad["reach"] = object()  # unbindable value -> the snapshot-row write fails mid-batch
    try:
        research_db.restore_fb_records(conn, [good, bad], PAGE_A, "github:import-000001")
        raise AssertionError("expected the write to fail")
    except Exception:
        pass
    # Atomicity: neither the import row nor the FIRST (valid) post survives.
    assert _counts(conn) == (0, 0, 0)
    assert research_db.find_fb_import(conn, "snapshot-restore", "github:import-000001") is None
    conn.close()


def test_restore_all_db_failure_marks_only_that_snapshot(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = _store_with(FakeGitHub(), {
        "import-000001": ([_rec("p1", PAGE_A, 100, 5)], None),
        "import-000002": ([_rec("p2", PAGE_A, 100, 5)], None),
    })
    real = research_db.restore_fb_records

    def flaky(conn_, records, page_label, filename_label, source="snapshot-restore", **kwargs):
        if filename_label == "github:import-000002":
            raise RuntimeError("simulated write failure")
        return real(conn_, records, page_label, filename_label, source)

    with mock.patch.object(research_db, "restore_fb_records", flaky):
        report = restore_mod.restore_all(store, conn)
    assert report["complete"] is False
    assert [r["name"] for r in report["restored"]] == ["import-000001"]
    assert [f["name"] for f in report["failed"]] == ["import-000002"]
    assert _counts(conn) == (1, 1, 1)
    conn.close()


def test_wiring():
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    app_src = root.joinpath("app.py").read_text(encoding="utf-8")
    assert "Restore All Facebook Snapshots" in app_src and "restore_all" in app_src
    assert "fb_restore_all_confirm" in app_src  # confirmation step exists
    mod_src = root.joinpath("yt_research", "facebook_restore.py").read_text(encoding="utf-8")
    assert "sha256" not in mod_src  # integrity logic NOT duplicated — parse_snapshot is reused
    assert "streamlit" not in mod_src
    assert "graph.facebook" not in mod_src
