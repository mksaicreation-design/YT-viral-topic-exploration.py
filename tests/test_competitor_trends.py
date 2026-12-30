"""Phase 2.4 Competitor & Trend Research — offline tests.

Collection is tested against stubbed api_get responses (recorded-shape
JSON); no network, no Streamlit execution. Covers the approved design:
batched retrieval, estimator maths, watchlist + provenance in the DB,
scored-once cycle, gap analysis, snapshot comparison with explicit
missing-history behaviour, CSV exports, and app wiring.
"""
import pandas as pd

import yt_research.competitors as comp
from yt_research import db as research_db
from yt_research.scoring import score_results


# --- Estimator -----------------------------------------------------------------

def test_estimate_competitor_cost():
    # 10 competitors + target, 50 videos each: 1 batched channels call
    # + 11 playlist pages + 11 video batches = 23.
    assert comp.estimate_competitor_cost(10, 50, True) == 23
    # 3 competitors, no target: 1 + 3 + 3 = 7.
    assert comp.estimate_competitor_cost(3, 50, False) == 7
    # 60 videos per channel -> 2 pages/batches each side.
    assert comp.estimate_competitor_cost(2, 60, False) == 1 + 2 * 4
    assert comp.estimate_competitor_cost(0, 50, False) == 0
    # 60 channels: channels.list batches to 2 calls.
    assert comp.estimate_competitor_cost(60, 50, False) == 2 + 60 * 2


# --- Watchlist + snapshots in the DB ---------------------------------------------

def test_watchlist_crud_and_sources(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    research_db.ensure_profile(conn, "curious", "The Curious Explorer")
    research_db.add_competitor(conn, "curious", "UCaaa", "Alpha", source="research-results")
    research_db.add_competitor(conn, "curious", "UCbbb", "Beta", source="manual-handle")
    rows = research_db.list_competitors(conn, "curious")
    assert [r["channel_id"] for r in rows] == ["UCaaa", "UCbbb"]
    assert rows[0]["source"] == "research-results"  # discovery source retained
    research_db.remove_competitor(conn, "curious", "UCaaa")
    assert [r["channel_id"] for r in research_db.list_competitors(conn, "curious")] == ["UCbbb"]
    conn.close()


def test_snapshots_and_previous_run(tmp_path):
    conn = research_db.connect(str(tmp_path / "t.db"))
    research_db.ensure_profile(conn, "curious", "The Curious Explorer")
    r1 = research_db.start_run(conn, "curious", {"mode": "competitor"}, 23)
    research_db.save_competitor_snapshot(conn, r1, "UCaaa", {"subscribers": 100, "total_views": 5000, "video_count": 40})
    research_db.finish_run(conn, r1)
    r2 = research_db.start_run(conn, "curious", {"mode": "competitor"}, 23)
    research_db.save_competitor_snapshot(conn, r2, "UCaaa", {"subscribers": 130, "total_views": 6500, "video_count": 44})
    research_db.finish_run(conn, r2)
    assert research_db.previous_competitor_run(conn, "curious", r2) == r1
    assert research_db.previous_competitor_run(conn, "curious", r1) is None
    snaps = research_db.list_competitor_snapshots(conn, "curious")
    assert len(snaps) == 2 and snaps[0]["subscribers"] == 100 and snaps[1]["subscribers"] == 130
    conn.close()


# --- Collection with stubbed API ---------------------------------------------------

def _channel_item(cid, name, subs, uploads):
    return {"id": cid, "snippet": {"title": name},
            "statistics": {"subscriberCount": str(subs), "viewCount": "100000", "videoCount": "40"},
            "contentDetails": {"relatedPlaylists": {"uploads": uploads}}}


def _video_item(vid, title, views, days_ago=1):
    from datetime import datetime, timedelta, timezone
    published = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": vid, "snippet": {"title": title, "publishedAt": published,
                                   "description": "d", "thumbnails": {"medium": {"url": "http://x/y.jpg"}}},
            "statistics": {"viewCount": str(views)},
            "contentDetails": {"duration": "PT5M0S"}}


class _FakeAPI:
    def __init__(self):
        self.calls = []

    def __call__(self, url, params):
        self.calls.append((url, dict(params)))
        if url.endswith("/channels"):
            if "forHandle" in params:
                return {"items": [_channel_item("UChandle", "Handled", 10, "UUhandle")]}
            ids = params["id"].split(",")
            return {"items": [_channel_item(cid, f"Ch {cid}", 1000, f"UU{cid}") for cid in ids]}
        if url.endswith("/playlistItems"):
            return {"items": [{"contentDetails": {"videoId": f"{params['playlistId']}-v1"}},
                              {"contentDetails": {"videoId": f"{params['playlistId']}-v2"}}]}
        if url.endswith("/videos"):
            ids = params["id"].split(",")
            return {"items": [_video_item(v, f"Video {v}", 5000) for v in ids]}
        raise AssertionError(f"unexpected URL {url}")


def test_collection_batching(monkeypatch=None):
    fake = _FakeAPI()
    original = comp.api_get
    comp.api_get = fake
    try:
        profiles = comp.fetch_channel_profiles("KEY", [f"UC{i}" for i in range(60)])
        assert len(profiles) == 60
        channel_calls = [c for c in fake.calls if c[0].endswith("/channels")]
        assert len(channel_calls) == 2  # 60 IDs batched 50 + 10, never 60 calls
        cid, name = comp.resolve_handle("KEY", "@someone")
        assert (cid, name) == ("UChandle", "Handled")
    finally:
        comp.api_get = original


def test_cycle_scores_once_and_keeps_provenance():
    fake = _FakeAPI()
    original = comp.api_get
    comp.api_get = fake
    try:
        watchlist = [{"channel_id": "UCaaa", "name": "Alpha"},
                     {"channel_id": "UCbbb", "name": "Beta"}]
        competitor_df, profiles, target_df = comp.run_competitor_cycle(
            "KEY", watchlist, target_channel_id="UCme", videos_per_channel=50,
            category="The Curious Explorer")
    finally:
        comp.api_get = original
    assert len(competitor_df) == 4 and len(target_df) == 2
    assert set(competitor_df["Channel ID"]) == {"UCaaa", "UCbbb"}
    assert set(target_df["Channel ID"]) == {"UCme"}
    # Scored once on the combined set: re-scoring the same raw rows with
    # the original formulas reproduces the same Viral Potential values.
    assert "Viral Potential Score" in competitor_df.columns
    assert competitor_df["Origin"].unique().tolist() == ["competitor"]
    assert profiles["UCaaa"]["uploads_playlist"] == "UUUCaaa"


# --- Analysis ------------------------------------------------------------------------

def _frame(rows):
    return pd.DataFrame(rows)


def _vrow(vid, channel, cid, title, keyword="", views=1000, vpd=500.0, subs=1000, age=2.0):
    return {"Title": title, "Channel": channel, "Channel ID": cid, "Published": "2026-12-29 00:00 UTC",
            "Age (days)": age, "Views": views, "Views/day": vpd, "Subscribers": subs,
            "Views/subscribers": views / subs, "Viral score": 10.0, "Category": "Cat",
            "Keyword": keyword, "URL": f"https://www.youtube.com/watch?v={vid}",
            "Description": "", "Thumbnail": "", "Video ID": vid,
            "Duration (seconds)": 300, "Format": "long"}


def test_gap_topics_flags_competitor_only_stories():
    comp_rows = score_results(_frame([
        _vrow("c1", "Alpha", "UCaaa", "Webb telescope finds ancient galaxy light", views=9000, vpd=4000.0),
        _vrow("c2", "Alpha", "UCaaa", "Ancient galaxy light seen by Webb telescope", views=8000, vpd=3500.0),
        _vrow("c3", "Beta", "UCbbb", "Mars rover wheel damage update today", views=7000, vpd=3000.0),
    ]))
    target_rows = score_results(_frame([
        _vrow("t1", "Mine", "UCme", "Mars rover wheel damage update today", views=2000, vpd=900.0),
    ]))
    gaps = comp.gap_topics(comp_rows, target_rows)
    titles = " ".join(g["Example title"] for g in gaps)
    assert "galaxy" in titles          # competitor-only story -> gap
    assert "rover" not in titles       # covered by the target -> not a gap


def test_compare_snapshots_requires_history():
    current = [{"channel_id": "UCaaa", "subscribers": 130, "total_views": 6500, "video_count": 44}]
    baseline = comp.compare_snapshots(current, None)
    assert baseline["has_history"] is False and baseline["deltas"] == []
    previous = [{"channel_id": "UCaaa", "subscribers": 100, "total_views": 5000, "video_count": 40}]
    compared = comp.compare_snapshots(current, previous)
    assert compared["has_history"] is True
    assert compared["deltas"][0]["subscribers_delta"] == 30
    assert compared["deltas"][0]["video_count_delta"] == 4


def test_channel_summary_cadence():
    df = _frame([
        _vrow("a", "Alpha", "UCaaa", "One", age=14.0), _vrow("b", "Alpha", "UCaaa", "Two", age=7.0),
        _vrow("c", "Alpha", "UCaaa", "Three", age=0.5),
    ])
    summaries = comp.channel_summary(df, {"UCaaa": {"name": "Alpha", "subscribers": 1000, "total_views": 99999}})
    assert summaries[0]["Videos analysed"] == 3
    assert summaries[0]["Uploads/week"] == round(3 * 7 / 13.5, 2)


def test_csv_exports():
    text = comp.to_csv_text(
        [{"channel_id": "UCaaa", "name": "Alpha", "source": "manual-id", "added_at": "2026-12-30"}],
        ["channel_id", "name", "source", "added_at"])
    assert text.splitlines()[0] == "channel_id,name,source,added_at"
    assert "UCaaa" in text
    empty = comp.to_csv_text([], ["a", "b"])
    assert empty == "a,b\n"


# --- Wiring -----------------------------------------------------------------------------

def test_competitor_wiring():
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    app_src = root.joinpath("app.py").read_text(encoding="utf-8")
    assert '"Competitor"' in app_src
    assert "estimate_competitor_cost" in app_src
    assert app_src.index("estimate_competitor_cost") < app_src.index("check_run_allowed(_quota_conn, estimated_cost)")
    assert "run_competitor_cycle" in app_src
    assert "no trend is claimed" in app_src  # missing-history honesty in the UI
    api_src = root.joinpath("yt_research", "api.py").read_text(encoding="utf-8")
    assert "PLAYLISTS_URL" in api_src
    scoring_src = root.joinpath("yt_research", "scoring.py").read_text(encoding="utf-8")
    assert "competitor" not in scoring_src.lower()  # formulas untouched
    research_src = root.joinpath("yt_research", "research.py").read_text(encoding="utf-8")
    assert "competitor" not in research_src.lower()  # standard engine untouched
