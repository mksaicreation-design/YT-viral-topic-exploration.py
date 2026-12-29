"""Phase A — implemented 29 Dec 2026 on branch work/phase-a.

PARITY REGRESSION TEST — the heart of the Phase A safety case.
Expected values below were computed on 28 Dec 2026 by running the ORIGINAL
app.py formulas (lines 418-506) over this exact fixture. If the modular
scoring.py ever produces different numbers for this fixture, the refactor
has changed behaviour and the test fails — which is the point.

Fixture rows: (title, views, age_days, subscribers, keyword)
  V1  50,000 views, 2.0d, 2,000 subs,  "space news this week"
  V2   8,000 views, 5.0d,   900 subs,  "space news this week"
  V3 120,000 views, 10.0d, 250,000 subs, "black holes explained"
  V4   3,000 views, 1.0d,   450 subs,  "black holes explained"
  V5     950 views, 3.0d,   hidden subs, "space news this week"
"""
import pandas as pd

from yt_research.scoring import score_results, viral_score

EXPECTED = {
    # title: (viral_score, viral_potential, opportunity, label, competition)
    "V1": (820.55, 94, 68, "Worth testing", "High"),
    "V2": (128.99, 49, 39, "Lower signal / review carefully", "High"),
    "V3": (200.97, 49, 56, "Worth testing", "Low"),
    "V4": (166.74, 60, 64, "Worth testing", "Low"),
    "V5": (23.73, 34, 29, "Lower signal / review carefully", "High"),
}


def _fixture_df() -> pd.DataFrame:
    rows = []
    for title, views, age, subs, kw in [
        ("V1", 50000, 2.0, 2000, "space news this week"),
        ("V2", 8000, 5.0, 900, "space news this week"),
        ("V3", 120000, 10.0, 250000, "black holes explained"),
        ("V4", 3000, 1.0, 450, "black holes explained"),
        ("V5", 950, 3.0, None, "space news this week"),
    ]:
        vpd = views / age
        ratio = (views / subs) if subs else None
        rows.append({
            "Title": title, "Views": views, "Age (days)": age,
            "Views/day": round(vpd, 1), "Subscribers": subs,
            "Views/subscribers": round(ratio, 2) if ratio is not None else None,
            "Viral score": viral_score(vpd, ratio),
            "Keyword": kw, "Video ID": title,
        })
    return pd.DataFrame(rows)


def test_scoring_parity_with_original_app():
    df = score_results(_fixture_df())
    for _, row in df.iterrows():
        viral, vp, opp, label, comp = EXPECTED[row["Title"]]
        assert row["Viral score"] == viral
        assert row["Viral Potential Score"] == vp
        assert row["Opportunity Score"] == opp
        assert row["Opportunity label"] == label
        assert row["Topic competition"] == comp


def test_empty_frame_passes_through():
    assert score_results(pd.DataFrame()).empty
