"""Phase A — implemented 29 Dec 2026 on branch work/phase-a.

Scoring, extracted VERBATIM from the current app.py (lines 418-506) so the
modular version produces identical numbers. Phase A changes NO formula,
weight or threshold. The parity regression test
(tests/test_scoring_parity.py) pins these outputs against a fixture whose
expected values were computed by running the original app's own math.

Formulas, for the record:
  views_per_day   = views / max(age_days, 1/24)
  ratio           = views / subscribers            (None if subs hidden/0)
  viral_score     = round(views_per_day**0.55 * (max(ratio or 0,0)+1)**0.35, 2)
  viral_potential = 100 * (0.50*views/day percentile + 0.35*ratio percentile
                           + 0.15*freshness percentile)      [within result set]
  opportunity     = 100 * (0.65*viral_potential/100
                           + 0.35*(1 - keyword-count percentile))
  labels          = >=70 Strong opportunity; >=45 Worth testing; else
                    "Lower signal / review carefully"
Scores are relative to the returned result set only — the app already says
this in its captions, and the modular version keeps that wording.
"""
import pandas as pd


def score_results(df: pd.DataFrame) -> pd.DataFrame:
    """Adds Viral Potential / Opportunity columns exactly as app.py does.
    Input df must already carry: Views, Views/day, Subscribers,
    Views/subscribers, Viral score, Age (days), Keyword, Video ID."""
    if df.empty:
        return df
    df = df.copy()
    views_day_pct = df["Views/day"].rank(pct=True).fillna(0)
    ratio_pct = df["Views/subscribers"].rank(pct=True).fillna(0.5)
    freshness_pct = (1 - df["Age (days)"].rank(pct=True)).fillna(0)
    df["Viral Potential Score"] = (
        100 * (0.50 * views_day_pct + 0.35 * ratio_pct + 0.15 * freshness_pct)
    ).round().astype(int)

    keyword_counts = df.groupby("Keyword")["Video ID"].transform("count")
    df["Observed topic results"] = keyword_counts.astype(int)
    count_rank = keyword_counts.rank(pct=True)
    df["Topic competition"] = count_rank.map(
        lambda p: "Low" if p <= 1 / 3 else ("Medium" if p <= 2 / 3 else "High")
    )
    df["Opportunity Score"] = (
        100 * (0.65 * (df["Viral Potential Score"] / 100) + 0.35 * (1 - count_rank))
    ).round().astype(int)
    df["Opportunity label"] = df["Opportunity Score"].map(
        lambda score: "Strong opportunity" if score >= 70
        else ("Worth testing" if score >= 45 else "Lower signal / review carefully")
    )
    return df


def viral_score(views_per_day: float, ratio) -> float:
    """The per-video heuristic, identical to app.py line 422."""
    return round((views_per_day ** 0.55) * (max(ratio or 0, 0) + 1) ** 0.35, 2)
