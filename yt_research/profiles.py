"""Channel research profiles (Phase A).

The category dropdown is driven by profiles.yaml: one profile per channel
with its LOCKED niche and keyword set. If profiles.yaml is missing or
unreadable, the loader falls back to the app's original six categories
(LEGACY_CATEGORIES, preserved verbatim below) so the app behaves exactly as
it did before Phase A.

Only public channel IDs live in profiles.yaml — no keys or credentials.
"""
from pathlib import Path

import yaml

LEGACY_CATEGORIES = {
    "Space & Science": [
        "NASA latest discoveries", "Mars exploration", "James Webb Space Telescope discoveries",
        "black holes explained", "alien life scientific evidence", "space mysteries documentary",
        "new exoplanets discovered", "solar system facts", "neutron stars explained",
        "space news this week", "dark matter explained", "astronomy discoveries",
        "Mars rover discoveries", "habitable planets", "universe mysteries",
        "NASA Artemis mission", "space documentary", "scientific mysteries of the universe",
    ],
    "History & Mystery": [
        "unsolved historical mysteries", "ancient civilizations discoveries", "lost cities history",
        "archaeological discoveries", "historical mysteries documentary", "forgotten history",
        "mysterious events in history", "ancient technology explained",
    ],
    "AI & Technology": [
        "latest AI tools", "artificial intelligence news", "new technology discoveries",
        "AI explained", "future technology documentary", "robotics breakthroughs",
        "AI tools for creators", "technology trends",
    ],
    "Pets & Animals": [
        "dog facts", "cat behavior explained", "rare animal discoveries",
        "amazing wildlife documentary", "pet care tips", "animal mysteries",
        "funny pet videos", "animal intelligence",
    ],
    "YouTube Shorts Trends": [
        "viral science shorts", "space facts shorts", "amazing facts shorts",
        "history facts shorts", "animal shorts", "technology shorts",
    ],
    "Reddit Relationship Stories": [
        "Reddit relationship stories", "Reddit cheating story", "AITA relationship update",
        "surviving infidelity story", "relationship advice Reddit", "marriage story Reddit",
    ],
}


_PROFILES_PATH = Path(__file__).with_name("profiles.yaml")


def _load_profiles():
    try:
        data = yaml.safe_load(_PROFILES_PATH.read_text(encoding="utf-8"))
        profiles = data.get("profiles", {})
        if not isinstance(profiles, dict) or not profiles:
            return None
        return profiles
    except Exception:
        return None


def profile_list(profiles=None):
    """All profiles as a list of dicts, each with its registry key
    injected as "key". Takes the raw mapping from _load_profiles()
    (loaded when not given); anything that is not a dict of dicts
    yields an empty list. NOTE: _load_profiles() returns a DICT —
    iterating it directly yields string keys, which is the defect this
    helper exists to prevent at application call sites."""
    if profiles is None:
        profiles = _load_profiles()
    if not isinstance(profiles, dict):
        return []
    result = []
    for key, profile in profiles.items():
        if isinstance(profile, dict):
            result.append({"key": key, **profile})
    return result


def facebook_profiles(profiles=None):
    """Registered Facebook Page profiles: platform "facebook" with a
    Page ID, each carrying its registry key."""
    return [p for p in profile_list(profiles)
            if p.get("platform") == "facebook" and p.get("page_id")]


def facebook_page_names(profiles=None):
    """{page_id: display name} for the registered Facebook Pages."""
    return {p["page_id"]: (p.get("display_name") or p["page_id"])
            for p in facebook_profiles(profiles)}


def profile_by_key(key, profiles=None):
    """One profile by registry key, with "key" injected, or {} when the
    key is absent or the profile is malformed."""
    if profiles is None:
        profiles = _load_profiles()
    if not isinstance(profiles, dict):
        return {}
    profile = profiles.get(key)
    if not isinstance(profile, dict):
        return {}
    return {"key": key, **profile}


def _load_defaults_raw():
    try:
        data = yaml.safe_load(_PROFILES_PATH.read_text(encoding="utf-8"))
        defaults = data.get("defaults", {})
        return defaults if isinstance(defaults, dict) else {}
    except Exception:
        return {}


def load_defaults():
    """The profiles.yaml `defaults:` block (region, language, cadence...).

    Stage 1 improvement: the app previously ignored these and always
    defaulted its Region/Language widgets to Worldwide/Any, so profile
    searches ran unscoped. Returns {} when the file is missing/unreadable.
    """
    return _load_defaults_raw()


_REGION_LABELS = {
    "GB": "United Kingdom", "US": "United States", "CA": "Canada",
    "AU": "Australia", "IN": "India",
}
_LANGUAGE_LABELS = {"en": "English"}


def region_label_for(code):
    """UI label for a profiles.yaml region code ('GB' -> 'United Kingdom')."""
    if not code:
        return None
    return _REGION_LABELS.get(str(code).upper())


def language_label_for(code):
    """UI label for a profiles.yaml language code ('en' -> 'English')."""
    if not code:
        return None
    return _LANGUAGE_LABELS.get(str(code).lower())


def load_category_map():
    """Returns (names, keywords_by_name, key_by_name, default_name).

    Profiles first (enabled YouTube profiles, in file order); the legacy
    categories are the fallback when profiles.yaml cannot be loaded.
    """
    profiles = _load_profiles()
    if profiles:
        names, keywords_by_name, key_by_name = [], {}, {}
        for key, profile in profiles.items():
            if not isinstance(profile, dict):
                continue
            if profile.get("platform") != "youtube" or not profile.get("enabled"):
                continue
            keywords = profile.get("keywords") or []
            if not keywords:
                continue
            name = profile.get("display_name") or key
            names.append(name)
            keywords_by_name[name] = list(keywords)
            key_by_name[name] = key
        if names:
            default = "The Curious Explorer" if "The Curious Explorer" in names else names[0]
            return names, keywords_by_name, key_by_name, default
    names = list(LEGACY_CATEGORIES.keys())
    return names, dict(LEGACY_CATEGORIES), {n: None for n in names}, "Space & Science"
