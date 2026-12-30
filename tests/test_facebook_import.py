"""Phase 2.5a Facebook CSV Import — offline tests with synthetic exports.

Covers the 17 mandated areas: valid + alternative-format imports,
missing columns, invalid dates, empty/malformed files, duplicates,
multi-Page imports, missing metrics (never zero), invalid numerics,
large files, import history, snapshot persistence/recovery across a
simulated restart, concurrent-write protection, export safety,
cross-platform gaps, and wiring/regression guards.
"""
import hashlib
import json

import pandas as pd

import yt_research.facebook_import as fb
from yt_research import db as research_db


def assert_raises(exc_type, fn):
    try:
        fn()
    except exc_type:
        return
    raise AssertionError(f"expected {exc_type.__name__} to be raised")

PAGE_A = "1341329995730890"
PAGE_B = "103383494714955"

STANDARD_CSV = (
    "Post ID,Page ID,Title,Publish Time,Post Type,Permalink,Reach,Reactions,Comments,Shares\n"
    f"p1,{PAGE_A},Cats love sunny windows,2026-12-20 10:00:00,Photo,https://fb/p1,1000,50,5,2\n"
    f"p2,{PAGE_A},Kitten learns to climb stairs,2026-12-21 11:00:00,Video,https://fb/p2,3000,200,20,10\n"
    f"p3,{PAGE_A},Cats love sunny windowsills at noon,2026-12-22 12:00:00,Photo,https://fb/p3,900,40,4,1\n"
).encode()

ALT_CSV = (
    "post_id,Post Message,Date,Type,Post Reach,Likes,Post Comments,Post Shares,Video Views\n"
    "x1,Dogs react to thunder sounds,12/25/2026 09:30,Video,5000,300,25,7,12000\n"
    "x2,Puppy training basics for beginners,12/26/2026 09:30,Video,4000,250,18,5,9000\n"
).encode()


def _parse(data, page=PAGE_A):
    return fb.parse_facebook_csv(data, page, "test.csv")


# 1. Valid Business Suite import
def test_valid_import():
    result = _parse(STANDARD_CSV)
    assert result["ok"] and result["imported"] == 3 and result["rejected"] == 0
    first = result["records"][0]
    assert first["post_id"] == "p1" and first["reach"] == 1000 and first["reactions"] == 50
    assert first["page_id"] == PAGE_A


# 2. Alternative column names
def test_alternative_column_names():
    result = _parse(ALT_CSV, PAGE_B)
    assert result["ok"] and result["imported"] == 2
    rec = result["records"][0]
    assert rec["title"].startswith("Dogs react") and rec["reach"] == 5000
    assert rec["video_views"] == 12000 and rec["created_time"].startswith("2026-12-25")


# 3. Missing columns -> reported, metrics missing (not zero)
def test_missing_columns_reported():
    data = b"Post ID,Title,Publish Time\np9,Hello world,2026-12-01 08:00:00\n"
    result = _parse(data)
    assert result["ok"]
    assert any("not present" in w for w in result["warnings"])
    assert result["records"][0]["reach"] is None  # missing, NOT zero


def test_missing_date_column_is_a_clear_error():
    result = _parse(b"Post ID,Title\np1,No dates here\n")
    assert not result["ok"] and "date" in result["error"].lower()


# 4. Invalid dates are rejected per row
def test_invalid_dates_rejected():
    data = ("Post ID,Title,Publish Time,Reach\n"
            "p1,Good row,2026-12-01 08:00:00,10\n"
            "p2,Bad row,not-a-date,10\n").encode()
    result = _parse(data)
    assert result["ok"] and result["imported"] == 1 and result["rejected"] == 1


# 5. Empty CSV
def test_empty_csv():
    assert not _parse(b"")["ok"]
    assert not _parse(b"Post ID,Title,Publish Time\n")["ok"]


# 6. Malformed CSV
def test_malformed_csv():
    result = _parse(b"\x89PNG\r\n\x1a\nnot a csv at all \x00\x01")
    assert not result["ok"]


# 7 + 8. Duplicates and multi-Page imports (DB layer)
def test_duplicates_and_multi_page(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    research_db.ensure_fb_page(conn, PAGE_A, "fb-a", "Page A")
    research_db.ensure_fb_page(conn, PAGE_B, "fb-b", "Page B")
    first = _parse(STANDARD_CSV)
    imp1 = research_db.record_fb_import(conn, PAGE_A, "csv", "a.csv", 3, 0, 0, "complete", [])
    added = sum(research_db.upsert_fb_post(conn, r) for r in first["records"])
    for r in first["records"]:
        research_db.save_fb_snapshot_row(conn, imp1, r)
    assert added == 3
    # Re-import of the same file: every post is a duplicate.
    again = _parse(STANDARD_CSV)
    assert sum(research_db.upsert_fb_post(conn, r) for r in again["records"]) == 0
    # Second Page imports independently.
    second = _parse(ALT_CSV, PAGE_B)
    assert sum(research_db.upsert_fb_post(conn, r) for r in second["records"]) == 2
    assert len(research_db.load_fb_posts(conn)) == 5
    assert len(research_db.load_fb_posts(conn, PAGE_A)) == 3
    conn.close()


def test_file_with_own_page_column_overrides_selection():
    data = ("Post ID,Page ID,Title,Publish Time\n"
            f"q1,{PAGE_B},Cross posted story,2026-12-10 10:00:00\n").encode()
    result = _parse(data, PAGE_A)  # selected A, file says B
    assert result["records"][0]["page_id"] == PAGE_B


# 9 + 10. Missing metrics stay missing; invalid numerics -> missing
def test_missing_and_invalid_metrics():
    data = ("Post ID,Title,Publish Time,Reach,Reactions\n"
            "p1,No metrics row,2026-12-01 08:00:00,,\n"
            "p2,Bad numbers,2026-12-01 09:00:00,abc,-5\n").encode()
    result = _parse(data)
    assert result["ok"] and result["imported"] == 2
    assert result["records"][0]["reach"] is None
    assert result["records"][1]["reach"] is None and result["records"][1]["reactions"] is None
    assert fb.engagement_of(result["records"][0]) is None  # never invented


# 11. Large file handling
def test_large_file_rejected():
    rows = ["Post ID,Title,Publish Time"] + [f"p{i},T{i},2026-12-01 08:00:00" for i in range(fb.MAX_ROWS + 1)]
    result = _parse("\n".join(rows).encode())
    assert not result["ok"] and "limit" in result["error"]


# 12. Import history
def test_import_history(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    research_db.record_fb_import(conn, PAGE_A, "csv", "a.csv", 3, 0, 0, "complete", [])
    research_db.record_fb_import(conn, PAGE_A, "csv", "b.csv", 2, 2, 1, "partial", ["w"])
    history = research_db.list_fb_imports(conn)
    assert len(history) == 2 and history[0]["status"] == "partial"
    assert history[0]["duplicates"] == 2 and history[1]["records_imported"] == 3
    conn.close()


# 13 + 14. Snapshot persistence across a simulated restart + recovery
def test_snapshot_roundtrip_and_restart(tmp_path):
    records = _parse(STANDARD_CSV)["records"]
    files = fb.build_snapshot(records, {"filename": "a.csv"})
    store = fb.LocalSnapshotStore(tmp_path / "snaps")
    store.save("import-1", files)
    # Simulated restart: brand-new DB, data only from the snapshot files.
    restored, manifest = fb.parse_snapshot(store.load("import-1"))
    assert manifest["record_count"] == 3
    conn = research_db.connect(str(tmp_path / "fresh.db"))
    assert sum(research_db.upsert_fb_post(conn, r) for r in restored) == 3
    analytics = fb.page_analytics(research_db.load_fb_posts(conn))
    assert analytics[PAGE_A]["posts"] == 3
    conn.close()
    # Tampered snapshot fails its integrity check.
    bad = dict(files)
    bad["posts.csv"] = files["posts.csv"].replace("1000", "9999")
    assert_raises(ValueError, lambda: fb.parse_snapshot(bad))


# 15. Concurrent/conflicting write protection
def test_snapshot_conflict_protection(tmp_path):
    store = fb.LocalSnapshotStore(tmp_path / "snaps")
    files = fb.build_snapshot(_parse(STANDARD_CSV)["records"], {"filename": "a.csv"})
    store.save("import-1", files)
    store.save("import-1", files)  # identical re-save is an idempotent no-op
    other = fb.build_snapshot(_parse(ALT_CSV, PAGE_B)["records"], {"filename": "b.csv"})
    assert_raises(fb.SnapshotConflict, lambda: store.save("import-1", other))


# 16. CSV export safety (formula injection)
def test_export_formula_injection():
    rows = [{"post_id": "p1", "page_id": PAGE_A, "page_name": None,
             "title": "=HYPERLINK(\"http://evil\")", "created_time": "2026-12-01T08:00:00+00:00",
             "post_type": "Photo", "permalink": None, "reach": 1, "impressions": None,
             "reactions": None, "comments": None, "shares": None, "video_views": None}]
    text = fb.export_csv(rows, fb.CANONICAL_COLUMNS)
    assert "'=HYPERLINK" in text
    assert fb.sanitize_cell("+cmd") == "'+cmd" and fb.sanitize_cell("plain") == "plain"


# 17. Cross-platform + cross-Page gap analysis
def test_gap_analyses():
    records_a = _parse(STANDARD_CSV)["records"]
    records_b = _parse(ALT_CSV, PAGE_B)["records"]
    gaps = fb.cross_page_gaps(records_a + records_b)
    assert PAGE_A in gaps and PAGE_B in gaps  # disjoint topics -> gaps both ways
    yt = pd.DataFrame([
        {"Title": "Webb telescope finds ancient galaxy light", "Keyword": "", "Video ID": "y1",
         "URL": "https://youtu.be/y1"},
        {"Title": "Cats love sunny windows", "Keyword": "", "Video ID": "y2",
         "URL": "https://youtu.be/y2"},
    ])
    yt_gaps = fb.youtube_to_facebook_gaps(records_a, yt)
    titles = " ".join(g["YouTube example"] for g in yt_gaps)
    assert "galaxy" in titles and "Cats love" not in titles


def test_page_analytics_honesty():
    records = _parse(STANDARD_CSV)["records"]
    analytics = fb.page_analytics(records)[PAGE_A]
    assert analytics["posts"] == 3 and analytics["posts_per_week"] is not None
    assert analytics["best_post"]["value"] == 230  # 200+20+10, from real fields
    assert analytics["metrics"]["impressions"]["total"] is None  # absent in export


# 18. Wiring / regression guards
def test_facebook_wiring():
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    app_src = root.joinpath("app.py").read_text(encoding="utf-8")
    assert '"Facebook"' in app_src and "parse_facebook_csv" in app_src
    assert "graph.facebook.com" not in app_src  # no Graph API in this phase
    fb_src = root.joinpath("yt_research", "facebook_import.py").read_text(encoding="utf-8")
    assert "requests" not in fb_src and "access_token" not in fb_src  # no network, no tokens
    for name in ("scoring.py", "research.py", "quota.py", "news_lane.py", "competitors.py"):
        src = root.joinpath("yt_research", name).read_text(encoding="utf-8")
        assert "facebook" not in src.lower(), name
