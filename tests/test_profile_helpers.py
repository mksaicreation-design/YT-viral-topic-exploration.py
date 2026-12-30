"""Phase 2.5a runtime fix — profile helper tests.

Three layers, labelled as such:
  * UNIT tests — pure helpers against synthetic profile structures
    (missing, malformed, empty inputs).
  * INTEGRATION tests — the same helpers against the REAL profiles.yaml
    shipped with the app (the structure that crashed the live app).
  * SMOKE / WIRING — the exact expressions app.py evaluates at the three
    repaired call sites, plus a guard that the defective iteration
    pattern is gone. (A full Streamlit AppTest is not possible on this
    machine — Streamlit is not installed; live mode selection is
    verified at deployment.)
"""
import yt_research.profiles as profiles_mod

EXPECTED_FB = {
    "fb-claws-and-collars": "1341329995730890",
    "fb-aaghionline": "103383494714955",
    "fb-curious-explorer": "1191497620721011",
    "fb-screen-gremlin": "1199912663214916",
    "fb-ai-foundation-hub": "1411234465399593",
}


def assert_raises(exc_type, fn):
    try:
        fn()
    except exc_type:
        return
    raise AssertionError(f"expected {exc_type.__name__} to be raised")


# ---------------- UNIT: synthetic structures ----------------

def test_unit_profile_list_injects_keys_and_skips_junk():
    data = {
        "yt-one": {"platform": "youtube", "display_name": "One"},
        "broken": "not-a-dict",
        "fb-one": {"platform": "facebook", "page_id": "111"},
    }
    result = profiles_mod.profile_list(data)
    assert [p["key"] for p in result] == ["yt-one", "fb-one"]
    assert result[0]["display_name"] == "One"


def test_unit_empty_and_invalid_collections():
    assert profiles_mod.profile_list({}) == []
    assert profiles_mod.profile_list("not-a-dict") == []
    assert profiles_mod.profile_list(42) == []
    assert profiles_mod.facebook_profiles({}) == []
    assert profiles_mod.facebook_page_names({}) == {}
    assert profiles_mod.profile_by_key("anything", {}) == {}


def test_unit_facebook_filtering():
    data = {
        "fb-a": {"platform": "facebook", "page_id": "111", "display_name": "Page A"},
        "fb-b": {"platform": "facebook"},  # no Page ID -> excluded
        "yt-a": {"platform": "youtube", "page_id": "999"},  # wrong platform
    }
    result = profiles_mod.facebook_profiles(data)
    assert [p["key"] for p in result] == ["fb-a"]
    assert profiles_mod.facebook_page_names(data) == {"111": "Page A"}


def test_unit_page_name_fallback_and_missing_profile():
    data = {"fb-a": {"platform": "facebook", "page_id": "111"}}
    assert profiles_mod.facebook_page_names(data) == {"111": "111"}  # ID as fallback
    assert profiles_mod.profile_by_key("missing", data) == {}
    assert profiles_mod.profile_by_key("fb-a", {"fb-a": "junk"}) == {}


def test_unit_profile_by_key():
    data = {"curious-explorer": {"platform": "youtube", "channel_id": "UC123"}}
    found = profiles_mod.profile_by_key("curious-explorer", data)
    assert found["channel_id"] == "UC123" and found["key"] == "curious-explorer"


# ---------------- INTEGRATION: the real profiles.yaml ----------------

def test_integration_facebook_profiles_real_yaml():
    result = profiles_mod.facebook_profiles()
    assert len(result) == 5
    by_key = {p["key"]: p for p in result}
    assert set(by_key) == set(EXPECTED_FB)
    for key, page_id in EXPECTED_FB.items():
        assert by_key[key]["page_id"] == page_id
        assert by_key[key]["platform"] == "facebook"
        assert by_key[key]["enabled"] is False  # registered disabled by default


def test_integration_page_names_real_yaml():
    names = profiles_mod.facebook_page_names()
    assert set(names) == set(EXPECTED_FB.values())
    assert names["1341329995730890"] == "Claws & Collars (Facebook Page)"
    assert names["1411234465399593"] == "AI Foundation Hub (Facebook Page)"


def test_integration_competitor_lookup_real_yaml():
    profile = profiles_mod.profile_by_key("curious-explorer")
    assert profile["channel_id"] == "UCxkv0n44HuitqTRMQeOereA"
    assert profile["platform"] == "youtube"
    assert profiles_mod.profile_by_key("no-such-profile") == {}


def test_integration_standard_selection_real_yaml():
    everyone = profiles_mod.profile_list()
    assert len(everyone) == 12  # 7 YouTube + 5 Facebook, none dropped as junk
    youtube = [p for p in everyone if p["platform"] == "youtube"]
    assert len(youtube) == 7 and all(p["channel_id"] for p in youtube)


# ---------------- SMOKE: the repaired app call sites ----------------

def test_smoke_repaired_call_sites_execute():
    # Exactly what app.py now evaluates when each mode renders:
    _fb_profiles = profiles_mod.facebook_profiles()          # Facebook sidebar
    _fb_names = profiles_mod.facebook_page_names()           # Facebook main area
    _comp_profile = profiles_mod.profile_by_key("curious-explorer")  # Competitor
    assert len(_fb_profiles) == 5 and len(_fb_names) == 5
    assert _comp_profile.get("channel_id")


def test_smoke_old_pattern_really_was_broken():
    # Regression anchor: the pre-fix iteration over the raw loader output
    # raises AttributeError on the real data — this suite would have
    # caught the deployed crash.
    assert_raises(AttributeError,
                  lambda: [p for p in profiles_mod._load_profiles()
                           if p.get("platform") == "facebook"])


def test_wiring_no_defective_pattern_remains():
    import pathlib

    app_src = pathlib.Path(__file__).resolve().parent.parent.joinpath("app.py").read_text(encoding="utf-8")
    assert "for p in _load_profiles()" not in app_src
    assert "facebook_profiles()" in app_src
    assert "facebook_page_names()" in app_src
    assert "profile_by_key(_comp_key)" in app_src
