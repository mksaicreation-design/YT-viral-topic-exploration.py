"""Stage 1 improvements — offline tests (no network, no Streamlit).

Covers: profile defaults (region/language), story clustering on the real
titles from the 30 Dec 2026 validation run, the run-history query, and
source wiring in app.py. Scoring formulas are untouched (parity suite).
"""
import pandas as pd

from yt_research import db as research_db
from yt_research.clustering import add_cluster_columns, title_tokens
from yt_research.profiles import (
    language_label_for,
    load_defaults,
    region_label_for,
)


# --- Fix 1: profile region/language defaults -------------------------------

def test_load_defaults_from_profiles_yaml():
    defaults = load_defaults()
    assert defaults.get("region") == "GB"
    assert defaults.get("language") == "en"


def test_region_language_labels():
    assert region_label_for("GB") == "United Kingdom"
    assert region_label_for("gb") == "United Kingdom"
    assert region_label_for("US") == "United States"
    assert region_label_for("XX") is None
    assert region_label_for(None) is None
    assert language_label_for("en") == "English"
    assert language_label_for("fr") is None
    assert language_label_for(None) is None


# --- Fix 4: story clustering (real titles, 30 Dec 2026 run) ----------------

def _df(rows):
    return pd.DataFrame(rows, columns=["Title", "Keyword", "Viral Potential Score"])


def _cluster_of(df, title):
    row = df[df["Title"] == title].iloc[0]
    return row["Story cluster"], row["Cluster size"]


WHEEL_NASA = "NASA has a plan to tear this wheel apart with a rock"
WHEEL_BROKEN = "A broken wheel. A doomed rover. And a plan that could save Mars."
WHEEL_CONQUER = "The Broken Wheel That Will Conquer Mars"
ROVER_WORDS = "The Mars Rover's Real Last Words Will Break Your Heart"
WHEEL_RUSSIAN = "Как сломанное колесо марсохода НАСА поможет человечеству покорить Марс 🚀 #shorts"


def test_clustering_mars_rover_wheel_story():
    df = add_cluster_columns(_df([
        (WHEEL_NASA, "NASA latest discoveries", 75),
        (WHEEL_BROKEN, "Mars exploration", 66),
        (WHEEL_CONQUER, "Mars exploration", 48),
        (ROVER_WORDS, "Mars exploration", 64),
        (WHEEL_RUSSIAN, "Mars exploration", 67),
    ]))
    c_nasa, _ = _cluster_of(df, WHEEL_NASA)
    c_broken, s_broken = _cluster_of(df, WHEEL_BROKEN)
    c_conquer, _ = _cluster_of(df, WHEEL_CONQUER)
    c_words, _ = _cluster_of(df, ROVER_WORDS)
    c_russian, s_russian = _cluster_of(df, WHEEL_RUSSIAN)
    # The three English wheel-rescue stories cluster together...
    assert c_nasa == c_broken == c_conquer
    assert s_broken == 3
    # ...the rover farewell is a different story...
    assert c_words != c_broken
    # ...and the Russian title cannot be matched by this heuristic
    # (documented limitation): it stays a singleton.
    assert s_russian == 1


def test_clustering_black_hole_topics_stay_separate():
    df = add_cluster_columns(_df([
        ("How to Make a Black Hole and Get Away with It", "black holes explained", 51),
        ("Can We Create a Black Hole in a Lab?", "black holes explained", 51),
        ("What If a Black Hole Hit Earth Tomorrow?", "black holes explained", 27),
        ("The Shadow That Switches Off the Sun (August 2, 2027)", "scientific mysteries of the universe", 72),
    ]))
    clusters = df["Story cluster"].tolist()
    # Same topic, different stories: keyword tokens are excluded, so the
    # three black-hole videos must NOT merge; the eclipse video neither.
    assert len(set(clusters)) == 4


def test_clustering_vague_clickbait_pair_stays_separate():
    # Accepted false negative, by design: once hashtags (platform
    # metadata, not story words) are stripped, these two vague "new
    # planet" clickbait titles share only ONE story token ("planet"),
    # below the >= 2 threshold. The heuristic prefers precision —
    # a missed merge is recoverable by eye; a false merge hides videos.
    df = add_cluster_columns(_df([
        ("New planet 😱 A New Planet Has Appeared! Scientists Confirm! #space #planet #universe #facts", "new exoplanets discovered", 27),
        ("They May Have Found a NEW PLANET! #space #spacefacts #shorts #nasa", "new exoplanets discovered", 19),
        ("How the Solar System Really Moves 🪐", "solar system facts", 84),
    ]))
    clusters = df["Story cluster"].tolist()
    assert len(set(clusters)) == 3
    assert (df["Cluster size"] == 1).all()


def test_clustering_preserves_rows_and_scores():
    base = _df([
        (WHEEL_BROKEN, "Mars exploration", 66),
        (WHEEL_CONQUER, "Mars exploration", 48),
    ])
    out = add_cluster_columns(base)
    assert len(out) == len(base)
    assert out["Viral Potential Score"].tolist() == [66, 48]
    assert "Story cluster" in out.columns and "Cluster size" in out.columns


def test_title_tokens_strip_keyword_and_stopwords():
    tokens = title_tokens("The Broken Wheel That Will Conquer Mars", "Mars exploration")
    assert "wheel" in tokens and "broken" in tokens
    assert "mars" not in tokens  # own keyword removed
    assert "the" not in tokens and "that" not in tokens


# --- Fix 3: run history -----------------------------------------------------

def test_list_runs_round_trip(tmp_path):
    conn = research_db.connect(str(tmp_path / "research.db"))
    try:
        research_db.ensure_profile(conn, "curious-explorer", "The Curious Explorer")
        run_id = research_db.start_run(
            conn, "curious-explorer",
            {"days": 7, "region": "United Kingdom", "language": "English"},
            804,
        )
        df = pd.DataFrame([
            {"Video ID": "v1", "Keyword": "Mars exploration", "Views": 100,
             "Subscribers": 50, "Views/day": 10.0, "Views/subscribers": 2.0,
             "Viral score": 1.0, "Viral Potential Score": 50,
             "Opportunity Score": 50, "Opportunity label": "Worth testing",
             "Topic competition": "Medium"},
            {"Video ID": "v2", "Keyword": "Mars exploration", "Views": 200,
             "Subscribers": 60, "Views/day": 20.0, "Views/subscribers": 3.0,
             "Viral score": 2.0, "Viral Potential Score": 60,
             "Opportunity Score": 60, "Opportunity label": "Worth testing",
             "Topic competition": "Medium"},
        ])
        df.attrs["video_meta"] = [
            {"video_id": "v1", "channel_id": "c1", "channel_title": "Ch",
             "title": "T1", "description_snippet": "", "published_at": "",
             "thumbnail_url": "", "duration_seconds": 60, "width": None,
             "height": None, "format_class": "unknown"},
            {"video_id": "v2", "channel_id": "c1", "channel_title": "Ch",
             "title": "T2", "description_snippet": "", "published_at": "",
             "thumbnail_url": "", "duration_seconds": 60, "width": None,
             "height": None, "format_class": "unknown"},
        ]
        research_db.save_results(conn, run_id, df)
        research_db.finish_run(conn, run_id)
        runs = research_db.list_runs(conn)
        assert len(runs) == 1
        r = runs[0]
        assert r["display_name"] == "The Curious Explorer"
        assert r["results_count"] == 2
        assert r["quota_cost"] == 804
        assert r["status"] == "complete"
    finally:
        conn.close()


# --- Wiring checks on app.py source ----------------------------------------

def test_app_stage1_wiring():
    import pathlib

    src = pathlib.Path(__file__).resolve().parent.parent.joinpath("app.py").read_text(encoding="utf-8")
    # Fix 1: profile defaults drive the widgets.
    assert "load_defaults" in src and "region_label_for" in src
    # Fix 3: post-run caption renders AFTER the quota record call.
    assert src.index("_quota_guard.record(estimated_cost)") < src.index(
        "Daily quota usage:", src.index("_quota_guard.record(estimated_cost)"))
    # Fix 3: history section exists and closes its connection.
    assert "Research history" in src and "list_runs" in src
    # Fix 2/4: topic, format and cluster columns reach the table.
    assert '"Topic"' in src and '"Story cluster"' in src and '"Cluster size"' in src
    # Scoring module untouched by clustering.
    scoring_src = pathlib.Path(__file__).resolve().parent.parent.joinpath(
        "yt_research", "scoring.py").read_text(encoding="utf-8")
    assert "cluster" not in scoring_src.lower()
