"""Research pipeline: search -> enrich -> score.

fetch_research is the original app.py function, moved in Phase A with only
the approved additive changes:
  * the per-row and result-set scoring now call yt_research.scoring
    (identical formulas — see tests/test_scoring_parity.py);
  * each video's already-fetched contentDetails.duration is parsed into
    "Duration (seconds)" plus a "Format" classification (yt_research.duration,
    corrected 180-second rule with aspect handling);
  * the UI-global category is now an explicit parameter;
  * raw per-video metadata is attached as df.attrs["video_meta"] so the app
    can persist results to SQLite (yt_research.db) without changing the
    DataFrame the UI displays.
Everything else — requests, filters, progress display, columns — is the
original behaviour.
"""
from datetime import datetime, timedelta, timezone

import pandas as pd
import streamlit as st

from .api import CHANNELS_URL, SEARCH_URL, VIDEOS_URL, api_get, chunks
from .duration import classify_format, parse_duration_seconds
from .scoring import score_results
from .scoring import viral_score as scoring_viral_score


def fetch_research(api_key, keywords, days, max_per_keyword, max_subscribers, min_views, region_code, language, include_hidden_subscribers, category=None, apply_scoring=True):
    published_after = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds").replace("+00:00", "Z")
    raw_videos = {}
    progress = st.progress(0, text="Preparing searches…")
    status = st.empty()
    total = max(len(keywords), 1)

    for idx, keyword in enumerate(keywords, start=1):
        status.write(f"Searching {idx}/{total}: **{keyword}**")
        params = {
            "part": "snippet", "q": keyword, "type": "video", "order": "viewCount",
            "publishedAfter": published_after, "maxResults": max_per_keyword, "key": api_key,
        }
        if region_code:
            params["regionCode"] = region_code
        if language == "English":
            params["relevanceLanguage"] = "en"
        data = api_get(SEARCH_URL, params)
        for item in data.get("items", []):
            vid = item.get("id", {}).get("videoId")
            snippet = item.get("snippet", {})
            if vid and vid not in raw_videos:
                raw_videos[vid] = {
                    "video_id": vid, "title": snippet.get("title", ""),
                    "description": snippet.get("description", "")[:300],
                    "channel_id": snippet.get("channelId", ""),
                    "channel_title": snippet.get("channelTitle", ""),
                    "published_at": snippet.get("publishedAt", ""),
                    "keyword": keyword,
                    "thumbnail": snippet.get("thumbnails", {}).get("medium", {}).get("url", ""),
                }
        progress.progress(idx / total, text=f"Completed {idx}/{total} keyword searches")

    progress.empty()
    status.empty()
    if not raw_videos:
        return pd.DataFrame()

    videos = list(raw_videos.values())
    video_stats = {}
    for group in chunks([v["video_id"] for v in videos], 50):
        data = api_get(VIDEOS_URL, {"part": "statistics,contentDetails,snippet", "id": ",".join(group), "key": api_key})
        for item in data.get("items", []):
            video_stats[item["id"]] = item

    channel_ids = list(dict.fromkeys(v["channel_id"] for v in videos if v["channel_id"]))
    channel_stats = {}
    for group in chunks(channel_ids, 50):
        data = api_get(CHANNELS_URL, {"part": "statistics,snippet", "id": ",".join(group), "key": api_key})
        for item in data.get("items", []):
            channel_stats[item["id"]] = item

    now = datetime.now(timezone.utc)
    rows = []
    video_meta = []
    for v in videos:
        vs = video_stats.get(v["video_id"], {})
        cs = channel_stats.get(v["channel_id"], {})
        stats = vs.get("statistics", {})
        cstats = cs.get("statistics", {})
        views = int(stats.get("viewCount", 0) or 0)
        hidden = cstats.get("hiddenSubscriberCount") is True
        subscribers = None if hidden or "subscriberCount" not in cstats else int(cstats.get("subscriberCount", 0) or 0)
        try:
            pub_dt = datetime.fromisoformat(v["published_at"].replace("Z", "+00:00"))
            age_days = max((now - pub_dt).total_seconds() / 86400, 1 / 24)
        except (ValueError, TypeError):
            pub_dt, age_days = None, float(days)
        views_per_day = views / age_days
        ratio = (views / subscribers) if subscribers and subscribers > 0 else None
        viral_score = scoring_viral_score(views_per_day, ratio)
        duration_seconds = parse_duration_seconds(
            vs.get("contentDetails", {}).get("duration"))
        # The Data API returns no width/height: aspect stays None, so videos
        # of 180s or under classify as "unknown" (see duration.py).
        format_class = classify_format(duration_seconds)
        video_meta.append({
            "video_id": v["video_id"], "channel_id": v["channel_id"],
            "channel_title": v["channel_title"], "title": v["title"],
            "description_snippet": v["description"],
            "published_at": v["published_at"], "thumbnail_url": v["thumbnail"],
            "duration_seconds": duration_seconds, "width": None, "height": None,
            "format_class": format_class,
        })
        rows.append({
            "Title": v["title"], "Channel": v["channel_title"],
            "Published": pub_dt.strftime("%Y-%m-%d %H:%M UTC") if pub_dt else v["published_at"],
            "Age (days)": round(age_days, 2), "Views": views,
            "Views/day": round(views_per_day, 1), "Subscribers": subscribers,
            "Views/subscribers": round(ratio, 2) if ratio is not None else None,
            "Viral score": viral_score, "Category": category if category is not None else "",
            "Keyword": v["keyword"], "URL": f"https://www.youtube.com/watch?v={v['video_id']}",
            "Description": v["description"], "Thumbnail": v["thumbnail"], "Video ID": v["video_id"],
            "Duration (seconds)": duration_seconds, "Format": format_class,
        })
    df = pd.DataFrame(rows).drop_duplicates(subset=["Video ID"])
    if max_subscribers > 0:
        # Hidden subscriber counts cannot be verified against a numeric limit.
        df = df[df["Subscribers"].notna() & (df["Subscribers"] < max_subscribers)]
    elif not include_hidden_subscribers:
        # With no numeric limit, the user can still choose to exclude hidden counts.
        df = df[df["Subscribers"].notna()]
    df = df[df["Views"] >= min_views].copy()
    if df.empty:
        return df

    # News Lane (additive): with apply_scoring=False the caller merges
    # several regional passes and scores the combined set once, so the
    # original formulas run on the full cycle rather than per pass.
    if apply_scoring:
        df = score_results(df)
    df.attrs["video_meta"] = video_meta
    return df

