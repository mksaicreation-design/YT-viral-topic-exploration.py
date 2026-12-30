"""Phase 2.4 — Competitor & Trend Research (approved 30 Dec 2026).

A competitor cycle reads a per-profile watchlist of channels with the
CHEAP API operations only — channels.list (batched), playlistItems.list
(uploads playlists) and videos.list (batched). No search.list in the
core flow; search-based discovery stays disabled by default.

Design rules (from the approved proposal):
  * The whole cycle's cost is estimated and guard-cleared before the
    first API request (the app handler does this with
    estimate_competitor_cost + the existing fail-closed guard).
  * Duplicate avoidance: channel IDs are batched into single calls;
    each channel's uploads and videos are fetched once per cycle.
  * Competitor videos are scored ONCE on the combined competitor set
    with the ORIGINAL formulas (yt_research.scoring, untouched).
  * Provenance: every video row carries its Channel and Channel ID;
    watchlist entries carry their discovery source; snapshots are
    dated. Trends are computed only between two real snapshots.
  * The target (our own) channel is benchmarked through the identical
    flow, batched into the same channels.list call.
"""
import math
from datetime import datetime, timezone

import pandas as pd

from .api import CHANNELS_URL, PLAYLISTS_URL, VIDEOS_URL, api_get
from .clustering import add_cluster_columns
from .duration import classify_format, parse_duration_seconds
from .scoring import score_results, viral_score

PAGE_SIZE = 50


def _pages(count):
    return max(1, math.ceil(int(count) / PAGE_SIZE))


def estimate_competitor_cost(num_channels, videos_per_channel, include_target=True):
    """Whole-cycle worst-case units, computed before any request.

    channels.list is batched across ALL channels (watchlist + target),
    so N channels cost ceil(N/50) calls, not N calls.
    """
    total_channels = int(num_channels) + (1 if include_target else 0)
    if total_channels <= 0:
        return 0
    channels_calls = _pages(total_channels)
    per_channel = _pages(videos_per_channel) * 2  # playlist pages + video batches
    return channels_calls + total_channels * per_channel


# --- Collection ---------------------------------------------------------------

def fetch_channel_profiles(api_key, channel_ids):
    """One batched channels.list call per 50 IDs.

    Returns {channel_id: {name, subscribers (None if hidden), total_views,
    video_count, uploads_playlist}}.
    """
    profiles = {}
    ids = list(channel_ids)
    for start in range(0, len(ids), PAGE_SIZE):
        batch = ids[start:start + PAGE_SIZE]
        data = api_get(CHANNELS_URL, {
            "part": "snippet,statistics,contentDetails",
            "id": ",".join(batch), "key": api_key,
        })
        for item in data.get("items", []):
            stats = item.get("statistics", {})
            subs = stats.get("subscriberCount")
            profiles[item["id"]] = {
                "name": item.get("snippet", {}).get("title", ""),
                "subscribers": int(subs) if subs is not None and not stats.get("hiddenSubscriberCount") else None,
                "total_views": int(stats.get("viewCount", 0)),
                "video_count": int(stats.get("videoCount", 0)),
                "uploads_playlist": item.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads"),
            }
    return profiles


def resolve_handle(api_key, handle):
    """Resolve an @handle to (channel_id, channel_name). Costs 1 unit."""
    data = api_get(CHANNELS_URL, {
        "part": "snippet", "forHandle": handle, "key": api_key,
    })
    items = data.get("items", [])
    if not items:
        raise RuntimeError(f"No channel found for handle {handle}")
    return items[0]["id"], items[0].get("snippet", {}).get("title", "")


def fetch_recent_upload_ids(api_key, uploads_playlist_id, limit):
    """Video IDs from a channel's uploads playlist, newest first."""
    video_ids = []
    page_token = None
    while len(video_ids) < int(limit):
        params = {
            "part": "contentDetails", "playlistId": uploads_playlist_id,
            "maxResults": PAGE_SIZE, "key": api_key,
        }
        if page_token:
            params["pageToken"] = page_token
        data = api_get(PLAYLISTS_URL, params)
        for item in data.get("items", []):
            video_ids.append(item["contentDetails"]["videoId"])
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return video_ids[:int(limit)]


def fetch_video_rows(api_key, video_ids, channel_id, channel_name, subscribers, category=None):
    """Batched videos.list -> rows in the standard research row shape,
    with Channel ID provenance added. Subscribers are the channel's."""
    rows = []
    meta = []
    now = datetime.now(timezone.utc)
    for start in range(0, len(video_ids), PAGE_SIZE):
        batch = video_ids[start:start + PAGE_SIZE]
        if not batch:
            continue
        data = api_get(VIDEOS_URL, {
            "part": "snippet,statistics,contentDetails",
            "id": ",".join(batch), "key": api_key,
        })
        for item in data.get("items", []):
            snippet = item.get("snippet", {})
            stats = item.get("statistics", {})
            published = snippet.get("publishedAt", "")
            try:
                published_dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
                age_days = max((now - published_dt).total_seconds() / 86400, 0.01)
                published_label = published_dt.strftime("%Y-%m-%d %H:%M UTC")
            except (ValueError, AttributeError):
                age_days, published_label = 0.01, published
            views = int(stats.get("viewCount", 0))
            views_per_day = views / age_days
            ratio = (views / subscribers) if subscribers else None
            duration_seconds = parse_duration_seconds(item.get("contentDetails", {}).get("duration"))
            rows.append({
                "Title": snippet.get("title", ""), "Channel": channel_name,
                "Channel ID": channel_id, "Published": published_label,
                "Age (days)": age_days, "Views": views,
                "Views/day": views_per_day, "Subscribers": subscribers,
                "Views/subscribers": ratio,
                "Viral score": viral_score(views_per_day, ratio),
                "Category": category or "", "Keyword": "",
                "URL": f"https://www.youtube.com/watch?v={item['id']}",
                "Description": snippet.get("description", "")[:300],
                "Thumbnail": snippet.get("thumbnails", {}).get("medium", {}).get("url", ""),
                "Video ID": item["id"], "Duration (seconds)": duration_seconds,
                "Format": classify_format(duration_seconds),
            })
            meta.append({
                "video_id": item["id"], "channel_id": channel_id,
                "channel_title": channel_name,
                "title": snippet.get("title", ""),
                "description_snippet": snippet.get("description", "")[:300],
                "published_at": published,
                "thumbnail_url": snippet.get("thumbnails", {}).get("medium", {}).get("url", ""),
                "duration_seconds": duration_seconds, "width": None,
                "height": None, "format_class": classify_format(duration_seconds),
            })
    return rows, meta


def run_competitor_cycle(api_key, watchlist, target_channel_id=None,
                         videos_per_channel=50, category=None):
    """Execute one competitor cycle (the caller has already guard-cleared
    the estimate). `watchlist`: [{channel_id, name}]. Returns
    (results_df, profiles, target_df) — competitor videos scored once on
    the combined set; the target's rows are scored within the same frame
    for comparability and separated by the Origin column.
    """
    all_ids = [w["channel_id"] for w in watchlist]
    if target_channel_id and target_channel_id not in all_ids:
        all_ids.append(target_channel_id)
    profiles = fetch_channel_profiles(api_key, all_ids)

    competitor_rows, target_rows, meta = [], [], []
    for channel_id in all_ids:
        profile = profiles.get(channel_id)
        if not profile or not profile.get("uploads_playlist"):
            continue
        video_ids = fetch_recent_upload_ids(
            api_key, profile["uploads_playlist"], videos_per_channel)
        rows, m = fetch_video_rows(
            api_key, video_ids, channel_id, profile["name"],
            profile["subscribers"], category=category)
        is_target = channel_id == target_channel_id
        for row in rows:
            row["Origin"] = "target" if is_target else "competitor"
        (target_rows if is_target else competitor_rows).extend(rows)
        meta.extend(m)

    combined = pd.DataFrame(competitor_rows + target_rows)
    if combined.empty:
        return combined, profiles, combined
    scored = score_results(combined)
    scored.attrs["video_meta"] = meta
    competitor_df = scored[scored["Origin"] == "competitor"].reset_index(drop=True)
    target_df = scored[scored["Origin"] == "target"].reset_index(drop=True)
    competitor_df.attrs["video_meta"] = [m for m in meta if m["channel_id"] != target_channel_id]
    return competitor_df, profiles, target_df


# --- Analysis (pure functions over collected data) -----------------------------

def channel_summary(videos_df, profiles):
    """Per-channel cadence and performance medians for one cycle."""
    summaries = []
    if videos_df is None or videos_df.empty:
        return summaries
    for channel_id, group in videos_df.groupby("Channel ID"):
        profile = profiles.get(channel_id, {})
        ages = group["Age (days)"]
        span_days = float(ages.max() - ages.min()) if len(group) > 1 else 0.0
        uploads_per_week = round(len(group) * 7 / max(span_days, 1), 2)
        ratios = group["Views/subscribers"].dropna()
        summaries.append({
            "Channel": profile.get("name", group["Channel"].iloc[0]),
            "Channel ID": channel_id,
            "Subscribers": profile.get("subscribers"),
            "Total views (channel)": profile.get("total_views"),
            "Videos analysed": len(group),
            "Uploads/week": uploads_per_week,
            "Median views/day": round(float(group["Views/day"].median()), 1),
            "Median views/subscribers": round(float(ratios.median()), 2) if not ratios.empty else None,
            "Best video": group.loc[group["Views/day"].idxmax(), "Title"],
            "Best video URL": group.loc[group["Views/day"].idxmax(), "URL"],
        })
    return summaries


def gap_topics(competitor_df, target_df, top_n=10):
    """Story clusters present in competitor output but ABSENT from the
    target channel's recent uploads — the content gaps. Clusters are
    computed on the combined set so 'same story' means the same cluster.
    """
    if competitor_df is None or competitor_df.empty:
        return []
    frames = [competitor_df.assign(Origin="competitor")]
    if target_df is not None and not target_df.empty:
        frames.append(target_df.assign(Origin="target"))
    combined = add_cluster_columns(pd.concat(frames, ignore_index=True))
    gaps = []
    for cluster_label, group in combined.groupby("Story cluster"):
        comp = group[group["Origin"] == "competitor"]
        if comp.empty or (group["Origin"] == "target").any():
            continue
        best = comp.loc[comp["Viral Potential Score"].idxmax()]
        gaps.append({
            "Story cluster": cluster_label,
            "Example title": best["Title"],
            "Example URL": best["URL"],
            "Channel": best["Channel"],
            "Competitor videos": len(comp),
            "Cluster size": int(group["Cluster size"].iloc[0]),
            "Best Viral Potential": int(best["Viral Potential Score"]),
            "Median views/day": round(float(comp["Views/day"].median()), 1),
        })
    return sorted(gaps, key=lambda g: -g["Best Viral Potential"])[:top_n]


def compare_snapshots(current, previous):
    """Deltas between two dated channel snapshots. `previous=None` means
    this is the baseline cycle: has_history is False and NO trend may be
    claimed — the report must say historical data is missing.
    """
    if not previous:
        return {"has_history": False, "deltas": []}
    prev_by_id = {s["channel_id"]: s for s in previous}
    deltas = []
    for snap in current:
        old = prev_by_id.get(snap["channel_id"])
        if not old:
            continue
        deltas.append({
            "channel_id": snap["channel_id"],
            "subscribers_delta": _delta(snap.get("subscribers"), old.get("subscribers")),
            "total_views_delta": _delta(snap.get("total_views"), old.get("total_views")),
            "video_count_delta": _delta(snap.get("video_count"), old.get("video_count")),
        })
    return {"has_history": True, "deltas": deltas}


def _delta(new, old):
    if new is None or old is None:
        return None
    return new - old


# --- CSV exports -----------------------------------------------------------------

def to_csv_text(rows, columns):
    if not rows:
        return ",".join(columns) + "\n"
    return pd.DataFrame(rows)[columns].to_csv(index=False)
