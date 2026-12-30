"""Facebook historical trend analytics (Phase 2.5b2).

Pure calculations over the per-post metric history that Phase 2.5a
already stores (db.load_fb_post_history: one record per post per
import). No schema changes, no writes, no network.

Definitions — applied consistently everywhere:

  * ENGAGEMENT = reactions + comments + shares, summed over the
    components that are present. A post whose three components are all
    missing has engagement None. Missing metrics are NEVER treated as
    zero.
  * A post's movement compares its own last two snapshot points.
    Percentage change is None when the previous value is missing or
    zero (a rise from zero is reported as an absolute gain, never as an
    invented percentage).
  * "Gained" engagement between two imports counts ONLY posts present
    in both imports. Engagement from posts first seen in the later
    import is reported separately as new-post engagement. A post absent
    from a later export is flagged absent — absence is NEVER read as a
    decline.
  * Cumulative figures (the sum of each post's latest metrics) are
    labelled cumulative and kept distinct from gained figures.
  * Period comparisons are only produced when the last two periods
    each contain at least two imports; otherwise the comparison is
    withheld and INSUFFICIENT_MESSAGE is reported instead. Unequal
    periods are never presented as equivalent.
  * Freshness thresholds: Fresh <= 7 days since last import;
    Due for update <= 21 days; Stale > 21 days. A Page with fewer than
    two imports is "Insufficient history"; with none, "No import
    history". An unknown last-import date is never called current.
"""
from datetime import datetime, timezone

import pandas as pd

from yt_research.clustering import add_cluster_columns
from yt_research.facebook_import import export_csv

INSUFFICIENT_MESSAGE = "Not enough historical data for a reliable comparison."
FRESH_DAYS = 7
DUE_DAYS = 21
ENGAGEMENT_COMPONENTS = ("reactions", "comments", "shares")
METRICS = ("reach", "impressions", "reactions", "comments", "shares", "video_views")


def engagement_of(record):
    values = [record.get(k) for k in ENGAGEMENT_COMPONENTS]
    present = [v for v in values if v is not None]
    if not present:
        return None
    return sum(present)


def _parse_dt(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def import_points(history):
    """Distinct imports in chronological order: [{import_id, imported_at}]."""
    seen = {}
    for record in history:
        seen[record["import_id"]] = record.get("imported_at")
    return [{"import_id": import_id, "imported_at": seen[import_id]}
            for import_id in sorted(seen)]


def post_series(history):
    """{post_id: [records sorted by import_id]}."""
    series = {}
    for record in history:
        series.setdefault(record["post_id"], []).append(record)
    for points in series.values():
        points.sort(key=lambda r: r["import_id"])
    return series


def _pct(previous, latest):
    if previous is None or latest is None or previous == 0:
        return None
    return round((latest - previous) / previous * 100.0, 1)


def _delta(previous, latest):
    if previous is None or latest is None:
        return None
    return latest - previous


def post_movements(history):
    """Per-post movement between its own last two snapshot points."""
    points = import_points(history)
    latest_import_id = points[-1]["import_id"] if points else None
    movements = []
    for post_id, series in post_series(history).items():
        latest = series[-1]
        previous = series[-2] if len(series) >= 2 else None
        latest_eng = engagement_of(latest)
        previous_eng = engagement_of(previous) if previous else None
        delta_eng = _delta(previous_eng, latest_eng) if previous else None
        absent = latest["import_id"] != latest_import_id
        if previous is None:
            status = "new" if not absent else "single_snapshot"
        elif delta_eng is None:
            status = "insufficient_metrics"
        elif delta_eng > 0:
            status = "growing"
        elif delta_eng < 0:
            status = "declining"
        else:
            status = "unchanged"
        movements.append({
            "post_id": post_id,
            "page_id": latest["page_id"],
            "title": latest.get("title"),
            "post_type": latest.get("post_type"),
            "published": latest.get("created_time"),
            "first_seen": series[0].get("imported_at"),
            "last_seen": latest.get("imported_at"),
            "snapshots": len(series),
            "absent_from_latest": absent,
            "previous_engagement": previous_eng,
            "latest_engagement": latest_eng,
            "delta_engagement": delta_eng,
            "pct_engagement": _pct(previous_eng, latest_eng) if previous else None,
            "previous_reach": previous.get("reach") if previous else None,
            "latest_reach": latest.get("reach"),
            "delta_reach": _delta(previous.get("reach"), latest.get("reach")) if previous else None,
            "status": status,
        })
    movements.sort(key=lambda m: (m["delta_engagement"] is None,
                                  -(m["delta_engagement"] or 0)))
    return movements


def biggest_movers(movements, count=10):
    return [m for m in movements
            if m["delta_engagement"] is not None and m["delta_engagement"] > 0][:count]


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return None
    if n % 2:
        return ordered[n // 2]
    return (ordered[n // 2 - 1] + ordered[n // 2]) / 2


def _latest_points(history, page_id):
    return [series[-1] for series in post_series(
        [r for r in history if r["page_id"] == page_id]).values()]


def _topic_performance(latest_points):
    """Story-cluster performance over the latest points, reusing the
    shared clustering read-only. Needs at least 3 posts to mean anything."""
    if len(latest_points) < 3:
        return []
    frame = pd.DataFrame([{
        "Title": p.get("title") or "",
        "Engagement": engagement_of(p),
        "Post ID": p["post_id"],
    } for p in latest_points])
    clustered = add_cluster_columns(frame)
    topics = {}
    for _, row in clustered.iterrows():
        bucket = topics.setdefault(row["Story cluster"], {
            "cluster": row["Story cluster"], "posts": 0,
            "total_engagement": 0, "representative": None, "_best": -1})
        bucket["posts"] += 1
        eng = row["Engagement"]
        if eng is not None:
            bucket["total_engagement"] += eng
            if eng > bucket["_best"]:
                bucket["_best"] = eng
                bucket["representative"] = row["Title"]
    result = [{k: v for k, v in b.items() if k != "_best"} for b in topics.values()]
    result.sort(key=lambda t: -t["total_engagement"])
    return result[:10]


def page_trends(history):
    """Per-Page historical analytics. Returns {page_id: {...}}."""
    pages = {}
    points = import_points(history)
    for page_id in sorted({r["page_id"] for r in history}):
        page_history = [r for r in history if r["page_id"] == page_id]
        page_import_ids = sorted({r["import_id"] for r in page_history})
        import_time = {p["import_id"]: p["imported_at"] for p in points}
        series_rows = []
        for import_id in page_import_ids:
            present = [r for r in page_history if r["import_id"] == import_id]
            engagements = [engagement_of(r) for r in present]
            series_rows.append({
                "import_id": import_id,
                "imported_at": import_time.get(import_id),
                "posts_present": len(present),
                "total_engagement": sum(e for e in engagements if e is not None) if any(e is not None for e in engagements) else None,
                "total_reach": sum(r["reach"] for r in present if r.get("reach") is not None) if any(r.get("reach") is not None for r in present) else None,
            })
        latest_points = _latest_points(history, page_id)
        latest_engagements = [engagement_of(p) for p in latest_points]
        known = [e for e in latest_engagements if e is not None]
        gained = None
        new_posts_engagement = None
        if len(page_import_ids) >= 2:
            prev_id, last_id = page_import_ids[-2], page_import_ids[-1]
            prev_map = {r["post_id"]: engagement_of(r) for r in page_history if r["import_id"] == prev_id}
            last_map = {r["post_id"]: engagement_of(r) for r in page_history if r["import_id"] == last_id}
            both = [pid for pid in last_map if pid in prev_map
                    and last_map[pid] is not None and prev_map[pid] is not None]
            if both:
                gained = sum(last_map[pid] - prev_map[pid] for pid in both)
            new_only = [pid for pid in last_map if pid not in prev_map and last_map[pid] is not None]
            if new_only:
                new_posts_engagement = sum(last_map[pid] for pid in new_only)
        formats = {}
        for point in latest_points:
            bucket = formats.setdefault(point.get("post_type") or "Unknown",
                                        {"post_type": point.get("post_type") or "Unknown",
                                         "posts": 0, "_eng": []})
            bucket["posts"] += 1
            eng = engagement_of(point)
            if eng is not None:
                bucket["_eng"].append(eng)
        format_rows = []
        for bucket in formats.values():
            values = bucket.pop("_eng")
            format_rows.append({**bucket,
                                "avg_engagement": round(sum(values) / len(values), 1) if values else None,
                                "median_engagement": _median(values),
                                "total_engagement": sum(values) if values else None})
        format_rows.sort(key=lambda f: -(f["total_engagement"] or 0))
        months = {}
        for point in latest_points:
            created = str(point.get("created_time") or "")
            month = created[:7] if len(created) >= 7 and created[4] == "-" else "Unknown"
            months[month] = months.get(month, 0) + 1
        best = sorted((p for p in latest_points if engagement_of(p) is not None),
                      key=lambda p: -engagement_of(p))[:5]
        pages[page_id] = {
            "page_id": page_id,
            "posts_total": len(latest_points),
            "snapshots": len(page_import_ids),
            "trend_possible": len(page_import_ids) >= 2,
            "series": series_rows,
            "gained_engagement_last_two": gained,
            "new_posts_engagement_latest": new_posts_engagement,
            "cumulative_latest_engagement": sum(known) if known else None,
            "avg_engagement_latest": round(sum(known) / len(known), 1) if known else None,
            "median_engagement_latest": _median(known),
            "best_posts": [{"post_id": p["post_id"], "title": p.get("title"),
                            "engagement": engagement_of(p)} for p in best],
            "formats": format_rows,
            "topics": _topic_performance(latest_points),
            "posting_frequency": [{"month": m, "posts": months[m]} for m in sorted(months)],
        }
    return pages


def _period_key(imported_at, period):
    parsed = _parse_dt(imported_at)
    if parsed is None:
        return None
    if period == "weekly":
        iso = parsed.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    return f"{parsed.year}-{parsed.month:02d}"


def period_comparison(history, period="monthly"):
    """Engagement gained per calendar period (ISO week or month),
    with a like-for-like comparison of the last two periods ONLY when
    both contain at least two imports. Otherwise the comparison is
    withheld and INSUFFICIENT_MESSAGE is reported."""
    if period not in ("weekly", "monthly"):
        raise ValueError("period must be 'weekly' or 'monthly'")
    points = import_points(history)
    key_of = {p["import_id"]: _period_key(p["imported_at"], period) for p in points}
    period_keys = []
    for p in points:
        key = key_of[p["import_id"]]
        if key and key not in period_keys:
            period_keys.append(key)
    series = post_series(history)
    rows = []
    for key in period_keys:
        import_ids = [i for i, k in key_of.items() if k == key]
        times = [_parse_dt(next(p["imported_at"] for p in points if p["import_id"] == i))
                 for i in import_ids]
        gained = 0
        gained_any = False
        new_posts_engagement = 0
        posts_seen = set()
        for post_id, post_points in series.items():
            in_period = [pt for pt in post_points if pt["import_id"] in import_ids]
            if not in_period:
                continue
            posts_seen.add(post_id)
            end_eng = engagement_of(in_period[-1])
            before = [pt for pt in post_points if pt["import_id"] < min(import_ids)]
            if before:
                base_eng = engagement_of(before[-1])
            else:
                # First seen inside this period: its first-sighting
                # engagement is new-post engagement, and only growth
                # after that first sighting counts as gained here.
                first_eng = engagement_of(in_period[0])
                if first_eng is not None:
                    new_posts_engagement += first_eng
                base_eng = first_eng
            if end_eng is not None and base_eng is not None:
                gained += end_eng - base_eng
                gained_any = True
        valid_times = [t for t in times if t is not None]
        rows.append({
            "period": key,
            "imports": len(import_ids),
            "posts_seen": len(posts_seen),
            "engagement_gained": gained if gained_any else None,
            "new_posts_engagement": new_posts_engagement,
            "span_days": (max(valid_times) - min(valid_times)).days if len(valid_times) >= 2 else 0,
        })
    comparison = None
    reliable = False
    note = INSUFFICIENT_MESSAGE
    if len(rows) >= 2:
        previous, current = rows[-2], rows[-1]
        if (previous["imports"] >= 2 and current["imports"] >= 2
                and previous["engagement_gained"] is not None
                and current["engagement_gained"] is not None):
            reliable = True
            note = ""
            comparison = {
                "previous_period": previous["period"],
                "current_period": current["period"],
                "previous_gained": previous["engagement_gained"],
                "current_gained": current["engagement_gained"],
                "delta": current["engagement_gained"] - previous["engagement_gained"],
                "pct": _pct(previous["engagement_gained"], current["engagement_gained"]),
            }
    return {"period": period, "periods": rows, "comparison": comparison,
            "reliable": reliable, "note": note}


def freshness(history, page_ids, now=None):
    """Per-Page data freshness. `page_ids` = every registered Page
    (including never-imported ones). `now` is injectable for tests."""
    now = now or datetime.now(timezone.utc)
    points = import_points(history)
    import_time = {p["import_id"]: _parse_dt(p["imported_at"]) for p in points}
    result = {}
    for page_id in page_ids:
        page_import_ids = sorted({r["import_id"] for r in history if r["page_id"] == page_id})
        last_time = import_time.get(page_import_ids[-1]) if page_import_ids else None
        age_days = (now - last_time).days if last_time is not None else None
        if not page_import_ids:
            status = "No import history"
        elif len(page_import_ids) < 2:
            status = "Insufficient history"
        elif last_time is None:
            status = "Insufficient history"  # date unknown — never call it current
        elif age_days <= FRESH_DAYS:
            status = "Fresh"
        elif age_days <= DUE_DAYS:
            status = "Due for update"
        else:
            status = "Stale"
        result[page_id] = {
            "page_id": page_id,
            "last_import_at": points and next(
                (p["imported_at"] for p in points if p["import_id"] == page_import_ids[-1]), None)
                if page_import_ids else None,
            "age_days": age_days,
            "snapshots": len(page_import_ids),
            "trend_possible": len(page_import_ids) >= 2,
            "status": status,
        }
    return result


PAGE_TREND_COLUMNS = ["Page ID", "Posts", "Snapshots", "Cumulative engagement (latest)",
                      "Gained between last two imports", "New-post engagement (latest import)",
                      "Average engagement", "Median engagement", "First import", "Latest import"]
MOVEMENT_COLUMNS = ["Page ID", "Post ID", "Title", "Type", "Published", "First seen", "Last seen",
                    "Previous engagement", "Latest engagement", "Change", "Change %",
                    "Previous reach", "Latest reach", "Reach change", "Status", "Absent from latest export"]


def page_trend_rows(trends, history):
    points = import_points(history)
    times = [p["imported_at"] for p in points]
    rows = []
    for page_id, trend in trends.items():
        rows.append({
            "Page ID": page_id,
            "Posts": trend["posts_total"],
            "Snapshots": trend["snapshots"],
            "Cumulative engagement (latest)": trend["cumulative_latest_engagement"],
            "Gained between last two imports": trend["gained_engagement_last_two"],
            "New-post engagement (latest import)": trend["new_posts_engagement_latest"],
            "Average engagement": trend["avg_engagement_latest"],
            "Median engagement": trend["median_engagement_latest"],
            "First import": times[0] if times else None,
            "Latest import": times[-1] if times else None,
        })
    return rows


def movement_rows(movements):
    return [{
        "Page ID": m["page_id"],
        "Post ID": m["post_id"],
        "Title": m["title"],
        "Type": m["post_type"],
        "Published": m["published"],
        "First seen": m["first_seen"],
        "Last seen": m["last_seen"],
        "Previous engagement": m["previous_engagement"],
        "Latest engagement": m["latest_engagement"],
        "Change": m["delta_engagement"],
        "Change %": m["pct_engagement"],
        "Previous reach": m["previous_reach"],
        "Latest reach": m["latest_reach"],
        "Reach change": m["delta_reach"],
        "Status": m["status"],
        "Absent from latest export": "yes" if m["absent_from_latest"] else "no",
    } for m in movements]


def trends_csv(rows, columns):
    return export_csv(rows, columns)
