import hashlib
import os
from datetime import datetime

import pandas as pd
import streamlit as st

from yt_research import db as research_db
from yt_research import startup as startup_recovery
from yt_research.profiles import (
    facebook_page_names,
    facebook_profiles,
    language_label_for,
    load_category_map,
    load_defaults,
    profile_by_key,
    profile_list,
    region_label_for,
)
from yt_research.quota import QuotaGuard, check_run_allowed, estimate_run_cost
from yt_research import job_triggers as _jobs_mod
from yt_research.job_triggers import (
    QuotaRefused as _JobQuotaRefused,
    make_repo_files as _make_repo_files,
    next_execution_info as _next_execution_info,
    process_commands as _process_job_commands,
    process_triggers as _process_job_triggers,
)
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
from yt_research.facebook_import import (
    CANONICAL_COLUMNS,
    METRIC_COLUMNS,
    build_snapshot,
    cross_page_gaps,
    engagement_of,
    export_csv,
    page_analytics,
    parse_facebook_csv,
    parse_snapshot,
    youtube_to_facebook_gaps,
)
from yt_research.github_store import (
    GitHubConflict,
    GitHubSnapshotStore,
    GitHubStoreError,
)
from yt_research.facebook_restore import restore_all, restore_one
from yt_research.facebook_trends import (
    INSUFFICIENT_MESSAGE as FB_INSUFFICIENT_MESSAGE,
    biggest_movers,
    freshness as fb_freshness,
    movement_rows as fb_movement_rows,
    page_trend_rows as fb_page_trend_rows,
    page_trends as fb_page_trends,
    period_comparison as fb_period_comparison,
    post_movements as fb_post_movements,
    trends_csv as fb_trends_csv,
)

# Durable Facebook snapshots live in this PRIVATE repository only.
_GH_SNAPSHOT_OWNER = "mksaicreation-design"
_GH_SNAPSHOT_REPO = "facebook-automation-system"


def _github_snapshot_store():
    """GitHub snapshot store when a token is configured in the app's
    Secrets (key: github_snapshots_token); None otherwise, in which case
    snapshot downloads remain the manual persistence path."""
    try:
        token = st.secrets.get("github_snapshots_token", "")
    except Exception:
        token = ""
    if not token:
        return None
    return GitHubSnapshotStore(_GH_SNAPSHOT_OWNER, _GH_SNAPSHOT_REPO, token)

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

# Phase 2.6b: durable state recovery, checked once per session. Profiles
# were initialised above from profiles.yaml (load_category_map) before
# any restoration, per the recovery design. A healthy database starts
# untouched; a corrupt one stops the app with guidance and is never
# overwritten; a missing one is restored from the latest valid snapshot
# in the private repo, or the app starts fresh WITH the warning shown —
# an empty start is never reported as a recovery.
if "startup_recovery" not in st.session_state:
    try:
        _state_token = st.secrets.get("github_snapshots_token", "")
    except Exception:
        _state_token = ""
    try:
        st.session_state["startup_recovery"] = startup_recovery.ensure_database(
            token=_state_token or None)
    except Exception as _startup_exc:  # recovery must never break startup itself
        st.session_state["startup_recovery"] = {
            "status": "no-recovery", "reason": "startup-error",
            "detail": str(_startup_exc)}
_startup = st.session_state["startup_recovery"]
if _startup["status"] == "corrupt":
    st.error(f"⚠️ The app database failed its integrity check ({_startup['detail']}). "
             f"{_startup['guidance']}")
    st.stop()
elif _startup["status"] == "restored":
    st.success(f"♻️ App state recovered from durable snapshot {_startup['snapshot']} "
               f"(exported {_startup['exported_at']}): {_startup['rows']} records restored "
               "with their original IDs, timestamps and quota history.")
elif _startup["status"] == "no-recovery":
    st.warning(f"ℹ️ Started with a fresh database — durable recovery unavailable "
               f"({_startup.get('reason')}): {_startup.get('detail', '')} "
               "Any earlier research history is NOT in this database.")

with st.sidebar:
    st.header("Search settings")
    # News Lane (design approved 30 Dec 2026): a separate discovery mode
    # with regional passes, two-tier output and its own controls below.
    research_mode = st.radio(
        "Research mode", ["Standard", "News lane", "Competitor", "Facebook", "Jobs"], horizontal=True,
        help="Standard: one scoped search with the subscriber limit. "
             "News lane: regional discovery passes (GB / US / Europe panels), "
             "no subscriber cap, results separated into story signals and "
             "production candidates. "
             "Competitor: watchlist channel analysis via uploads playlists "
             "(no search calls), benchmarked against your own channel. "
             "Facebook: manual CSV import of your own Pages' Business Suite "
             "exports — no API, no tokens.",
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
    elif research_mode == "Competitor":
        # Phase 2.4 — Competitor mode: watchlist management for the
        # profile chosen in step 1 (its key comes from the category map).
        _comp_category = st.session_state.get("category_select", _DEFAULT_CATEGORY)
        _comp_key = _PROFILE_KEYS.get(_comp_category) or (
            "legacy-" + _comp_category.lower().replace(" ", "-").replace("&", "and"))
        _comp_profile = profile_by_key(_comp_key)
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
    else:
        # Phase 2.5a — Facebook mode: Page manager + CSV import panel.
        # Manual imports ONLY — no Graph API, no tokens, no publishing.
        max_subscribers = 0
        include_hidden_subscribers = True
        region = "Facebook"
        language = "English"
        min_views = 0
        _fb_profiles = facebook_profiles()
        _fb_conn = None
        try:
            _fb_conn = research_db.connect()
            for _p in _fb_profiles:
                research_db.ensure_fb_page(_fb_conn, _p["page_id"], _p.get("key"), _p.get("display_name"))
        except Exception:
            _fb_conn = None
        st.markdown("**Facebook Page Manager**")
        if _fb_conn is None:
            st.caption("Page storage is unavailable right now; Facebook imports are disabled.")
            _fb_pages = []
        else:
            _fb_pages = research_db.list_fb_pages(_fb_conn)
            _fb_by_id = {p["page_id"]: p for p in _fb_pages}
            for _p in _fb_profiles:
                _reg = _fb_by_id.get(_p["page_id"], {})
                _enabled = bool(_reg.get("enabled"))
                _cols = st.columns([4, 1])
                _cols[0].caption(f"{_p.get('display_name')} · ID {_p['page_id']} · {'enabled' if _enabled else 'disabled'}")
                if _cols[1].button("Disable" if _enabled else "Enable", key=f"fb_toggle_{_p['page_id']}"):
                    research_db.set_fb_page_enabled(_fb_conn, _p["page_id"], not _enabled)
                    st.rerun()
            _fb_enabled_pages = [p for p in _fb_pages if p["enabled"]]
            st.markdown("**Import CSV (Business Suite export)**")
            if not _fb_enabled_pages:
                st.caption("Enable at least one Page above before importing.")
            else:
                _fb_target = st.selectbox(
                    "Page this file belongs to",
                    options=[p["page_id"] for p in _fb_enabled_pages],
                    format_func=lambda pid: next((f"{p['name']} ({pid})" for p in _fb_enabled_pages if p["page_id"] == pid), pid),
                    key="fb_target_page")
                _fb_file = st.file_uploader("Business Suite CSV export", type=["csv"], key="fb_csv_upload")
                if _fb_file is not None and st.button("Import this CSV"):
                    _parsed = parse_facebook_csv(_fb_file.getvalue(), _fb_target, _fb_file.name)
                    if not _parsed["ok"]:
                        research_db.record_fb_import(_fb_conn, _fb_target, "csv", _fb_file.name,
                                                     0, 0, 0, "failed", [_parsed["error"]])
                        st.error(_parsed["error"])
                    else:
                        _existing = {r[0] for r in _fb_conn.execute("SELECT post_id FROM fb_posts").fetchall()}
                        _dups = sum(1 for r in _parsed["records"] if r["post_id"] in _existing)
                        _import_id = research_db.record_fb_import(
                            _fb_conn, _fb_target, "csv", _fb_file.name, _parsed["imported"],
                            _dups, _parsed["rejected"],
                            "complete" if _parsed["rejected"] == 0 else "partial",
                            _parsed["warnings"])
                        for _record in _parsed["records"]:
                            research_db.upsert_fb_post(_fb_conn, _record)
                            research_db.save_fb_snapshot_row(_fb_conn, _import_id, _record)
                        _snap_files = build_snapshot(_parsed["records"], {"filename": _fb_file.name})
                        st.session_state["fb_snapshot_files"] = _snap_files
                        st.session_state["fb_last_import"] = {
                            "imported": _parsed["imported"], "duplicates": _dups,
                            "rejected": _parsed["rejected"], "warnings": _parsed["warnings"]}
                        # Durable persistence: automatic GitHub write-back
                        # when a token is configured; downloads are the
                        # fallback and are always offered in the main panel.
                        _snap_name = f"import-{_import_id:06d}"
                        _gh_store = _github_snapshot_store()
                        if _gh_store is None:
                            st.session_state["fb_github_status"] = (
                                "not_configured",
                                "GitHub persistence is not configured — download both snapshot files "
                                "from the main panel and keep them in the private facebook-automation-system repo.")
                        else:
                            try:
                                _gh_store.save_snapshot(_snap_name, _snap_files)
                                st.session_state["fb_github_status"] = (
                                    "saved",
                                    f"Snapshot {_snap_name} saved automatically to the private "
                                    "facebook-automation-system repo (fb-snapshots/).")
                            except GitHubConflict:
                                st.session_state["fb_github_status"] = (
                                    "conflict",
                                    f"A different snapshot named {_snap_name} already exists on GitHub and was "
                                    "NOT overwritten. Download both files from the main panel and keep them safely.")
                            except GitHubStoreError as exc:
                                st.session_state["fb_github_status"] = (
                                    "failed",
                                    f"Automatic GitHub save failed: {exc} Your import is stored for this "
                                    "session — download both snapshot files from the main panel so it is not lost.")
                        st.rerun()
            st.markdown("**Restore from a saved snapshot**")
            _snap_posts = st.file_uploader("Snapshot posts.csv", type=["csv"], key="fb_snap_posts")
            _snap_manifest = st.file_uploader("Snapshot manifest.json (optional, verifies integrity)", type=["json"], key="fb_snap_manifest")
            if _snap_posts is not None and st.button("Restore snapshot"):
                try:
                    if _snap_manifest is not None:
                        _records, _manifest = parse_snapshot({
                            "posts.csv": _snap_posts.getvalue().decode("utf-8-sig"),
                            "manifest.json": _snap_manifest.getvalue().decode("utf-8-sig")})
                        _restore_pages = _manifest.get("page_ids") or []
                    else:
                        _parsed_snap = parse_facebook_csv(_snap_posts.getvalue(), "", "snapshot posts.csv")
                        if not _parsed_snap["ok"]:
                            raise ValueError(_parsed_snap["error"])
                        _records = _parsed_snap["records"]
                        _restore_pages = sorted({r["page_id"] for r in _records})
                    _import_id, _added, _dups = research_db.restore_fb_records(
                        _fb_conn, _records, ",".join(_restore_pages), "posts.csv",
                        timestamp=(_manifest.get("exported_at") if _snap_manifest is not None else None))
                    st.success(f"Snapshot restored: {len(_records)} posts ({_dups} already present).")
                except Exception as exc:
                    st.error(f"Snapshot restore failed: {exc}")
            st.markdown("**Restore from GitHub**")
            _gh_store = _github_snapshot_store()
            if _gh_store is None:
                st.caption("Not configured — when a github_snapshots_token is added to the app's Secrets, "
                           "snapshots are saved automatically and can be restored from here after any reboot.")
            else:
                try:
                    _gh_names = _gh_store.list_snapshots()
                except GitHubStoreError as exc:
                    _gh_names = []
                    st.error(f"Could not list snapshots on GitHub: {exc}")
                if _gh_names:
                    _gh_choice = st.selectbox("Saved snapshots (private repo)", options=_gh_names,
                                              index=len(_gh_names) - 1, key="fb_gh_snapshot")
                    if st.button("Restore this snapshot from GitHub"):
                        _one = restore_one(_gh_store, _fb_conn, _gh_choice)
                        if _one["status"] == "restored":
                            st.success(f"Snapshot {_gh_choice} restored from GitHub: {_one['records']} posts.")
                        elif _one["status"] == "already_restored":
                            st.info(f"Snapshot {_gh_choice}: {_one['reason']}")
                        elif _one["status"] == "skipped":
                            st.warning(f"Snapshot {_gh_choice} skipped: {_one['reason']}")
                        else:
                            st.error(f"Snapshot {_gh_choice} failed: {_one['reason']}")
                    st.markdown("**Restore All Facebook Snapshots**")
                    if not st.session_state.get("fb_restore_all_confirm"):
                        if st.button("Restore All Facebook Snapshots"):
                            st.session_state["fb_restore_all_confirm"] = True
                            st.rerun()
                    else:
                        st.warning(f"This will restore every snapshot in the private repo "
                                   f"({len(_gh_names)} found), in import order. Snapshots already "
                                   "restored are skipped — nothing is duplicated or overwritten.")
                        _rc1, _rc2 = st.columns(2)
                        if _rc1.button("Confirm Restore All"):
                            st.session_state["fb_restore_all_report"] = restore_all(_gh_store, _fb_conn)
                            st.session_state["fb_restore_all_confirm"] = False
                            st.rerun()
                        if _rc2.button("Cancel"):
                            st.session_state["fb_restore_all_confirm"] = False
                            st.rerun()
                    _ra_report = st.session_state.get("fb_restore_all_report")
                    if _ra_report:
                        if _ra_report["operation_error"]:
                            st.error(_ra_report["operation_error"])
                        else:
                            _summary = (f"Restore All: {_ra_report['discovered']} discovered · "
                                        f"{len(_ra_report['restored'])} restored · "
                                        f"{len(_ra_report['already_restored'])} already restored · "
                                        f"{len(_ra_report['failed'])} failed · "
                                        f"{len(_ra_report['skipped'])} skipped · "
                                        f"{_ra_report['total_records']} post records restored.")
                            if _ra_report["complete"]:
                                st.success(_summary)
                            else:
                                st.warning(_summary + " The restore is INCOMPLETE — see the failures below.")
                            for _f in _ra_report["failed"]:
                                st.error(f"{_f['name']}: {_f['reason']}")
                            for _s in _ra_report["skipped"]:
                                st.warning(f"{_s['name']} skipped: {_s['reason']}")
                else:
                    st.caption("No snapshots found in the private repo yet.")
            try:
                _fb_conn.close()
            except Exception:
                pass
        st.markdown("**App state backup (Phase 2.6b)**")
        st.caption("Backs up the app's operational state (research history, competitor data and the quota ledger — not Facebook data, which has its own snapshots above) to the private repo under state-snapshots/. Manual only; on the next fresh start the app restores the latest valid state snapshot automatically.")
        if _gh_store is None:
            st.caption("Not configured — add a github_snapshots_token to the app's Secrets to enable state backups.")
        elif st.button("Back up app state now"):
            try:
                _bk_token = st.secrets.get("github_snapshots_token", "")
            except Exception:
                _bk_token = ""
            _bk = startup_recovery.backup_now(token=_bk_token or None)
            if _bk["status"] == "saved":
                st.success(f"App state backed up as {_bk['snapshot']}: {_bk['records']} records (exported {_bk['exported_at']}).")
            elif _bk["status"] == "skipped":
                st.info(_bk["reason"])
            elif _bk["status"] == "busy":
                st.warning(_bk["reason"])
            else:
                st.error(f"App state backup failed: {_bk['error']}")
        st.caption("Manual imports only: this mode never calls the Facebook API and cannot publish. Snapshots are the durable record that survives app reboots — saved automatically to the private facebook-automation-system repo when GitHub persistence is configured, otherwise download both files from the main panel after each import.")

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
    if research_mode == "Facebook":
        st.info("Facebook mode works from CSV imports — use the Import CSV panel in the sidebar. This button runs YouTube research only.")
    elif not api_key.strip():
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

# Phase 2.5a — Facebook import results (manual CSV data only; kept fully
# separate from the YouTube result sets).
if research_mode == "Facebook":
    st.divider()
    st.subheader("Facebook Import — your Pages' imported data")
    _fb_last = st.session_state.get("fb_last_import")
    if _fb_last:
        st.success(f"Last import: {_fb_last['imported']} posts imported, "
                   f"{_fb_last['duplicates']} duplicates skipped, {_fb_last['rejected']} rejected.")
        for _w in _fb_last.get("warnings", []):
            st.warning(_w)
    _gh_status = st.session_state.get("fb_github_status")
    if _gh_status:
        _kind, _msg = _gh_status
        if _kind == "saved":
            st.success(_msg)
        elif _kind == "conflict":
            st.warning(_msg)
        elif _kind == "failed":
            st.error(_msg)
        else:
            st.caption(_msg)
    _fb_files = st.session_state.get("fb_snapshot_files")
    if _fb_files:
        _sc1, _sc2 = st.columns(2)
        _sc1.download_button("Download snapshot posts.csv (durable record)",
                             _fb_files["posts.csv"], file_name="posts.csv", mime="text/csv")
        _sc2.download_button("Download snapshot manifest.json",
                             _fb_files["manifest.json"], file_name="manifest.json", mime="application/json")
        st.caption("Keep these two files together in the private facebook-automation-system repo (fb-snapshots/). After any app reboot, restore from them in the sidebar — the app's own database is temporary.")
    try:
        _fb_view_conn = research_db.connect()
        _fb_records = research_db.load_fb_posts(_fb_view_conn)
        _fb_imports = research_db.list_fb_imports(_fb_view_conn)
        _fb_history = research_db.load_fb_post_history(_fb_view_conn)
        _fb_view_conn.close()
    except Exception:
        _fb_records, _fb_imports, _fb_history = [], [], []
    if not _fb_records:
        st.caption("No Facebook posts imported yet. Enable a Page in the sidebar and import a Business Suite CSV export.")
    else:
        _fb_analytics = page_analytics(_fb_records)
        _fb_names = facebook_page_names()
        st.markdown("### Page comparison")
        _fb_page_rows = [{
            "Page": _fb_names.get(pid, pid), "Page ID": pid, "Posts": a["posts"],
            "Posts/week": a["posts_per_week"],
            "Reach (posts with data)": a["metrics"]["reach"]["posts_with_data"],
            "Total reach": a["metrics"]["reach"]["total"],
            "Total reactions": a["metrics"]["reactions"]["total"],
            "Best post": (a["best_post"] or {}).get("title"),
        } for pid, a in _fb_analytics.items()]
        st.dataframe(pd.DataFrame(_fb_page_rows), use_container_width=True, hide_index=True)
        st.caption("Blank totals mean the metric was missing from the export for every post — missing is never shown as zero.")
        st.markdown("### Imported posts (latest metrics per post)")
        _fb_table = pd.DataFrame(_fb_records)
        _fb_table["Engagement"] = _fb_table.apply(
            lambda r: engagement_of({m: r[m] for m in ("reactions", "comments", "shares")}), axis=1)
        st.dataframe(_fb_table[["created_time", "page_id", "post_type", "title", "reach",
                                "reactions", "comments", "shares", "video_views", "Engagement", "permalink"]],
                     use_container_width=True, hide_index=True)
        st.markdown("### Format comparison")
        _fmt_rows = [{"Page": _fb_names.get(pid, pid), "Format": fmt, "Posts": b["count"],
                      "Median engagement": b["median_engagement"]}
                     for pid, a in _fb_analytics.items() for fmt, b in a["formats"].items()]
        if _fmt_rows:
            st.dataframe(pd.DataFrame(_fmt_rows), use_container_width=True, hide_index=True)
        st.markdown("### Content gaps across your Pages")
        _fb_gaps = cross_page_gaps(_fb_records)
        _gap_rows = [{"Page missing the topic": _fb_names.get(pid, pid), **g}
                     for pid, gaps in _fb_gaps.items() for g in gaps]
        if _gap_rows:
            st.dataframe(pd.DataFrame(_gap_rows), use_container_width=True, hide_index=True)
        else:
            st.caption("No cross-Page gaps found in the imported data yet — every clustered topic appears on every Page, or there is too little data to cluster.")
        _yt_results = st.session_state.get("viral_results")
        if isinstance(_yt_results, pd.DataFrame) and not _yt_results.empty:
            st.markdown("### YouTube research topics not yet on Facebook")
            _yt_gap_rows = youtube_to_facebook_gaps(_fb_records, _yt_results)
            if _yt_gap_rows:
                st.dataframe(pd.DataFrame(_yt_gap_rows), use_container_width=True, hide_index=True)
            else:
                st.caption("Every YouTube research topic cluster has a matching Facebook post in the imported data.")
        st.markdown("### Exports")
        _ex1, _ex2, _ex3 = st.columns(3)
        _ex1.download_button("Posts (CSV)", export_csv(_fb_records, CANONICAL_COLUMNS),
                             file_name="facebook-posts.csv", mime="text/csv")
        _ex2.download_button("Import history (CSV)",
                             export_csv(_fb_imports, ["import_id", "page_id", "source", "filename",
                                                      "imported_at", "records_imported", "duplicates",
                                                      "rejected", "status"]),
                             file_name="facebook-import-history.csv", mime="text/csv")
        _ex3.download_button("Content gaps (CSV)",
                             export_csv(_gap_rows, ["Page missing the topic", "Story cluster",
                                                    "Example title", "Seen on page", "Posts in cluster",
                                                    "Best engagement"]),
                             file_name="facebook-content-gaps.csv", mime="text/csv")
    if _fb_imports:
        st.markdown("### Import history")
        st.dataframe(pd.DataFrame(_fb_imports)[["imported_at", "page_id", "source", "filename",
                                                "records_imported", "duplicates", "rejected", "status"]],
                     use_container_width=True, hide_index=True)
    st.markdown("### Historical Trends")
    _trend_names = facebook_page_names()
    _registered_page_ids = [p["page_id"] for p in facebook_profiles()]
    _fresh = fb_freshness(_fb_history, _registered_page_ids)
    _fresh_rows = [{"Page": _trend_names.get(pid, pid), "Page ID": pid,
                    "Status": f["status"], "Last import": f["last_import_at"],
                    "Age (days)": f["age_days"], "Snapshots": f["snapshots"],
                    "Trend analysis": "Possible" if f["trend_possible"] else "Not yet"}
                   for pid, f in _fresh.items()]
    st.markdown("**Data freshness** (Fresh ≤ 7 days · Due for update ≤ 21 days · Stale over 21 days; fewer than two imports = insufficient history)")
    st.dataframe(pd.DataFrame(_fresh_rows), use_container_width=True, hide_index=True)
    _trends = fb_page_trends(_fb_history)
    if not _fb_history:
        st.caption("No historical data yet — import a Business Suite CSV (or restore snapshots) and trends will build from the second import onwards.")
    else:
        for _pid, _trend in _trends.items():
            st.markdown(f"**{_trend_names.get(_pid, _pid)}** — {_trend['posts_total']} posts · {_trend['snapshots']} snapshots")
            if not _trend["trend_possible"]:
                st.caption(FB_INSUFFICIENT_MESSAGE)
                continue
            _series_df = pd.DataFrame(_trend["series"])[["imported_at", "posts_present", "total_engagement", "total_reach"]]
            _series_df.columns = ["Import", "Posts present", "Total engagement (cumulative at import)", "Total reach"]
            st.dataframe(_series_df, use_container_width=True, hide_index=True)
            st.caption(f"Gained between the last two imports (posts present in both): {_trend['gained_engagement_last_two']} · "
                       f"Engagement from newly-seen posts in the latest import: {_trend['new_posts_engagement_latest']} · "
                       f"Cumulative latest engagement: {_trend['cumulative_latest_engagement']} · "
                       f"Average per post: {_trend['avg_engagement_latest']} · Median: {_trend['median_engagement_latest']}")
            if _trend["best_posts"]:
                st.markdown("Best-performing posts (latest metrics)")
                st.dataframe(pd.DataFrame(_trend["best_posts"]), use_container_width=True, hide_index=True)
            if _trend["formats"]:
                st.markdown("Format performance (latest metrics)")
                st.dataframe(pd.DataFrame(_trend["formats"]), use_container_width=True, hide_index=True)
            if _trend["topics"]:
                st.markdown("Topic performance (latest metrics, shared story clustering)")
                st.dataframe(pd.DataFrame(_trend["topics"]), use_container_width=True, hide_index=True)
        _chart_data = {}
        for _pid, _trend in _trends.items():
            if _trend["trend_possible"]:
                for _row in _trend["series"]:
                    if _row["total_engagement"] is not None:
                        _chart_data.setdefault(f"Import {_row['import_id']} · {str(_row['imported_at'])[:10]}", {})[
                            _trend_names.get(_pid, _pid)] = _row["total_engagement"]
        if _chart_data:
            st.markdown("**Page engagement history** (total engagement at each import; a gap means the Page was not in that import)")
            st.line_chart(pd.DataFrame(_chart_data).T)
        _movements = fb_post_movements(_fb_history)
        _movers = biggest_movers(_movements, 10)
        if _movers:
            st.markdown("**Biggest movers** (engagement gained since each post's previous snapshot)")
            st.dataframe(pd.DataFrame([{
                "Page": _trend_names.get(m["page_id"], m["page_id"]), "Post": m["title"],
                "Previous": m["previous_engagement"], "Latest": m["latest_engagement"],
                "Change": m["delta_engagement"], "Change %": m["pct_engagement"],
            } for m in _movers]), use_container_width=True, hide_index=True)
        _declining = [m for m in _movements if m["status"] == "declining" and not m["absent_from_latest"]]
        _unchanged = [m for m in _movements if m["status"] == "unchanged"]
        st.caption(f"Declining posts (present in the latest import): {len(_declining)} · Unchanged: {len(_unchanged)} · "
                   "Posts absent from the latest export are flagged in the export below — absence is never counted as a decline.")
        for _period in ("weekly", "monthly"):
            _comparison = fb_period_comparison(_fb_history, _period)
            st.markdown(f"**{_period.capitalize()} comparison**")
            if _comparison["periods"]:
                st.dataframe(pd.DataFrame(_comparison["periods"]), use_container_width=True, hide_index=True)
            if _comparison["reliable"] and _comparison["comparison"]:
                _c = _comparison["comparison"]
                st.caption(f"Engagement gained: {_c['previous_period']} = {_c['previous_gained']} → "
                           f"{_c['current_period']} = {_c['current_gained']} (change {_c['delta']}, {_c['pct']}%). "
                           "Periods have unequal lengths by nature; gains are per-period totals, not daily rates.")
            else:
                st.caption(_comparison["note"])
        st.markdown("**Trend exports** (every row carries its Page, post and source import timestamps)")
        _tx1, _tx2 = st.columns(2)
        _tx1.download_button("Page trends (CSV)",
                             fb_trends_csv(fb_page_trend_rows(_trends, _fb_history),
                                           ["Page ID", "Posts", "Snapshots", "Cumulative engagement (latest)",
                                            "Gained between last two imports", "New-post engagement (latest import)",
                                            "Average engagement", "Median engagement", "First import", "Latest import"]),
                             file_name="facebook-page-trends.csv", mime="text/csv")
        _tx2.download_button("Post movements (CSV)",
                             fb_trends_csv(fb_movement_rows(_movements),
                                           ["Page ID", "Post ID", "Title", "Type", "Published", "First seen", "Last seen",
                                            "Previous engagement", "Latest engagement", "Change", "Change %",
                                            "Previous reach", "Latest reach", "Reach change", "Status",
                                            "Absent from latest export"]),
                             file_name="facebook-post-movements.csv", mime="text/csv")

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
    reference_block = "\n".join(refs) if refs else "No candidate video metadata available."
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
        "- **Viral score:** a heuristic for sorting candidates, not an official YouTube metric.\n"
        "- **Viral Potential Score (0–100):** a relative score using views/day, views/subscribers, and recency within this result set.\n"
        "- **Topic competition:** a low/medium/high proxy based on filtered candidate counts per keyword, not the whole YouTube market.\n"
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

# Phase 2.6d — Jobs: scheduled research via the authenticated
# repository channel (final design, 30 Dec 2026). This page WRITES
# NOTHING: jobs, enablement and executions change only through
# trigger/command files in the private repo, filed by Muse on
# Muhammad's instruction. Opening this page processes any pending
# commands and triggers (execution requires a valid trigger; the
# quota guard, duplicate prevention and the atomic claim all apply).
if research_mode == "Jobs":
    st.divider()
    st.subheader("Scheduled jobs (Phase 2.6d)")
    st.caption(
        "Jobs run only from signed trigger files in the private "
        "repository — there is no public run button, by design. "
        "Opening this page processes pending commands and triggers.")

    _job_region_codes = {"Worldwide": None, "United Kingdom": "GB",
                         "United States": "US", "Canada": "CA",
                         "Australia": "AU", "India": "IN"}

    def _job_execute(_job):
        """Run one claimed job through the existing research flows,
        mirroring the manual flows exactly (guard first, fetch, record,
        persist). Returns (run_id, quota_cost)."""
        import json as _json
        _params = _json.loads(_job["params_json"])
        _conn = research_db.connect()
        if _job["kind"] == "competitor_cycle":
            _watch = [{"channel_id": c["channel_id"],
                       "name": c.get("name", c["channel_id"])}
                      for c in _params.get("channels", [])]
            _vp = int(_params.get("videos_per_channel", 50))
            _target = _params.get("target_channel_id") or None
            _est = estimate_competitor_cost(len(_watch), _vp, bool(_target))
            _allowed, _msg = check_run_allowed(_conn, _est)
            if not _allowed:
                raise _JobQuotaRefused(_msg)
            _rdf, _profs, _tdf = run_competitor_cycle(
                api_key.strip(), _watch, target_channel_id=_target,
                videos_per_channel=_vp)
            _guard = QuotaGuard(_conn)
            _guard.record(_est)
            research_db.ensure_profile(_conn, _job["profile_key"],
                                       _job["profile_key"])
            _run_id = research_db.start_run(
                _conn, _job["profile_key"],
                {"mode": "competitor",
                 "channels": [w["channel_id"] for w in _watch],
                 "videos_per_channel": _vp,
                 "target": _target}, _est)
            for _cid, _prof in _profs.items():
                research_db.save_competitor_snapshot(_conn, _run_id,
                                                     _cid, _prof)
            _all = pd.concat([_rdf, _tdf], ignore_index=True) \
                if not _tdf.empty else _rdf
            research_db.save_competitor_videos(_conn, _run_id, _all)
            research_db.finish_run(_conn, _run_id)
            return _run_id, _est
        _keywords = list(_params.get("keywords", []))
        _days = int(_params.get("days", 7))
        _mpk = int(_params.get("max_per_keyword", 10))
        _est = estimate_run_cost(len(_keywords), _mpk)
        _allowed, _msg = check_run_allowed(_conn, _est)
        if not _allowed:
            raise _JobQuotaRefused(_msg)
        _result = fetch_research(
            api_key.strip(), _keywords, _days, _mpk,
            int(_params.get("max_subscribers", 0)),
            int(_params.get("min_views", 0)),
            _job_region_codes.get(_params.get("region", "Worldwide")),
            _params.get("language", "Any"),
            bool(_params.get("include_hidden_subscribers", False)),
            category=None)
        _guard = QuotaGuard(_conn)
        _guard.record(_est)
        research_db.ensure_profile(_conn, _job["profile_key"],
                                   _job["profile_key"])
        _run_params = dict(_params)
        _run_id = research_db.start_run(_conn, _job["profile_key"],
                                        _run_params, _est)
        research_db.save_results(_conn, _run_id, _result)
        research_db.finish_run(_conn, _run_id)
        return _run_id, _est

    _jobs_token = st.secrets.get("github_snapshots_token", "")
    if _jobs_token:
        try:
            _job_files = _make_repo_files(_jobs_token)
            _job_conn = research_db.connect()
            _cmd_results = _process_job_commands(
                _job_conn, _job_files,
                __import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc))
            _trig_results = _process_job_triggers(
                _job_conn, "research.db", _job_files,
                __import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc), _job_execute)
            for _r in _cmd_results + _trig_results:
                st.info(f"Job channel: {_r.get('job_key', '—')} — "
                        f"{_r.get('outcome', '')}")
        except Exception:
            st.warning("Job channel processing was unavailable this "
                       "visit; nothing was executed.")
    else:
        st.caption("Job channel inactive: the snapshots token is not "
                   "configured, so no commands or triggers can be read.")

    st.markdown("**Jobs**")
    try:
        _list_conn = research_db.connect()
        _all_jobs = research_db.list_jobs(_list_conn)
        if not _all_jobs:
            st.caption("No jobs defined yet. Compose a create command "
                       "below and give it to Muse in chat to file it.")
        _now_utc = __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc)
        for _j in _all_jobs:
            _next_dt, _last = _next_execution_info(_list_conn, _j, _now_utc)
            st.write(
                f"- **{_j['job_key']}** · {_j['kind']} · profile "
                f"`{_j['profile_key']}` · "
                f"{'ENABLED' if _j['enabled'] else 'disabled'} · "
                f"next: {_next_dt or 'manual only'} · "
                f"last outcome: {_last or '—'}")
        if _all_jobs:
            _hist_key = st.selectbox(
                "Execution history for",
                [j["job_key"] for j in _all_jobs])
            _hist_job = next(j for j in _all_jobs
                             if j["job_key"] == _hist_key)
            for _e in research_db.list_executions(
                    _list_conn, job_id=_hist_job["job_id"], limit=20):
                st.write(
                    f"- #{_e['execution_id']} · {_e['status']} · "
                    f"requested {_e['requested_at']} · "
                    f"source {_e['trigger_source']} · "
                    f"quota {_e['quota_cost'] if _e['quota_cost'] is not None else '—'} · "
                    f"run {_e['run_id'] if _e['run_id'] is not None else '—'}")
    except Exception:
        st.caption("Job list unavailable.")

    st.markdown("**Compose a command** — this form writes nothing. "
                "Give the command to Muse in chat; Muse files it in "
                "the private repository on your instruction, and this "
                "page applies it on the next visit.")
    import json as _json2
    import uuid as _uuid2
    from datetime import datetime as _dt2, timezone as _tz2, \
        timedelta as _td2

    def _command_doc(_doc):
        _now = _dt2.now(_tz2.utc)
        _doc["nonce"] = str(_uuid2.uuid4())
        _doc["issued_at"] = _now.isoformat(timespec="seconds")
        _doc["expires_at"] = (_now + _td2(minutes=30)).isoformat(
            timespec="seconds")
        return _json2.dumps(_doc, indent=2)

    _cmd_kind = st.selectbox("Command", ["create", "enable", "disable"])
    if _cmd_kind == "create":
        _c_key = st.text_input("Job key", "curious-standard-weekly")
        _c_kind = st.selectbox("Research mode",
                               ["standard_research", "competitor_cycle"])
        _yt_profiles = [p for p in profile_list()
                        if (p.get("platform") or "youtube") == "youtube"]
        _c_profile = st.selectbox(
            "Profile", [p["key"] for p in _yt_profiles])
        _c_keywords = st.text_area(
            "Keywords (one per line, Standard jobs)", height=120)
        _c_days = st.number_input("Lookback days", 1, 90, 7)
        _c_mpk = st.number_input("Results per keyword", 1, 50, 10)
        _c_maxsubs = st.number_input("Max subscribers (0 = no cap)",
                                     0, 100000000, 3000)
        _c_minviews = st.number_input("Minimum views", 0, 100000000,
                                      1000)
        _c_region = st.selectbox("Region",
                                 list(_job_region_codes.keys()))
        _c_language = st.selectbox("Language", ["Any", "English"])
        _c_channels = st.text_area(
            "Competitor channel IDs (one per line, Competitor jobs)",
            height=80)
        _c_cadence_type = st.selectbox("Cadence", ["weekly", "manual"])
        _c_weekday = st.selectbox(
            "Weekday (UTC)",
            ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
             "Saturday", "Sunday"])
        _c_time = st.text_input("Time (UTC, HH:MM)", "10:00")
        if st.button("Compose create command"):
            _params = {}
            if _c_kind == "standard_research":
                _params = {
                    "keywords": [x.strip() for x in
                                 _c_keywords.splitlines() if x.strip()],
                    "days": int(_c_days), "max_per_keyword": int(_c_mpk),
                    "max_subscribers": int(_c_maxsubs),
                    "min_views": int(_c_minviews), "region": _c_region,
                    "language": _c_language,
                    "include_hidden_subscribers": False}
            else:
                _params = {
                    "channels": [{"channel_id": x.strip()}
                                 for x in _c_channels.splitlines()
                                 if x.strip()],
                    "videos_per_channel": 50,
                    "target_channel_id": None}
            _cadence = {}
            if _c_cadence_type == "weekly":
                _cadence = {
                    "type": "weekly",
                    "weekday": ["Monday", "Tuesday", "Wednesday",
                                "Thursday", "Friday", "Saturday",
                                "Sunday"].index(_c_weekday),
                    "time_utc": _c_time}
            st.code(_command_doc({
                "type": "create", "job_key": _c_key, "kind": _c_kind,
                "profile_key": _c_profile, "params": _params,
                "cadence": _cadence, "created_by": "owner"}), "json")
    else:
        _e_key = st.text_input("Job key to " + _cmd_kind,
                               "curious-standard-weekly")
        if st.button(f"Compose {_cmd_kind} command"):
            st.code(_command_doc({"type": _cmd_kind,
                                  "job_key": _e_key}), "json")
