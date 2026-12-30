import hashlib
import os
from datetime import datetime

import pandas as pd
import streamlit as st

from yt_research import db as research_db
from yt_research.profiles import (
    _load_profiles,
    language_label_for,
    load_category_map,
    load_defaults,
    region_label_for,
)
from yt_research.quota import QuotaGuard, check_run_allowed, estimate_run_cost
from yt_research.diagnostic import check_api_connection
from yt_research.research import fetch_research
from yt_research.clustering import add_cluster_columns
from yt_research.news_lane import (
    estimate_cycle_cost,
    expand_selection,
    merge_cycle_frames,
    panel_for_date,
)
from yt_research.competitors import (
    channel_summary,
    compare_snapshots,
    estimate_competitor_cost,
    gap_topics,
    resolve_handle,
    run_competitor_cycle,
    to_csv_text,
)

# Phase A (29 Dec 2026): the research logic lives in the yt_research package
# (api / scoring / research / duration / profiles / db / quota). Scoring
# formulas are unchanged — see yt_research/scoring.py and
# tests/test_scoring_parity.py. The original single-file app is preserved
# unchanged as app_legacy.py. Categories are driven by profiles.yaml, with
# the original six categories as fallback (yt_research/profiles.py).
_CATEGORY_NAMES, CATEGORY_KEYWORDS, _PROFILE_KEYS, _DEFAULT_CATEGORY = load_category_map()

st.set_page_config(page_title="YouTube Viral Topics Tool", page_icon="📈", layout="wide")
st.title("📈 YouTube Viral Topics Research Tool")
st.caption("Discover recent YouTube videos, rank topic opportunities, create original-script prompts, and export research results.")

with st.sidebar:
    st.header("Search settings")
    # News Lane (design approved 30 Dec 2026): a separate discovery mode
    # with regional passes, two-tier output and its own controls below.
    research_mode = st.radio(
        "Research mode", ["Standard", "News lane", "Competitor"], horizontal=True,
        help="Standard: one scoped search with the subscriber limit. "
             "News lane: regional discovery passes (GB / US / Europe panels), "
             "no subscriber cap, results separated into story signals and "
             "production candidates. "
             "Competitor: watchlist channel analysis via uploads playlists "
             "(no search calls), benchmarked against your own channel.",
    )
    api_key = st.text_input(
        "YouTube Data API v3 key",
        value=st.secrets.get("YOUTUBE_API_KEY", os.getenv("YOUTUBE_API_KEY", "")),
        type="password",
        help="Your key is used for API requests. Do not publish it in your repository.",
    )
    # Phase 2.3 (P4): one-unit connectivity diagnostic. Uses the key from
    # the existing Secrets-driven field above; the request goes through
    # the fail-closed quota gate and is recorded in the quota ledger.
    if st.button("🔌 Test API connection (1 unit)"):
        if not api_key.strip():
            st.error("Enter a YouTube Data API v3 key in the sidebar first.")
        else:
            _diag_conn = None
            _diag_ok, _diag_msg, _diag_channel = False, "", None
            try:
                try:
                    _diag_conn = research_db.connect()
                except Exception:
                    _diag_conn = None
                _diag_ok, _diag_msg, _diag_channel = check_api_connection(api_key.strip(), _diag_conn)
            finally:
                # The diagnostic's SQLite connection is always closed,
                # whether the diagnostic succeeds, fails or is blocked.
                if _diag_conn is not None:
                    _diag_conn.close()
            if _diag_ok:
                st.success(f"API connection OK — YouTube returned channel ID {_diag_channel}. The diagnostic cost 1 quota unit.")
            else:
                st.error(_diag_msg)
    days = st.slider("Published within the last (days)", 1, 30, 7)
    max_per_keyword = st.slider("Results per keyword", 5, 50, 10, step=5)
    if research_mode == "Standard":
        subscriber_limit_mode = st.radio(
            "Subscriber limit mode",
            ["Use a limit", "No limit"],
            horizontal=True,
            index=0,
            help="Choose a maximum subscriber count, or remove the subscriber limit entirely.",
        )
        if subscriber_limit_mode == "No limit":
            max_subscribers = 0
        else:
            subscriber_limit_choice = st.selectbox(
                "Maximum channel subscribers",
                ["3,000 (recommended)", "1,000", "5,000", "10,000", "Custom (enter below)"],
                index=0,
                help="Choose a preset limit or enter your own number below.",
            )
            custom_subscriber_limit = st.number_input(
                "Custom maximum subscribers",
                min_value=1,
                max_value=1000000000,
                value=3000,
                step=500,
                help="This field is always available when 'Use a limit' is selected. It is used only when 'Custom (enter below)' is selected.",
            )
            if subscriber_limit_choice == "Custom (enter below)":
                max_subscribers = int(custom_subscriber_limit)
            else:
                max_subscribers = int(subscriber_limit_choice.split()[0].replace(",", ""))

        hidden_subscriber_option = st.selectbox(
            "Channels with hidden subscriber counts",
            [
                "Exclude hidden subscriber channels (recommended)",
                "Include hidden subscriber channels",
            ],
            index=0,
            help="Hidden subscriber counts cannot be compared with a numeric limit. To include these channels, select No limit and then choose Include hidden subscriber channels.",
        )
        include_hidden_subscribers = hidden_subscriber_option.startswith("Include")
        if include_hidden_subscribers and max_subscribers > 0:
            st.info("Hidden-subscriber channels will be excluded while a numeric subscriber limit is active. Select No limit to include them.")

        min_views = st.number_input("Minimum views", min_value=0, value=1000, step=500)
        # Stage 1 improvement: default Region/Language from the channel
        # profiles (profiles.yaml defaults: GB / English) instead of always
        # starting at Worldwide/Any. The user can still change both freely.
        _profile_defaults = load_defaults()
        _region_options = ["Worldwide", "United Kingdom", "United States", "Canada", "Australia", "India"]
        _region_default = region_label_for(_profile_defaults.get("region"))
        region = st.selectbox(
            "Region", _region_options,
            index=_region_options.index(_region_default) if _region_default in _region_options else 0,
        )
        region_codes = {"Worldwide": None, "United Kingdom": "GB", "United States": "US", "Canada": "CA", "Australia": "AU", "India": "IN"}
        _language_options = ["Any", "English"]
        _language_default = language_label_for(_profile_defaults.get("language"))
        language = st.selectbox(
            "Search language", _language_options,
            index=_language_options.index(_language_default) if _language_default in _language_options else 0,
        )

    elif research_mode == "News lane":
        st.markdown("**News lane regions**")
        _nl_gb = st.checkbox("United Kingdom (GB)", value=True)
        _nl_us = st.checkbox("United States (US)", value=False)
        _nl_eu = st.checkbox("Europe (rotating panel)", value=False)
        _nl_panel = panel_for_date(datetime.now().timetuple().tm_yday)
        if _nl_eu:
            _panel_choice = st.selectbox(
                "Europe panel",
                ["Panel 1", "Panel 2", "Panel 3", "All panels (full sweep)"],
                index=_nl_panel - 1,
                help="Mode B rotates 13 countries per panel, covering Europe every 3 cycles. "
                     "The full sweep costs about 7,878 units for two keywords at 10 results each.",
            )
            _nl_panel = None if _panel_choice.startswith("All") else int(_panel_choice.split()[1])
        _nl_selection = ({"GB"} if _nl_gb else set()) | ({"US"} if _nl_us else set()) | ({"EUROPE"} if _nl_eu else set())
        _nl_countries = expand_selection(_nl_selection, _nl_panel)
        max_subscribers = 0
        include_hidden_subscribers = True
        region = "News lane"
        language = "English"
        min_views = st.number_input("Minimum views", min_value=0, value=100, step=50)
        st.caption(
            "News lane discovery: no subscriber cap, hidden counts included, English relevance. "
            f"Countries this cycle: {', '.join(_nl_countries) if _nl_countries else 'none selected'}. "
            "Standard news configuration: 3 days, minimum views 100."
        )
    else:
        # Phase 2.4 — Competitor mode: watchlist management for the
        # profile chosen in step 1 (its key comes from the category map).
        _comp_category = st.session_state.get("category_select", _DEFAULT_CATEGORY)
        _comp_key = _PROFILE_KEYS.get(_comp_category) or (
            "legacy-" + _comp_category.lower().replace(" ", "-").replace("&", "and"))
        _comp_profile = next((p for p in _load_profiles() if p.get("key") == _comp_key), {})
        _comp_target_id = _comp_profile.get("channel_id")
        max_subscribers = 0
        include_hidden_subscribers = True
        region = "Competitor"
        language = "English"
        min_views = 0
        _comp_watchlist = []
        _comp_conn = None
        try:
            _comp_conn = research_db.connect()
            research_db.ensure_profile(_comp_conn, _comp_key, _comp_category)
            _comp_watchlist = research_db.list_competitors(_comp_conn, _comp_key)
        except Exception:
            _comp_conn = None
        st.markdown(f"**Competitor watchlist — {_comp_category}**")
        if _comp_conn is None:
            st.caption("Watchlist storage is unavailable right now; competitor cycles are disabled.")
        else:
            if not _comp_watchlist:
                st.caption("No competitors tracked yet. Add channels below.")
            for _entry in _comp_watchlist:
                _cols = st.columns([4, 1])
                _cols[0].caption(f"{_entry.get('name') or _entry['channel_id']} · via {_entry.get('source') or 'manual'}")
                if _cols[1].button("Remove", key=f"rm_{_entry['channel_id']}"):
                    research_db.remove_competitor(_comp_conn, _comp_key, _entry["channel_id"])
                    st.rerun()
            _new_comp = st.text_input("Add competitor (channel ID or @handle)", key="comp_add_input")
            if st.button("Add competitor") and _new_comp.strip():
                _value = _new_comp.strip()
                try:
                    if _value.startswith("@"):
                        _allowed_add, _add_msg = check_run_allowed(_comp_conn, 1)
                        if not _allowed_add:
                            st.error(_add_msg)
                        else:
                            _cid, _cname = resolve_handle(api_key.strip(), _value)
                            QuotaGuard(_comp_conn).record(1)
                            research_db.add_competitor(_comp_conn, _comp_key, _cid, _cname, source="manual-handle")
                            st.rerun()
                    else:
                        research_db.add_competitor(_comp_conn, _comp_key, _value, None, source="manual-id")
                        st.rerun()
                except RuntimeError as exc:
                    st.error(f"YouTube API error: {exc}")
                except Exception:
                    st.error("Could not add that competitor. Check the ID or handle and try again.")
            _res = st.session_state.get("viral_results")
            _meta = getattr(_res, "attrs", {}).get("video_meta", []) if _res is not None else []
            _found = {}
            for _m in _meta:
                if _m.get("channel_id"):
                    _found[_m["channel_id"]] = _m.get("channel_title", _m["channel_id"])
            _found = {cid: nm for cid, nm in _found.items()
                      if cid != _comp_target_id and cid not in {e["channel_id"] for e in _comp_watchlist}}
            if _found:
                _picked = st.multiselect(
                    "Add channels discovered in your latest research results",
                    options=list(_found.keys()), format_func=lambda cid: _found[cid])
                if _picked and st.button("Add selected from results"):
                    for _cid in _picked:
                        research_db.add_competitor(_comp_conn, _comp_key, _cid, _found[_cid], source="research-results")
                    st.rerun()
            try:
                _comp_conn.close()
            except Exception:
                pass
        _comp_videos_per = st.number_input("Recent videos per channel", min_value=5, max_value=200, value=50, step=5)
        _comp_include_target = st.checkbox("Benchmark against my channel", value=True,
                                           help="Runs the identical flow on your own channel and compares. Needs the profile's channel ID in profiles.yaml.")
        if _comp_include_target and not _comp_target_id:
            st.caption("This profile has no channel ID in profiles.yaml, so benchmarking is unavailable; the cycle will cover competitors only.")
            _comp_include_target = False
        st.caption("Competitor cycles use uploads playlists and batched statistics — no search calls. Cost is a few units per channel.")

st.subheader("1. Choose a topic category")
categories = _CATEGORY_NAMES
selected_category = st.selectbox("Topic Category", categories, index=categories.index(_DEFAULT_CATEGORY), key="category_select")

# When category changes, refresh the editable keyword text area with that category's defaults.
if "keyword_category" not in st.session_state:
    st.session_state.keyword_category = selected_category
if "keyword_text" not in st.session_state:
    st.session_state.keyword_text = "\n".join(CATEGORY_KEYWORDS[selected_category])
if selected_category != st.session_state.keyword_category:
    st.session_state.keyword_category = selected_category
    st.session_state.keyword_text = "\n".join(CATEGORY_KEYWORDS[selected_category])

st.caption("Selecting a category fills in suggested keywords automatically. You can edit, add, or delete any line before searching.")
st.text_area(
    "Search keywords (one phrase per line)",
    key="keyword_text",
    height=230,
    help="These are editable suggestions for your chosen category.",
)
keywords = list(dict.fromkeys([x.strip() for x in st.session_state.keyword_text.splitlines() if x.strip()]))

st.subheader("2. Search and analyse")
st.write(f"Selected category: **{selected_category}** · Keywords: **{len(keywords)}**")

if st.button("🔎 Fetch viral topic candidates", type="primary", use_container_width=True):
    if not api_key.strip():
        st.error("Enter a YouTube Data API v3 key in the sidebar first.")
    elif not keywords:
        st.error("Add at least one keyword.")
    else:
        # Phase A: quota estimate + guard run BEFORE any API call is made.
        # News Lane: the guard clears the WHOLE cycle's combined estimate
        # (all regional passes) before the first search runs.
        if research_mode == "News lane":
            estimated_cost = estimate_cycle_cost(len(keywords), max_per_keyword, _nl_countries)
        elif research_mode == "Competitor":
            estimated_cost = estimate_competitor_cost(len(_comp_watchlist), int(_comp_videos_per), _comp_include_target)
        else:
            estimated_cost = estimate_run_cost(len(keywords), max_per_keyword)
        st.caption(f"Estimated YouTube API cost for this run: ~{estimated_cost} units (free daily quota: 10,000; guard cap: 9,000).")
        _quota_conn = None
        _quota_guard = None
        try:
            _quota_conn = research_db.connect()
            _quota_guard = QuotaGuard(_quota_conn)
        except Exception:
            _quota_conn, _quota_guard = None, None
        # Phase 2.2 (P6): read-only daily quota usage display.
        if _quota_guard is not None:
            try:
                st.caption(f"Daily quota usage: {_quota_guard.used_today()} of {_quota_guard.cap} units used today (Pacific day).")
            except Exception:
                st.caption("Daily quota usage: unavailable.")
        # Phase 2.2 (P2): fail-closed gate — if quota cannot be verified,
        # the run is blocked. The guard must never silently disable itself.
        _allowed, _quota_msg = check_run_allowed(_quota_conn, estimated_cost)
        if not _allowed:
            st.error(_quota_msg)
        elif research_mode == "News lane":
            try:
                _frames = {}
                _per_country_cost = estimate_run_cost(len(keywords), max_per_keyword)
                for _country in _nl_countries:
                    with st.spinner(f"Searching {_country}…"):
                        _frames[_country] = fetch_research(
                            api_key.strip(), keywords, days, max_per_keyword, 0,
                            int(min_views), _country, "English", True,
                            category=selected_category, apply_scoring=False)
                    # Actual consumption is recorded per country, as each
                    # pass completes (same per-run accounting as Standard).
                    if _quota_guard is not None:
                        _quota_guard.record(_per_country_cost)
                result_df, _nl_meta = merge_cycle_frames(_frames)
                st.session_state["viral_results"] = result_df
                st.session_state["viral_category"] = selected_category
                if result_df.empty:
                    st.warning("No videos matched these filters. Try a longer date range, lower minimum views, or broader keywords.")
                else:
                    st.success(f"News lane: found {len(result_df):,} matching videos across {len(_nl_countries)} region pass(es) for {selected_category}.")
                    try:
                        if _quota_conn is not None:
                            _profile_key = _PROFILE_KEYS.get(selected_category) or (
                                "legacy-" + selected_category.lower().replace(" ", "-").replace("&", "and"))
                            research_db.ensure_profile(_quota_conn, _profile_key, selected_category)
                            _run_id = research_db.start_run(
                                _quota_conn, _profile_key,
                                {"mode": "news-lane", "regions": _nl_countries,
                                 "days": days, "max_per_keyword": max_per_keyword,
                                 "min_views": int(min_views)},
                                estimated_cost)
                            research_db.save_results(_quota_conn, _run_id, result_df)
                            research_db.finish_run(_quota_conn, _run_id)
                    except Exception:
                        pass
            except RuntimeError as exc:
                st.error(f"YouTube API error: {exc}")
                st.caption("Check that YouTube Data API v3 is enabled, the key is valid, and your Google Cloud project has quota remaining.")
            except Exception:
                st.error("Unexpected error: the run stopped safely and no results were changed. If it repeats, note the steps taken and report it.")
        elif research_mode == "Competitor":
            try:
                if not _comp_watchlist:
                    st.warning("The watchlist for this profile is empty. Add competitor channels in the sidebar first.")
                else:
                    with st.spinner("Collecting competitor channel data…"):
                        result_df, _profiles_map, _target_df = run_competitor_cycle(
                            api_key.strip(), _comp_watchlist,
                            _comp_target_id if _comp_include_target else None,
                            int(_comp_videos_per), category=selected_category)
                    if _quota_guard is not None:
                        _quota_guard.record(estimated_cost)
                    st.session_state["competitor_results"] = result_df
                    st.session_state["competitor_target"] = _target_df
                    st.session_state["competitor_profiles"] = _profiles_map
                    st.session_state["competitor_category"] = selected_category
                    if result_df.empty and _target_df.empty:
                        st.warning("No competitor videos were collected. The watchlist channels may have no public uploads.")
                    else:
                        st.success(f"Competitor cycle complete: {len(result_df):,} competitor videos from {len(_comp_watchlist)} channel(s) analysed.")
                        try:
                            if _quota_conn is not None:
                                _profile_key = _PROFILE_KEYS.get(selected_category) or (
                                    "legacy-" + selected_category.lower().replace(" ", "-").replace("&", "and"))
                                research_db.ensure_profile(_quota_conn, _profile_key, selected_category)
                                _run_id = research_db.start_run(
                                    _quota_conn, _profile_key,
                                    {"mode": "competitor", "channels": [w["channel_id"] for w in _comp_watchlist],
                                     "videos_per_channel": int(_comp_videos_per),
                                     "target": _comp_target_id if _comp_include_target else None},
                                    estimated_cost)
                                _current_snaps = []
                                for _cid, _prof in _profiles_map.items():
                                    research_db.save_competitor_snapshot(_quota_conn, _run_id, _cid, _prof)
                                    _current_snaps.append({"channel_id": _cid, **_prof})
                                _all_videos = pd.concat([result_df, _target_df], ignore_index=True) if not _target_df.empty else result_df
                                research_db.save_competitor_videos(_quota_conn, _run_id, _all_videos)
                                _prev_run = research_db.previous_competitor_run(_quota_conn, _profile_key, _run_id)
                                _prev_snaps = None
                                if _prev_run is not None:
                                    _prev_snaps = [s for s in research_db.list_competitor_snapshots(_quota_conn, _profile_key)
                                                   if s["run_id"] == _prev_run]
                                st.session_state["competitor_comparison"] = compare_snapshots(_current_snaps, _prev_snaps)
                                research_db.finish_run(_quota_conn, _run_id)
                        except Exception:
                            pass
            except RuntimeError as exc:
                st.error(f"YouTube API error: {exc}")
                st.caption("Check that YouTube Data API v3 is enabled, the key is valid, and your Google Cloud project has quota remaining.")
            except Exception:
                st.error("Unexpected error: the run stopped safely and no results were changed. If it repeats, note the steps taken and report it.")
        else:
            try:
                with st.spinner("Collecting YouTube video and channel data…"):
                    result_df = fetch_research(
                        api_key.strip(), keywords, days, max_per_keyword, int(max_subscribers),
                        int(min_views), region_codes[region], language, include_hidden_subscribers,
                        category=selected_category
                    )
                st.session_state["viral_results"] = result_df
                st.session_state["viral_category"] = selected_category
                if result_df.empty:
                    st.warning("No videos matched these filters. Try a longer date range, lower minimum views, or broader keywords.")
                else:
                    st.success(f"Found {len(result_df):,} matching videos for {selected_category}.")
                    # Phase A (additive only): record the quota spend and
                    # persist the results to SQLite. Storage must never
                    # break the app, so failures here are swallowed.
                    try:
                        if _quota_guard is not None:
                            _quota_guard.record(estimated_cost)
                            # Stage 1 improvement: re-render the usage
                            # caption AFTER recording, so the figure shown
                            # includes this run (the pre-run caption above
                            # necessarily shows the pre-run total).
                            try:
                                st.caption(f"Daily quota usage: {_quota_guard.used_today()} of {_quota_guard.cap} units used today (Pacific day).")
                            except Exception:
                                pass
                        if _quota_conn is not None:
                            _profile_key = _PROFILE_KEYS.get(selected_category) or (
                                "legacy-" + selected_category.lower().replace(" ", "-").replace("&", "and"))
                            research_db.ensure_profile(_quota_conn, _profile_key, selected_category)
                            _run_id = research_db.start_run(
                                _quota_conn, _profile_key,
                                {"days": days, "max_per_keyword": max_per_keyword,
                                 "max_subscribers": int(max_subscribers),
                                 "min_views": int(min_views), "region": region,
                                 "language": language,
                                 "include_hidden_subscribers": include_hidden_subscribers},
                                estimated_cost)
                            research_db.save_results(_quota_conn, _run_id, result_df)
                            research_db.finish_run(_quota_conn, _run_id)
                    except Exception:
                        pass
            except RuntimeError as exc:
                st.error(f"YouTube API error: {exc}")
                st.caption("Check that YouTube Data API v3 is enabled, the key is valid, and your Google Cloud project has quota remaining.")
            except Exception:
                # Phase 2.2 (P1): generic message only — a raw exception can
                # embed the request URL, which carries the API key.
                st.error("Unexpected error: the run stopped safely and no results were changed. If it repeats, note the steps taken and report it.")

# Phase 2.4 — Competitor results (kept separate from Standard/News Lane
# results so the three result types are never confused).
_comp_results = st.session_state.get("competitor_results")
if research_mode == "Competitor" and isinstance(_comp_results, pd.DataFrame) and not _comp_results.empty:
    st.divider()
    st.subheader(f"Competitor analysis: {st.session_state.get('competitor_category', selected_category)}")
    _profiles_map = st.session_state.get("competitor_profiles", {})
    _target_df = st.session_state.get("competitor_target", pd.DataFrame())
    _summaries = channel_summary(_comp_results, _profiles_map)
    if isinstance(_target_df, pd.DataFrame) and not _target_df.empty:
        _t_summaries = channel_summary(_target_df, _profiles_map)
        for _s in _t_summaries:
            _s["Channel"] = f"{_s['Channel']} (your channel)"
        _summaries = _t_summaries + _summaries
    if _summaries:
        st.markdown("### Channels compared")
        st.dataframe(pd.DataFrame(_summaries)[
            ["Channel", "Subscribers", "Total views (channel)", "Videos analysed",
             "Uploads/week", "Median views/day", "Median views/subscribers", "Best video", "Best video URL"]
        ], use_container_width=True, hide_index=True)
    _gaps = gap_topics(_comp_results, _target_df if isinstance(_target_df, pd.DataFrame) else pd.DataFrame())
    st.markdown("### Content gaps — stories competitors cover that your recent uploads do not")
    if _gaps:
        st.dataframe(pd.DataFrame(_gaps), use_container_width=True, hide_index=True)
    else:
        st.caption("No clear gaps in this cycle: every strong competitor story cluster also appears in your recent uploads, or competitor data was too thin to cluster.")
    st.markdown("### Trends")
    _comparison = st.session_state.get("competitor_comparison") or {"has_history": False, "deltas": []}
    if not _comparison.get("has_history"):
        st.info("Baseline cycle — no earlier competitor snapshot exists for this profile, so no trend is claimed. Historical data is missing by definition on the first cycle; trends appear from the second cycle onward, comparing dated snapshots.")
    elif _comparison.get("deltas"):
        st.dataframe(pd.DataFrame(_comparison["deltas"]), use_container_width=True, hide_index=True)
    else:
        st.caption("A previous snapshot exists but no tracked channel appears in both cycles yet.")
    st.markdown("### Competitor videos (scored with the standard formulas, competitor set only)")
    _ctable = _comp_results.sort_values("Opportunity Score", ascending=False).reset_index(drop=True)
    st.dataframe(_ctable[["Title", "Channel", "Published", "Views", "Views/day", "Subscribers",
                          "Views/subscribers", "Viral Potential Score", "Opportunity Score", "URL"]],
                 use_container_width=True, hide_index=True)
    _dl1, _dl2, _dl3 = st.columns(3)
    _dl1.download_button("Download competitor report (CSV)", _ctable.to_csv(index=False),
                         file_name="competitor-report.csv", mime="text/csv")
    try:
        _xconn = research_db.connect()
        _xkey = _PROFILE_KEYS.get(st.session_state.get("competitor_category", selected_category)) or ""
        _watch_rows = research_db.list_competitors(_xconn, _xkey)
        _snap_rows = research_db.list_competitor_snapshots(_xconn, _xkey)
        _xconn.close()
    except Exception:
        _watch_rows, _snap_rows = [], []
    _dl2.download_button("Download watchlist (CSV)",
                         to_csv_text(_watch_rows, ["channel_id", "name", "source", "added_at"]),
                         file_name="competitor-watchlist.csv", mime="text/csv")
    _dl3.download_button("Download snapshots (CSV)",
                         to_csv_text(_snap_rows, ["run_id", "finished_at", "channel_id", "subscribers", "total_views", "video_count"]),
                         file_name="competitor-snapshots.csv", mime="text/csv")

results = st.session_state.get("viral_results")
if isinstance(results, pd.DataFrame) and not results.empty:
    st.divider()
    st.subheader(f"Results: {st.session_state.get('viral_category', selected_category)}")
    format_choice = st.selectbox(
        "Format",
        ["All formats", "Shorts", "Long", "Unknown"],
        help="Shorts: up to 180 seconds AND vertical/square format. "
             "Videos whose format cannot be determined are listed as Unknown.",
    )
    sort_by = st.selectbox(
        "Sort results by",
        ["Opportunity Score", "Viral Potential Score", "Viral score", "Views", "Views/day", "Views/subscribers", "Newest"],
    )
    sort_map = {
        "Opportunity Score": ("Opportunity Score", False),
        "Viral Potential Score": ("Viral Potential Score", False),
        "Viral score": ("Viral score", False), "Views": ("Views", False),
        "Views/day": ("Views/day", False), "Views/subscribers": ("Views/subscribers", False),
        "Newest": ("Published", False),
    }
    col, asc = sort_map[sort_by]
    # Stage 1 improvement: story clusters are computed on the full result
    # set (before filtering) so cluster sizes stay stable across filters.
    _filtered = add_cluster_columns(results)
    if format_choice != "All formats" and "Format" in results.columns:
        _filtered = _filtered[_filtered["Format"] == {"Shorts": "short", "Long": "long", "Unknown": "unknown"}[format_choice]]
    if "Language" in results.columns:
        language_choice = st.selectbox(
            "Language (post-filter)",
            ["All languages", "English", "Uncertain", "Non-English"],
            help="News lane post-filter, applied per result independently of region. "
                 "Uncertain results are always retained in the data and flagged.",
        )
        if language_choice != "All languages":
            _filtered = _filtered[_filtered["Language"] == {"English": "english", "Uncertain": "uncertain", "Non-English": "non_english"}[language_choice]]
    shown = _filtered.sort_values(col, ascending=asc, na_position="last").reset_index(drop=True)
    a, b, c, d = st.columns(4)
    a.metric("Videos", f"{len(shown):,}")
    b.metric("Total views", f"{int(shown['Views'].sum()):,}")
    c.metric("Median views/day", f"{shown['Views/day'].median():,.0f}")
    ratios = shown["Views/subscribers"].dropna()
    d.metric("Median views/subscribers", f"{ratios.median():.2f}×" if not ratios.empty else "N/A")
    if "Regions" in shown.columns:
        st.markdown("### News lane — regional coverage")
        _coverage_rows = []
        for _grp in ["GB", "US", "EUROPE"]:
            _sub = shown[shown["Region groups"].str.contains(_grp, regex=False)]
            if not _sub.empty:
                _coverage_rows.append({
                    "Region group": _grp,
                    "Videos": len(_sub),
                    "English": int((_sub["Language"] == "english").sum()),
                    "Uncertain (kept, flagged)": int((_sub["Language"] == "uncertain").sum()),
                    "Non-English": int((_sub["Language"] == "non_english").sum()),
                    "Production candidates": int((_sub["Tier"] == "candidate").sum()),
                    "Story signals": int((_sub["Tier"] == "signal").sum()),
                })
        if _coverage_rows:
            st.dataframe(pd.DataFrame(_coverage_rows), use_container_width=True, hide_index=True)
        st.caption("Production candidates (3,000 subscribers or fewer, count visible) are what a small channel can win with; story signals are the news itself, mostly from big channels.")
    st.markdown("### Topic ideas ranked by opportunity")
    st.caption(
        "Scores are estimates relative to this search result set, not official YouTube metrics. "
        "Observed competition counts only the filtered candidate videos found for a keyword; "
        "it does not measure all competition on YouTube."
    )
    keyword_summary = (
        shown.groupby("Keyword", dropna=False)
        .agg(
            Candidate_videos=("Video ID", "count"),
            Median_views_per_day=("Views/day", "median"),
            Median_viral_potential=("Viral Potential Score", "median"),
            Median_opportunity=("Opportunity Score", "median"),
            Competition=("Topic competition", lambda values: values.mode().iloc[0] if not values.mode().empty else "Medium"),
        )
        .reset_index()
        .sort_values(["Median_opportunity", "Median_views_per_day"], ascending=False)
        .rename(columns={
            "Keyword": "Topic keyword",
            "Candidate_videos": "Candidate videos",
            "Median_views_per_day": "Median views/day",
            "Median_viral_potential": "Median viral potential",
            "Median_opportunity": "Opportunity score",
            "Competition": "Observed competition",
        })
    )
    st.dataframe(keyword_summary, use_container_width=True, hide_index=True)

    st.markdown("### Video candidates")
    # Stage 1 improvement: optional story grouping — shows the strongest
    # video per story cluster. All individual records remain in the data,
    # the summary above and the CSV export; this affects only this table.
    _group_by_story = st.checkbox(
        "Group by story (strongest video per story)", value=False,
        help="Videos covering the same story share a Story cluster ID. "
             "Grouping shows one representative per cluster here; nothing is removed from the data.",
    )
    if _group_by_story and "Story cluster" in shown.columns:
        _rep_idx = shown.groupby("Story cluster")["Viral Potential Score"].idxmax()
        _display = shown.loc[_rep_idx].sort_values(col, ascending=asc, na_position="last").reset_index(drop=True)
    else:
        _display = shown
    _table = _display.copy()
    _table["Topic"] = _table["Keyword"]
    if "Format" not in _table.columns:
        _table["Format"] = "Unknown"
    _table["Format"] = _table["Format"].map(
        {"short": "Shorts", "long": "Long", "unknown": "Unknown"}).fillna(_table["Format"])
    _cols = ["Title", "Channel", "Topic", "Format", "Story cluster", "Cluster size",
             "Published", "Views", "Views/day", "Subscribers",
             "Views/subscribers", "Viral score", "Viral Potential Score",
             "Topic competition", "Opportunity Score", "Opportunity label", "URL"]
    if "Regions" in _table.columns:
        _cols = ["Title", "Channel", "Tier", "Language", "Regions", "Region groups",
                 "Keywords found", "Topic", "Format", "Story cluster", "Cluster size",
                 "Published", "Views", "Views/day", "Subscribers",
                 "Views/subscribers", "Viral score", "Viral Potential Score",
                 "Topic competition", "Opportunity Score", "Opportunity label", "URL"]
    st.dataframe(
        _table[_cols],
        use_container_width=True, hide_index=True,
        column_config={
            "URL": st.column_config.LinkColumn("Watch", display_text="Open video"),
            "Views": st.column_config.NumberColumn(format="%d"),
            "Subscribers": st.column_config.NumberColumn(format="%d"),
            "Views/day": st.column_config.NumberColumn(format="%.1f"),
            "Views/subscribers": st.column_config.NumberColumn(format="%.2f×"),
            "Viral score": st.column_config.NumberColumn(format="%.2f"),
            "Viral Potential Score": st.column_config.NumberColumn(format="%d/100"),
            "Opportunity Score": st.column_config.NumberColumn(format="%d/100"),
        },
    )
    st.divider()
    st.subheader("3. Create an original-script prompt for ChatGPT")
    st.write(
        "Choose a promising topic and create a ready-to-paste prompt. The prompt uses public metadata "
        "as research context, not as material to copy or rewrite."
    )
    topic_options = keyword_summary["Topic keyword"].tolist()
    chosen_topic = st.selectbox("Choose a topic for your video", topic_options, key="prompt_topic")
    prompt_col1, prompt_col2, prompt_col3 = st.columns(3)
    with prompt_col1:
        target_language = st.selectbox("Script language", ["English", "Urdu", "English + Urdu"], index=0)
        target_duration = st.selectbox("Video duration", ["60-second Short", "3 minutes", "5 minutes", "8 minutes", "10 minutes"], index=2)
    with prompt_col2:
        target_style = st.selectbox("Video style", ["Documentary", "Explainer", "Mystery storytelling", "Top facts", "Educational storytelling"])
        target_audience = st.selectbox("Target audience", ["General audience", "Beginners", "Space and science fans", "History fans", "Families"])
    with prompt_col3:
        voice_style = st.selectbox("Narration tone", ["Clear and engaging", "Cinematic documentary", "Warm and conversational", "Suspenseful but factual"])
        include_shorts = st.checkbox("Also suggest a Shorts version", value=True)
    unique_angle = st.text_input(
        "Your preferred unique angle (optional)",
        placeholder="e.g. explain what most videos miss, with verified facts and a strong opening",
    )

    topic_rows = shown[shown["Keyword"] == chosen_topic].sort_values("Opportunity Score", ascending=False).head(5)
    refs = []
    for _, refrow in topic_rows.iterrows():
        refs.append(
            f"- Title: {refrow['Title']} | Channel: {refrow['Channel']} | "
            f"Views: {int(refrow['Views']):,} | Views/day: {refrow['Views/day']} | "
            f"Published: {refrow['Published']} | URL: {refrow['URL']}"
        )
    reference_block = "\\n".join(refs) if refs else "No candidate video metadata available."
    prompt_text = f"""You are an expert YouTube researcher, fact-checker, and original scriptwriter.

TASK
Create an ORIGINAL YouTube video concept and script about: {chosen_topic}
Selected category: {st.session_state.get('viral_category', selected_category)}
Language: {target_language}
Target duration: {target_duration}
Format: {target_style}
Audience: {target_audience}
Narration tone: {voice_style}
Optional unique angle: {unique_angle.strip() or "Choose a distinctive angle that adds value beyond common summaries."}

REFERENCE RESEARCH (metadata only; use as topic signals, not as text to copy)
{reference_block}

STRICT ORIGINALITY AND ACCURACY RULES
1. Do not copy, closely paraphrase, or imitate the wording, structure, jokes, distinctive framing, or narration of the reference videos.
2. Do not assume that video titles or view counts prove a factual claim. Verify important factual claims using reliable primary or authoritative sources, and provide source links.
3. If a fact cannot be verified, label it as uncertain or omit it. Never invent quotes, studies, dates, or statistics.
4. Develop a fresh thesis, structure, examples, and transitions. Do not reproduce any reference video's transcript.
5. Do not include copyrighted footage, music, images, or other assets unless the user has rights or a suitable licence. Suggest original visuals, public-domain materials, or properly licensed assets and identify any licensing checks needed.
6. Do not guarantee that the script is copyright-free or that it cannot receive a claim. Flag legal uncertainty for human review.

DELIVERABLES
A. Explain why this topic may interest viewers, distinguishing observed signals from speculation.
B. Give 3 original title options and 3 thumbnail concepts.
C. Write a compelling opening hook, then a complete timed script with narration, scene/visual suggestions, and on-screen text.
D. Add a fact-check table: claim, source URL, confidence, and whether further verification is needed.
E. Provide a list of original visual prompts and sound-design suggestions that avoid copying reference assets.
F. Add a pre-publication checklist for factual accuracy, originality, licences, music, and platform policies.
{"Also create a separate 30–60 second Shorts adaptation with a distinct hook and wording." if include_shorts else "Do not create a Shorts adaptation unless requested separately."}

Return practical, production-ready output. Clearly separate verified facts, creative suggestions, and items requiring human review."""
    prompt_widget_key = "generated_script_prompt_" + hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()[:12]
    st.text_area("Generated ChatGPT prompt", value=prompt_text, height=320, key=prompt_widget_key)
    st.download_button(
        "⬇️ Download ChatGPT script prompt (TXT)",
        data=prompt_text.encode("utf-8"),
        file_name="chatgpt_original_script_prompt.txt",
        mime="text/plain",
        use_container_width=True,
    )

    with st.expander("Quality & copyright review checklist"):
        st.caption(
            "This is a human review checklist, not a legal opinion or automated copyright detector. "
            "It cannot guarantee that a video will avoid claims."
        )
        review_items = [
            "The script has a distinct thesis, structure, and wording.",
            "Important facts have reliable source links and have been checked.",
            "No reference transcript, distinctive phrasing, or creator-specific style was copied.",
            "Every image, clip, music track, sound effect, and font has a documented licence or permission.",
            "AI-generated content has been reviewed for factual errors and misleading depictions.",
            "Titles and thumbnails accurately represent the video.",
            "The final script and assets have been reviewed by a human before publishing.",
        ]
        for item in review_items:
            st.checkbox(item, key="review_" + str(review_items.index(item)))

    with st.expander("Plugin Manager — future automation connectors"):
        st.info(
            "Manual workflow is active. This section is an extension point only; no external AI or video-generation plugin is connected yet."
        )
        st.markdown(
            "- **ChatGPT Prompt Export:** Available now; copy or download the generated prompt.\n"
            "- **OpenAI API Script Writer:** Planned plugin; requires an OpenAI API key and API usage billing.\n"
            "- **Research/Fact-check Connector:** Planned plugin; should return source URLs and confidence notes.\n"
            "- **Voice-over Connector:** Planned plugin for a provider such as ElevenLabs.\n"
            "- **Video Generation/Editing Connector:** Planned plugin for licensed assets and supported providers.\n\n"
            "Future connectors should be installed and configured individually, with API keys stored in Streamlit Secrets rather than source code."
        )

    st.divider()
    st.download_button(
        "⬇️ Download results as CSV",
        data=shown.to_csv(index=False).encode("utf-8-sig"),
        file_name="youtube_viral_topic_research.csv",
        mime="text/csv",
        use_container_width=True,
    )
    with st.expander("View video descriptions and thumbnails"):
        for _, row in shown.head(20).iterrows():
            st.markdown(f"**[{row['Title']}]({row['URL']})**")
            st.caption(f"{row['Channel']} · {row['Views']:,} views · Keyword: {row['Keyword']}")
            if row.get("Thumbnail"):
                st.image(row["Thumbnail"], width=220)
            st.write(row["Description"])
            st.divider()
else:
    st.markdown("### How the metrics work")
    st.markdown(
        "- **Views/day:** total views divided by the approximate age of the video.\n"
        "- **Views/subscribers:** compares video views with channel subscriber count.\n"
        "- **Viral score:** a heuristic for sorting candidates, not an official YouTube metric.\\n"
        "- **Viral Potential Score (0–100):** a relative score using views/day, views/subscribers, and recency within this result set.\\n"
        "- **Topic competition:** a low/medium/high proxy based on filtered candidate counts per keyword, not the whole YouTube market.\\n"
        "- **Opportunity Score (0–100):** combines the relative viral score with the inverse of the observed competition proxy."
    )
    st.caption("Search results depend on your keywords, region, selected date range, YouTube API quota, and public data availability.")


# Stage 1 improvement: visible run history. Read-only; storage problems
# must never break the app, and the connection is always closed.
st.divider()
st.subheader("Research history")
_hist_conn = None
try:
    try:
        _hist_conn = research_db.connect()
    except Exception:
        _hist_conn = None
    if _hist_conn is None:
        st.caption("History unavailable.")
    else:
        _runs = research_db.list_runs(_hist_conn, limit=20)
        if not _runs:
            st.caption("No runs recorded yet. History is stored locally with the app; on Streamlit Cloud it may be cleared when the app restarts.")
        else:
            import json as _json

            _hist_rows = []
            for _r in _runs:
                try:
                    _p = _json.loads(_r.get("params_json") or "{}")
                except Exception:
                    _p = {}
                _hist_rows.append({
                    "Run": _r["run_id"],
                    "When (UTC)": (_r.get("started_at") or "").replace("T", " ")[:16],
                    "Profile": _r.get("display_name") or _r.get("profile_key"),
                    "Days": _p.get("days", "—"),
                    "Region": _p.get("region", "—"),
                    "Language": _p.get("language", "—"),
                    "Results": _r.get("results_count", 0),
                    "Est. cost (units)": _r.get("quota_cost", 0),
                    "Status": _r.get("status", ""),
                })
            st.dataframe(pd.DataFrame(_hist_rows), use_container_width=True, hide_index=True)
            st.caption("History is stored locally with the app; on Streamlit Cloud it may be cleared when the app restarts. Durable storage is a separate, later decision.")
except Exception:
    st.caption("History unavailable.")
finally:
    if _hist_conn is not None:
        _hist_conn.close()
