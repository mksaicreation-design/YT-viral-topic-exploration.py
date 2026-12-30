"""News Lane — regional discovery runs (design approved 30 Dec 2026).

A News Lane cycle searches news-type keywords across selected regions
with the subscriber cap lifted for DISCOVERY, then separates results
into two tiers: big channels are story SIGNALS (what is happening);
small channels (<= 3,000 subscribers, count visible) are production
CANDIDATES (what a small channel can win with).

Approved design points (Muhammad, 30 Dec 2026):
  * Regions: GB, US and Europe, individually or combined. Europe is a
    set of individual YouTube country region codes — there is no "EU"
    region code. Europe runs in Mode B: rotating panels of 13.
  * GB is searched only once even when Europe (which contains GB) is
    also selected; group membership is derived from the country code.
  * Combined, deduplicated scoring: the merged cycle set is scored ONCE
    with the original formulas (yt_research.scoring, unchanged).
  * Complete provenance: every record keeps all countries, groups and
    keywords where the video was found. Dedupe never duplicates a video.
  * Three-way language post-filter (english / non_english / uncertain),
    applied per result independently of region. Uncertain results are
    RETAINED with their flag, never silently dropped.
  * The whole cycle's quota estimate is checked against the guard
    BEFORE the first search; actuals are recorded per country.

Region-code validation: EUROPE_SET must be validated against the API's
i18nRegions.list before live use. `validate_region_codes` is the pure
half (given the supported set, it returns valid codes and the dropped
ones BY NAME for reporting); the live fetch of the supported set happens
once, at the first authorised live cycle, and is cached — it is not part
of offline preparation.
"""
import re
import unicodedata

import pandas as pd

from .quota import estimate_run_cost
from .scoring import score_results

# --- Regions ----------------------------------------------------------------

EUROPE_COUNTRIES = {
    "Western":  ["GB", "IE", "FR", "DE", "NL", "BE", "LU", "CH", "AT"],
    "Northern": ["DK", "SE", "NO", "FI", "IS", "EE", "LV", "LT"],
    "Southern": ["ES", "PT", "IT", "GR", "MT", "CY", "HR", "SI", "BA", "RS", "ME", "MK", "AL"],
    "Central":  ["PL", "CZ", "SK", "HU"],
    "Eastern":  ["RO", "BG", "UA", "BY", "RU"],  # RU/BY: validation decides
}
EUROPE_SET = sorted({c for group in EUROPE_COUNTRIES.values() for c in group})

COUNTRY_NAMES = {
    "GB": "United Kingdom", "US": "United States", "IE": "Ireland",
    "FR": "France", "DE": "Germany", "NL": "Netherlands", "BE": "Belgium",
    "LU": "Luxembourg", "CH": "Switzerland", "AT": "Austria",
    "DK": "Denmark", "SE": "Sweden", "NO": "Norway", "FI": "Finland",
    "IS": "Iceland", "EE": "Estonia", "LV": "Latvia", "LT": "Lithuania",
    "ES": "Spain", "PT": "Portugal", "IT": "Italy", "GR": "Greece",
    "MT": "Malta", "CY": "Cyprus", "HR": "Croatia", "SI": "Slovenia",
    "BA": "Bosnia and Herzegovina", "RS": "Serbia", "ME": "Montenegro",
    "MK": "North Macedonia", "AL": "Albania", "PL": "Poland",
    "CZ": "Czechia", "SK": "Slovakia", "HU": "Hungary", "RO": "Romania",
    "BG": "Bulgaria", "UA": "Ukraine", "BY": "Belarus", "RU": "Russia",
}

# Mode B: three rotating panels of 13 covering all 39 European codes.
EUROPE_PANELS = {
    1: ["GB", "IE", "FR", "DE", "NL", "BE", "LU", "CH", "AT", "DK", "SE", "NO", "FI"],
    2: ["IS", "EE", "LV", "LT", "ES", "PT", "IT", "GR", "MT", "CY", "HR", "SI", "BA"],
    3: ["RS", "ME", "MK", "AL", "PL", "CZ", "SK", "HU", "RO", "BG", "UA", "BY", "RU"],
}


def panel_for_date(day_of_year):
    """Deterministic rotation: panels cycle 1 -> 2 -> 3 by day of year."""
    return (int(day_of_year) - 1) % 3 + 1


def expand_selection(selection, europe_panel=None):
    """User options -> the exact country codes to search (union, sorted).

    selection: any subset of {"GB", "US", "EUROPE"}. With EUROPE, the
    panel's codes are used (Mode B); europe_panel=None means all 39
    (explicit full sweep). GB appears at most once.
    """
    countries = set()
    if "GB" in selection:
        countries.add("GB")
    if "US" in selection:
        countries.add("US")
    if "EUROPE" in selection:
        if europe_panel is None:
            countries.update(EUROPE_SET)
        else:
            countries.update(EUROPE_PANELS[int(europe_panel)])
    return sorted(countries)


def groups_for_country(code):
    groups = []
    if code == "GB":
        groups.append("GB")
    if code == "US":
        groups.append("US")
    if code in EUROPE_SET:
        groups.append("EUROPE")
    return groups


def validate_region_codes(codes, supported_codes):
    """Split `codes` into (valid, dropped) against the supported set.

    `dropped` carries country NAMES for reporting, per the approved
    requirement that unsupported countries are reported by name.
    """
    supported = {str(c).upper() for c in supported_codes}
    valid, dropped = [], []
    for code in codes:
        if str(code).upper() in supported:
            valid.append(code)
        else:
            dropped.append(COUNTRY_NAMES.get(code, code))
    return valid, dropped


def estimate_cycle_cost(num_keywords, max_per_keyword, countries):
    """Whole-cycle worst-case units (the existing estimator, per pass)."""
    return sum(
        estimate_run_cost(num_keywords, max_per_keyword) for _ in countries
    )


# --- Language post-filter (independent of region) ---------------------------

_TOKEN_RE = re.compile(r"[a-z0-9]+")

_EN_FUNCTION = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with",
    "is", "are", "was", "were", "has", "have", "had", "this", "that",
    "what", "when", "how", "why", "new", "found", "just", "will", "can",
    "could", "not", "no", "yes", "it", "its", "from", "into", "about",
    "every", "another", "one", "two", "first", "top", "biggest",
}
_NON_EN_FUNCTION = {
    "der", "die", "das", "und", "ist", "ein", "eine", "diese", "dieser",
    "mit", "von", "zu", "im", "am", "sich", "nicht", "auch", "werden",
    "le", "la", "les", "des", "une", "est", "dans", "pour", "qui", "sur",
    "plus", "aux", "ces", "son", "sa", "ses", "etre",
    "el", "los", "las", "una", "del", "por", "con", "para", "il", "lo",
    "gli", "della", "che", "non", "per", "come",
    "het", "een", "van", "och", "det", "att", "med", "af",
    "ye", "hai", "ka", "ki", "ke", "mein", "raha", "rahi", "tod",
    "chhota", "sa", "bhi", "aur", "nahi",
}


def _strip_accents(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text)
                   if not unicodedata.combining(c))


def classify_title_language(title):
    """'english' | 'non_english' | 'uncertain' from title evidence only."""
    raw = str(title)
    letters = [c for c in raw if c.isalpha()]
    if letters:
        latin = sum(1 for c in letters if "LATIN" in unicodedata.name(c, ""))
        if latin / len(letters) < 0.8:
            return "non_english"
    tokens = _TOKEN_RE.findall(_strip_accents(raw.lower().replace("'", " ")))
    en_hits = sum(1 for t in tokens if t in _EN_FUNCTION)
    non_hits = sum(1 for t in tokens if t in _NON_EN_FUNCTION)
    if non_hits > en_hits and non_hits >= 1:
        return "non_english"
    # English titles almost never carry accented Latin letters; with
    # diacritics present, one ambiguous function word is not enough.
    has_diacritics = any(ord(c) > 127 and c.isalpha() for c in raw)
    if en_hits >= (2 if has_diacritics else 1):
        return "english"
    return "uncertain"


# --- Tiers -------------------------------------------------------------------

SMALL_CHANNEL_MAX_SUBSCRIBERS = 3000


def tier_for_subscribers(subscribers):
    """'candidate' only when the count is visible AND <= 3,000."""
    if subscribers is not None and pd.notna(subscribers) \
            and int(subscribers) <= SMALL_CHANNEL_MAX_SUBSCRIBERS:
        return "candidate"
    return "signal"


# --- Cycle merge --------------------------------------------------------------

def merge_cycle_frames(frames_by_country):
    """Merge per-country RAW (unscored) result frames into one deduped set.

    frames_by_country: {country_code: DataFrame from fetch_research with
    apply_scoring=False}. Returns (merged_df, video_meta) where merged_df
    carries Regions / Region groups / Keywords found / Language / Tier
    columns and is scored ONCE with the original formulas. Individual
    records are never duplicated; provenance is complete.
    """
    sightings = {}   # video_id -> {countries, groups, keywords}
    first_rows = {}  # video_id -> row dict (first sighting wins)
    meta_by_id = {}

    for country, frame in frames_by_country.items():
        if frame is None or frame.empty:
            continue
        for meta in getattr(frame, "attrs", {}).get("video_meta", []):
            meta_by_id.setdefault(meta["video_id"], meta)
        for _, row in frame.iterrows():
            vid = row["Video ID"]
            entry = sightings.setdefault(
                vid, {"countries": set(), "groups": set(), "keywords": set()})
            entry["countries"].add(country)
            entry["groups"].update(groups_for_country(country))
            if row.get("Keyword"):
                entry["keywords"].add(row["Keyword"])
            if vid not in first_rows:
                first_rows[vid] = row.to_dict()

    if not first_rows:
        return pd.DataFrame(), []

    rows = []
    for vid, row in first_rows.items():
        entry = sightings[vid]
        row["Regions"] = ", ".join(sorted(entry["countries"]))
        row["Region groups"] = ", ".join(sorted(entry["groups"]))
        row["Keywords found"] = ", ".join(sorted(entry["keywords"]))
        row["Language"] = classify_title_language(row.get("Title", ""))
        row["Tier"] = tier_for_subscribers(row.get("Subscribers"))
        rows.append(row)

    merged = pd.DataFrame(rows)
    merged = score_results(merged)  # original formulas, once, combined set
    merged.attrs["video_meta"] = [meta_by_id[v] for v in first_rows if v in meta_by_id]
    return merged, merged.attrs["video_meta"]
