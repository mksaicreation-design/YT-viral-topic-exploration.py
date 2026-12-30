"""Phase 2.5b2 historical trend analytics — offline tests.

Synthetic histories in the exact shape of db.load_fb_post_history, plus
integration tests through the real DB and the Restore All path. Covers
the twenty mandated scenarios: insufficient history, valid comparisons,
chronology, absolute/percentage change, zero previous, missing metrics,
new posts, absent posts, irregular intervals, multiple Pages, duplicate
snapshots, restored snapshots, freshness, weekly/monthly comparisons,
unequal periods, CSV accuracy and record preservation.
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
PAGE_B = "103383494714955"
NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)


def _h(post_id, page, import_id, imported_at, reactions=None, comments=None,
       shares=None, reach=None, title=None, ptype="Photo", created="2026-12-01T09:00:00+00:00"):
    return {"post_id": post_id, "page_id": page, "created_time": created,
            "post_type": ptype, "title": title or f"Post {post_id}", "permalink": None,
            "import_id": import_id, "imported_at": imported_at, "captured_at": imported_at,
            "reach": reach, "impressions": None, "reactions": reactions,
            "comments": comments, "shares": shares, "video_views": None}


def _two_imports():
    t1, t2 = "2026-12-21T10:00:00+00:00", "2026-12-28T10:00:00+00:00"
    return [
        _h("p1", PAGE_A, 1, t1, reactions=40, comments=5, shares=5, reach=1000),   # eng 50
        _h("p2", PAGE_A, 1, t1, reactions=10, comments=0, shares=0, reach=500),    # eng 10
        _h("p1", PAGE_A, 2, t2, reactions=110, comments=10, shares=10, reach=2500),  # eng 130
        _h("p2", PAGE_A, 2, t2, reactions=20, comments=0, shares=0, reach=700),   # eng 20
        _h("p3", PAGE_A, 2, t2, reactions=40, comments=0, shares=0, reach=900),   # eng 40, NEW
    ]


def test_one_snapshot_is_insufficient():
    history = [_h("p1", PAGE_A, 1, "2026-12-21T10:00:00+00:00", reactions=50)]
    page = trends.page_trends(history)[PAGE_A]
    assert page["trend_possible"] is False and page["gained_engagement_last_two"] is None
    movement = trends.post_movements(history)[0]
    assert movement["status"] == "new" and movement["delta_engagement"] is None
    comparison = trends.period_comparison(history, "monthly")
    assert comparison["reliable"] is False and comparison["comparison"] is None
    assert comparison["note"] == trends.INSUFFICIENT_MESSAGE


def test_two_snapshots_gained_new_and_cumulative_are_distinct():
    page = trends.page_trends(_two_imports())[PAGE_A]
    assert page["trend_possible"] is True
    assert page["gained_engagement_last_two"] == 90          # (130-50) + (20-10), both-present only
    assert page["new_posts_engagement_latest"] == 40         # p3 reported separately
    assert page["cumulative_latest_engagement"] == 190       # 130+20+40 — labelled cumulative
    assert page["avg_engagement_latest"] == 63.3 and page["median_engagement_latest"] == 40
    assert page["best_posts"][0]["post_id"] == "p1"
    series = page["series"]
    assert [s["total_engagement"] for s in series] == [60, 190]


def test_movements_absolute_and_percentage():
    movements = {m["post_id"]: m for m in trends.post_movements(_two_imports())}
    assert movements["p1"]["delta_engagement"] == 80 and movements["p1"]["pct_engagement"] == 160.0
    assert movements["p1"]["delta_reach"] == 1500 and movements["p1"]["status"] == "growing"
    assert movements["p3"]["status"] == "new" and movements["p3"]["first_seen"].startswith("2026-12-28")
    movers = trends.biggest_movers(list(movements.values()))
    assert movers[0]["post_id"] == "p1"


def test_zero_previous_and_missing_metrics():
    t1, t2 = "2026-12-21T10:00:00+00:00", "2026-12-28T10:00:00+00:00"
    history = [
        _h("z1", PAGE_A, 1, t1, reactions=0, comments=0, shares=0),
        _h("z1", PAGE_A, 2, t2, reactions=30, comments=0, shares=0),
        _h("m1", PAGE_A, 1, t1),  # every metric missing
        _h("m1", PAGE_A, 2, t2),
    ]
    movements = {m["post_id"]: m for m in trends.post_movements(history)}
    assert movements["z1"]["delta_engagement"] == 30 and movements["z1"]["pct_engagement"] is None
    assert movements["z1"]["status"] == "growing"
    assert movements["m1"]["latest_engagement"] is None and movements["m1"]["status"] == "insufficient_metrics"
    page = trends.page_trends(history)[PAGE_A]
    assert page["cumulative_latest_engagement"] == 30  # missing never became zero-evidence


def test_absent_post_is_never_a_decline():
    t1, t2, t3 = ("2026-12-07T10:00:00+00:00", "2026-12-14T10:00:00+00:00",
                  "2026-12-21T10:00:00+00:00")
    history = [
        _h("gone", PAGE_A, 1, t1, reactions=100), _h("gone", PAGE_A, 2, t2, reactions=90),
        _h("stay", PAGE_A, 1, t1, reactions=10), _h("stay", PAGE_A, 2, t2, reactions=10),
        _h("stay", PAGE_A, 3, t3, reactions=10),
    ]
    movements = {m["post_id"]: m for m in trends.post_movements(history)}
    assert movements["gone"]["absent_from_latest"] is True
    assert movements["gone"]["delta_engagement"] == -10  # its own last two points
    page = trends.page_trends(history)[PAGE_A]
    assert page["gained_engagement_last_two"] == 0  # 'gone' excluded — not in the latest import


def test_duplicate_snapshots_show_unchanged():
    t1, t2 = "2026-12-21T10:00:00+00:00", "2026-12-28T10:00:00+00:00"
    history = [_h("p1", PAGE_A, 1, t1, reactions=50), _h("p1", PAGE_A, 2, t2, reactions=50)]
    movement = trends.post_movements(history)[0]
    assert movement["status"] == "unchanged" and movement["delta_engagement"] == 0
    assert trends.page_trends(history)[PAGE_A]["gained_engagement_last_two"] == 0


def test_multiple_pages_and_formats_and_frequency():
    history = _two_imports() + [
        _h("q1", PAGE_B, 1, "2026-12-21T10:00:00+00:00", reactions=5, ptype="Reel",
           created="2026-11-15T09:00:00+00:00"),
        _h("q1", PAGE_B, 2, "2026-12-28T10:00:00+00:00", reactions=15, ptype="Reel",
           created="2026-11-15T09:00:00+00:00"),
    ]
    pages = trends.page_trends(history)
    assert set(pages) == {PAGE_A, PAGE_B}
    assert pages[PAGE_B]["formats"][0]["post_type"] == "Reel"
    assert pages[PAGE_B]["posting_frequency"] == [{"month": "2026-11", "posts": 1}]
    assert pages[PAGE_A]["posting_frequency"] == [{"month": "2026-12", "posts": 3}]


def test_topics_need_three_posts():
    assert trends.page_trends(_two_imports())[PAGE_A]["topics"]  # 3 posts -> clusters computed
    small = [_h("p1", PAGE_A, 1, "2026-12-21T10:00:00+00:00", reactions=5),
             _h("p1", PAGE_A, 2, "2026-12-28T10:00:00+00:00", reactions=9)]
    assert trends.page_trends(small)[PAGE_A]["topics"] == []


def _period_history(dates_engagements):
    history = []
    for import_id, (day, eng) in enumerate(dates_engagements, start=1):
        history.append(_h("p1", PAGE_A, import_id, f"{day}T10:00:00+00:00", reactions=eng))
    return history


def test_weekly_and_monthly_comparisons():
    weekly = trends.period_comparison(_period_history([
        ("2026-12-07", 100), ("2026-12-09", 150), ("2026-12-14", 200), ("2026-12-16", 260)]), "weekly")
    assert weekly["reliable"] is True and len(weekly["periods"]) == 2
    assert weekly["comparison"]["previous_gained"] == 50 and weekly["comparison"]["current_gained"] == 110
    assert weekly["comparison"]["delta"] == 60 and weekly["comparison"]["pct"] == 120.0
    monthly = trends.period_comparison(_period_history([
        ("2026-11-05", 100), ("2026-11-20", 150), ("2026-12-05", 200), ("2026-12-20", 260)]), "monthly")
    assert monthly["reliable"] is True and monthly["comparison"]["current_gained"] == 110


def test_unequal_periods_are_not_compared():
    comparison = trends.period_comparison(_period_history([
        ("2026-11-05", 100), ("2026-12-05", 200), ("2026-12-20", 260), ("2026-12-28", 300)]), "monthly")
    assert comparison["reliable"] is False and comparison["comparison"] is None
    assert comparison["note"] == trends.INSUFFICIENT_MESSAGE
    assert len(comparison["periods"]) == 2  # per-period figures still shown honestly


def test_freshness_all_statuses():
    def hist(page, stamps):
        return [_h("p1", page, i + 1, s, reactions=10) for i, s in enumerate(stamps)]
    fresh = trends.freshness(hist(PAGE_A, ["2026-12-20T10:00:00+00:00", "2026-12-27T10:00:00+00:00"]), [PAGE_A], now=NOW)
    assert fresh[PAGE_A]["status"] == "Fresh" and fresh[PAGE_A]["age_days"] == 2
    due = trends.freshness(hist(PAGE_A, ["2026-12-01T10:00:00+00:00", "2026-12-15T10:00:00+00:00"]), [PAGE_A], now=NOW)
    assert due[PAGE_A]["status"] == "Due for update"
    stale = trends.freshness(hist(PAGE_A, ["2026-11-01T10:00:00+00:00", "2026-11-19T10:00:00+00:00"]), [PAGE_A], now=NOW)
    assert stale[PAGE_A]["status"] == "Stale"
    one = trends.freshness(hist(PAGE_A, ["2026-12-29T10:00:00+00:00"]), [PAGE_A], now=NOW)
    assert one[PAGE_A]["status"] == "Insufficient history" and one[PAGE_A]["trend_possible"] is False
    none = trends.freshness([], [PAGE_B], now=NOW)
    assert none[PAGE_B]["status"] == "No import history" and none[PAGE_B]["last_import_at"] is None
    unknown = trends.freshness(
        [_h("p1", PAGE_A, 1, None, reactions=5), _h("p1", PAGE_A, 2, None, reactions=9)],
        [PAGE_A], now=NOW)
    assert unknown[PAGE_A]["status"] == "Insufficient history"  # unknown date never called current


def test_irregular_intervals_still_order_chronologically():
    history = [
        _h("p1", PAGE_A, 3, "2027-01-09T10:00:00+00:00", reactions=90),
        _h("p1", PAGE_A, 1, "2026-12-01T10:00:00+00:00", reactions=10),
        _h("p1", PAGE_A, 2, "2026-12-03T10:00:00+00:00", reactions=40),
    ]
    page = trends.page_trends(history)[PAGE_A]
    assert [s["total_engagement"] for s in page["series"]] == [10, 40, 90]
    assert page["gained_engagement_last_two"] == 50


def test_csv_exports_are_accurate_and_safe():
    history = _two_imports()
    page_rows = trends.page_trend_rows(trends.page_trends(history), history)
    csv_text = trends.trends_csv(page_rows, trends.PAGE_TREND_COLUMNS)
    assert "Cumulative engagement (latest)" in csv_text and "190" in csv_text
    assert "2026-12-21" in csv_text and "2026-12-28" in csv_text  # source import timestamps
    movements = trends.post_movements(history)
    move_csv = trends.trends_csv(trends.movement_rows(movements), trends.MOVEMENT_COLUMNS)
    assert "p1" in move_csv and "growing" in move_csv
    evil = [dict(movements[0], title="=2+5+cmd|' /C calc'!A0")]
    safe_csv = trends.trends_csv(trends.movement_rows(evil), trends.MOVEMENT_COLUMNS)
    assert "'=2+5" in safe_csv  # formula injection neutralised by the shared exporter


def test_db_history_loader_and_record_preservation(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    store = GitHubSnapshotStore("o", "r", "tok", transport=FakeGitHub())
    recs_v1 = [{"post_id": "p1", "page_id": PAGE_A, "page_name": None, "title": "Cats",
                "created_time": "2026-12-01T09:00:00+00:00", "post_type": "Photo",
                "permalink": None, "reach": 100, "impressions": None, "reactions": 10,
                "comments": 0, "shares": 0, "video_views": None}]
    recs_v2 = [dict(recs_v1[0], reactions=25, reach=300)]
    store.save_snapshot("import-000001", fb.build_snapshot(recs_v1, {"filename": "a.csv"}))
    store.save_snapshot("import-000002", fb.build_snapshot(recs_v2, {"filename": "b.csv"}))
    report = restore_mod.restore_all(store, conn)
    assert report["complete"] is True
    before = (conn.execute("SELECT COUNT(*) FROM fb_post_snapshots").fetchone()[0],
              conn.execute("SELECT COUNT(*) FROM fb_imports").fetchone()[0])
    history = research_db.load_fb_post_history(conn)
    assert len(history) == 2 and history[0]["import_id"] < history[1]["import_id"]
    page = trends.page_trends(history)[PAGE_A]
    assert page["trend_possible"] is True and page["gained_engagement_last_two"] == 15
    # Analytics are read-only: nothing was written or altered.
    trends.post_movements(history)
    trends.period_comparison(history, "monthly")
    after = (conn.execute("SELECT COUNT(*) FROM fb_post_snapshots").fetchone()[0],
             conn.execute("SELECT COUNT(*) FROM fb_imports").fetchone()[0])
    assert before == after == (2, 2)
    conn.close()


def test_wiring():
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    app_src = root.joinpath("app.py").read_text(encoding="utf-8")
    assert "Historical Trends" in app_src and "fb_page_trends" in app_src
    assert "facebook_trends" in app_src and "load_fb_post_history" in app_src
    mod_src = root.joinpath("yt_research", "facebook_trends.py").read_text(encoding="utf-8")
    assert "streamlit" not in mod_src and "graph.facebook" not in mod_src
    assert "INSERT" not in mod_src and "UPDATE" not in mod_src  # analytics never write
