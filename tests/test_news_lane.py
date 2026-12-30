"""News Lane — offline tests (no network, no Streamlit execution).

Covers the approved design (30 Dec 2026): regional expansion with Mode B
panels, GB-once, provenance-preserving dedupe, combined scoring applied
once, two tiers, three-way language filter (fixtures: the real titles
from the 30 Dec 2026 live test), region-code validation reporting, and
whole-cycle quota estimation. Plus source-wiring checks on app.py.
"""
import pandas as pd

from yt_research.news_lane import (
    EUROPE_PANELS,
    EUROPE_SET,
    classify_title_language,
    estimate_cycle_cost,
    expand_selection,
    groups_for_country,
    merge_cycle_frames,
    panel_for_date,
    tier_for_subscribers,
    validate_region_codes,
)
from yt_research.scoring import score_results


# --- Regions -----------------------------------------------------------------

def test_expand_individual_and_combined():
    assert expand_selection({"GB"}) == ["GB"]
    assert expand_selection({"US"}) == ["US"]
    both = expand_selection({"GB", "US"}, None)
    assert both == ["GB", "US"]


def test_gb_searched_once_when_europe_selected():
    countries = expand_selection({"GB", "EUROPE"}, europe_panel=1)
    assert countries.count("GB") == 1
    assert set(countries) == set(EUROPE_PANELS[1]) | {"GB"}


def test_panels_partition_europe_13_each():
    panels = list(EUROPE_PANELS.values())
    assert all(len(p) == 13 for p in panels)
    flat = [c for p in panels for c in p]
    assert len(flat) == len(set(flat)) == 39
    assert set(flat) == set(EUROPE_SET)


def test_panel_rotation():
    assert panel_for_date(1) == 1
    assert panel_for_date(2) == 2
    assert panel_for_date(3) == 3
    assert panel_for_date(4) == 1


def test_groups_for_country():
    assert groups_for_country("GB") == ["GB", "EUROPE"]
    assert groups_for_country("US") == ["US"]
    assert groups_for_country("DE") == ["EUROPE"]
    assert groups_for_country("JP") == []


def test_validate_region_codes_reports_dropped_by_name():
    valid, dropped = validate_region_codes(["GB", "DE", "RU", "XX"], ["GB", "DE"])
    assert valid == ["GB", "DE"]
    assert dropped == ["Russia", "XX"]  # names where known, code otherwise


# --- Quota ---------------------------------------------------------------------

def test_estimate_cycle_cost():
    assert estimate_cycle_cost(2, 10, ["GB"]) == 202
    assert estimate_cycle_cost(2, 10, ["GB", "US"]) == 404
    full = estimate_cycle_cost(2, 10, expand_selection({"GB", "US", "EUROPE"}, None))
    assert full == 40 * 202 == 8080
    panel = estimate_cycle_cost(2, 10, expand_selection({"GB", "US", "EUROPE"}, 1))
    assert panel == 14 * 202 == 2828  # panel of 13 (incl. GB, counted once) + US


# --- Tiers -----------------------------------------------------------------------

def test_tier_assignment():
    assert tier_for_subscribers(3000) == "candidate"
    assert tier_for_subscribers(174) == "candidate"
    assert tier_for_subscribers(3001) == "signal"
    assert tier_for_subscribers(901000) == "signal"
    assert tier_for_subscribers(None) == "signal"  # hidden count: unverifiable


# --- Language filter (real titles, 30 Dec 2026 live test) -------------------------

ENGLISH_TITLES = [
    "Moon, Jupiter & Mars Together Tonight! Rare Celestial Gathering | December 29–30, 2025",
    "The Switch to Leave the Moon Broke",
    "NASA Is Paying $843M to Destroy the ISS",
    "New Earth In Space | NASA Finds a Habitable Planet",
    "James Webb Telescope Just Shattered Another Record",
    "NASA's New Telescope Saw Something Strange in the Dark",
    "'HUGE ACCOMPLISHMENT': NASA spacecraft completes closest ever approach to the Sun",
    "Nobel Winner's Serious Claim About the Shape of the Universe",
    "An astrophysicist's TOP 5 space news stories of 2026",
    "Jaw Dropping First Images From NASA's Roman Space Telescope",
    "The James Webb Telescope Found Galaxies That Shouldn't Exist",
    "Scientists Found a PLANET Shaped Like a LEMON!",
    "Webb Found an Early Galaxy With 10 Times Too Much Oxygen",
    "JUST NOW: JWST Revisited the EXTREME Deep Field — The Result Is Not What We Expected",
]
NON_ENGLISH_TITLES = [
    "NASA TÁJÉKOZTATÓ: a 2025-ös év LEGNAGYOBB űr-eseményei",
    "Diese Weltraum-Missionen starten 2026",
    "Ye Chhota Sa Red Dot Physics Tod Raha Hai! 😳 JWST Discovery",
    "«Джеймс Уэбб» нашёл невозможные звёзды",
    "James Webb Confirme l'Existence d'une Planète Océanique",
]


def test_language_filter_no_false_drops():
    for t in ENGLISH_TITLES:
        assert classify_title_language(t) != "non_english", t


def test_language_filter_catches_clear_non_english():
    verdicts = {t: classify_title_language(t) for t in NON_ENGLISH_TITLES}
    assert all(v != "english" for v in verdicts.values()), verdicts
    assert sum(1 for v in verdicts.values() if v == "non_english") >= 4, verdicts


# --- Merge: dedupe, provenance, combined scoring ----------------------------------

def _raw_frame(rows, meta_ids):
    df = pd.DataFrame(rows)
    df.attrs["video_meta"] = [
        {"video_id": v, "channel_id": "c", "channel_title": "Ch",
         "title": "T", "description_snippet": "", "published_at": "",
         "thumbnail_url": "", "duration_seconds": 60, "width": None,
         "height": None, "format_class": "unknown"} for v in meta_ids
    ]
    return df


def _row(vid, title, keyword, views, subs, vpd, ratio, age=1.0):
    return {"Title": title, "Channel": "Ch", "Published": "2026-12-30 00:00 UTC",
            "Age (days)": age, "Views": views, "Views/day": vpd,
            "Subscribers": subs, "Views/subscribers": ratio,
            "Viral score": 10.0, "Category": "The Curious Explorer",
            "Keyword": keyword, "URL": f"https://www.youtube.com/watch?v={vid}",
            "Description": "", "Thumbnail": "", "Video ID": vid,
            "Duration (seconds)": 300, "Format": "long"}


def test_merge_dedupes_and_preserves_provenance():
    gb = _raw_frame([_row("v1", "NASA Is Paying $843M to Destroy the ISS", "Space news", 1684, 19, 800.0, 88.6)], ["v1"])
    de = _raw_frame([_row("v1", "NASA Is Paying $843M to Destroy the ISS", "James Webb Space Telescope discoveries", 1684, 19, 800.0, 88.6),
                     _row("v2", "Diese Weltraum-Missionen starten 2026", "Space news", 1896, 200, 900.0, 9.5)], ["v1", "v2"])
    merged, meta = merge_cycle_frames({"GB": gb, "DE": de})
    assert len(merged) == 2  # v1 appears once despite two sightings
    v1 = merged[merged["Video ID"] == "v1"].iloc[0]
    assert v1["Regions"] == "DE, GB"
    assert v1["Region groups"] == "EUROPE, GB"
    assert set(v1["Keywords found"].split(", ")) == {"Space news", "James Webb Space Telescope discoveries"}
    assert v1["Tier"] == "candidate" and v1["Language"] == "english"
    v2 = merged[merged["Video ID"] == "v2"].iloc[0]
    assert v2["Language"] == "non_english" and v2["Tier"] == "candidate"
    assert {m["video_id"] for m in meta} == {"v1", "v2"}


def test_merge_scores_combined_set_once():
    gb = _raw_frame([_row("v1", "Alpha story one", "Space news", 1000, 100, 500.0, 10.0)], ["v1"])
    us = _raw_frame([_row("v2", "Beta story two", "Space news", 3000, 100, 1500.0, 30.0)], ["v2"])
    merged, _ = merge_cycle_frames({"GB": gb, "US": us})
    raw = pd.DataFrame([_row("v1", "Alpha story one", "Space news", 1000, 100, 500.0, 10.0),
                        _row("v2", "Beta story two", "Space news", 3000, 100, 1500.0, 30.0)])
    expected = score_results(raw).set_index("Video ID")["Viral Potential Score"]
    got = merged.set_index("Video ID")["Viral Potential Score"]
    assert got.to_dict() == expected.to_dict()


def test_merge_empty_frames():
    merged, meta = merge_cycle_frames({"GB": pd.DataFrame(), "US": pd.DataFrame()})
    assert merged.empty and meta == []


# --- Wiring ------------------------------------------------------------------------

def test_news_lane_wiring():
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    app_src = root.joinpath("app.py").read_text(encoding="utf-8")
    assert "News lane" in app_src
    assert "estimate_cycle_cost" in app_src  # whole-cycle estimate before the guard
    assert app_src.index("estimate_cycle_cost") < app_src.index("check_run_allowed(_quota_conn, estimated_cost)")
    assert "merge_cycle_frames" in app_src
    assert "apply_scoring=False" in app_src
    research_src = root.joinpath("yt_research", "research.py").read_text(encoding="utf-8")
    assert "apply_scoring=True" in research_src  # default preserves Standard behaviour
    scoring_src = root.joinpath("yt_research", "scoring.py").read_text(encoding="utf-8")
    assert "news_lane" not in scoring_src  # formulas untouched by the lane
