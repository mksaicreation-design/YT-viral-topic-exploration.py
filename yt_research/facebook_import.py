"""Phase 2.5a — Facebook CSV / Manual Import (approved 30 Dec 2026).

Manual import ONLY: this module parses Facebook Business Suite CSV
exports of Muhammad's own managed Pages. It makes NO network calls,
uses NO tokens and NO Graph API. Design rules:

  * Imported CSVs are untrusted: size/row caps, tolerant decoding,
    per-row validation, and exports are formula-injection sanitised.
  * Column names vary between exports: fields are mapped through an
    alias table, unmapped/missing fields are REPORTED, never guessed.
  * Missing metrics stay missing (None) — never converted to zero.
  * Posts without a source ID get a deterministic synthetic ID so
    duplicate detection still works across re-imports.
  * Durable storage = snapshot FILES (normalised posts.csv + a hashed
    manifest). Original CSVs are never stored (data minimisation);
    snapshots target the PRIVATE facebook-automation-system repo.
"""
import hashlib
import io
import json
import os
from datetime import datetime, timezone

import pandas as pd

from .clustering import add_cluster_columns

MAX_BYTES = 10 * 1024 * 1024          # 10 MB upload cap
MAX_ROWS = 50_000                     # row cap per import file
SNAPSHOT_SCHEMA = 1

CANONICAL_COLUMNS = [
    "post_id", "page_id", "page_name", "title", "created_time", "post_type",
    "permalink", "reach", "impressions", "reactions", "comments", "shares",
    "video_views",
]
METRIC_COLUMNS = ["reach", "impressions", "reactions", "comments", "shares", "video_views"]

# canonical field -> accepted export headers (matched case-insensitively)
COLUMN_ALIASES = {
    "post_id": ["post id", "post_id", "id", "postid"],
    "page_id": ["page id", "page_id", "account id"],
    "page_name": ["page name", "page_name", "account name", "page"],
    "title": ["title", "post message", "message", "caption", "description", "post text", "text"],
    "created_time": ["publish time", "published time", "creation time", "created time",
                     "created_time", "date", "published", "post date", "time"],
    "post_type": ["post type", "post_type", "type", "format", "media type"],
    "permalink": ["permalink", "url", "link", "post url", "permalink url"],
    "reach": ["reach", "post reach", "reach (post)"],
    "impressions": ["impressions", "post impressions", "impressions (post)"],
    "reactions": ["reactions", "likes and reactions", "post reactions", "likes", "reactions (post)"],
    "comments": ["comments", "post comments", "comments (post)"],
    "shares": ["shares", "post shares", "shares (post)"],
    "video_views": ["video views", "views", "post video views", "3-second video views", "video_views"],
}


def _norm_header(header):
    return " ".join(str(header).strip().lower().split())


def map_columns(headers):
    """Return (mapping {canonical: actual header}, unmapped headers).
    The first matching alias wins; each header is used at most once."""
    normalised = {_norm_header(h): h for h in headers}
    mapping, used = {}, set()
    for canonical, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            hit = normalised.get(alias)
            if hit is not None and hit not in used:
                mapping[canonical] = hit
                used.add(hit)
                break
    unmapped = [h for h in headers if h not in used]
    return mapping, unmapped


def _synthetic_id(page_id, created_iso, title):
    digest = hashlib.sha1(f"{page_id}|{created_iso}|{(title or '')[:80]}".encode("utf-8")).hexdigest()
    return f"syn-{digest[:20]}"


def _clean_number(value):
    """Coerce to a non-negative int; missing/invalid -> None (never 0)."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if pd.isna(number) or number < 0:
        return None
    return int(number)


def parse_facebook_csv(data, page_id, filename="upload.csv"):
    """Parse one Business Suite CSV export. Returns a result dict:
    {ok, error, records, imported, rejected, warnings, mapping}.
    `page_id` is the Page selected in the manager; a Page ID column in
    the file overrides it per record (multi-Page files are supported)."""
    result = {"ok": False, "error": None, "records": [], "imported": 0,
              "rejected": 0, "warnings": [], "mapping": {}}
    if data is None or len(data) == 0:
        result["error"] = "The uploaded file is empty."
        return result
    if len(data) > MAX_BYTES:
        result["error"] = f"The file is larger than the {MAX_BYTES // (1024 * 1024)} MB import limit."
        return result
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
        result["warnings"].append("File was not UTF-8; decoded as Latin-1 — check special characters.")
    try:
        frame = pd.read_csv(io.StringIO(text), dtype=str)
    except Exception:
        result["error"] = "The file could not be read as a CSV. Check it is a genuine Business Suite export."
        return result
    if frame.empty or len(frame.columns) == 0:
        result["error"] = "The CSV contains no data rows."
        return result
    if len(frame) > MAX_ROWS:
        result["error"] = f"The file has {len(frame):,} rows, above the {MAX_ROWS:,}-row import limit. Split the export and import in parts."
        return result

    mapping, unmapped = map_columns(list(frame.columns))
    result["mapping"] = mapping
    if "created_time" not in mapping:
        result["error"] = ("No publication-date column was recognised "
                           f"(looked for: {', '.join(COLUMN_ALIASES['created_time'])}). "
                           "The import was stopped so no dates are guessed.")
        return result
    if "post_id" not in mapping and "title" not in mapping:
        result["error"] = "Neither a post ID nor a post text column was recognised; there is nothing identifiable to import."
        return result
    missing_metrics = [m for m in METRIC_COLUMNS if m not in mapping]
    if missing_metrics:
        result["warnings"].append(
            "Metrics not present in this export (kept as missing, not zero): " + ", ".join(missing_metrics) + ".")
    if unmapped:
        result["warnings"].append("Columns ignored (not recognised): " + ", ".join(str(u) for u in unmapped) + ".")

    dates = pd.to_datetime(frame[mapping["created_time"]], errors="coerce", utc=True)

    def cell(row, canonical):
        header = mapping.get(canonical)
        if header is None:
            return None
        value = row[header]
        return None if (value is None or (isinstance(value, float) and pd.isna(value))) else str(value).strip()

    records, rejected = [], 0
    for idx, row in frame.iterrows():
        stamp = dates.loc[idx]
        if pd.isna(stamp):
            rejected += 1
            continue
        created_iso = stamp.isoformat()
        title = cell(row, "title") or ""
        record_page = cell(row, "page_id") or page_id
        source_id = cell(row, "post_id")
        if not source_id and not title:
            rejected += 1
            continue
        record = {
            "post_id": source_id or _synthetic_id(record_page, created_iso, title),
            "page_id": record_page,
            "page_name": cell(row, "page_name"),
            "title": title,
            "created_time": created_iso,
            "post_type": cell(row, "post_type"),
            "permalink": cell(row, "permalink"),
        }
        for metric in METRIC_COLUMNS:
            header = mapping.get(metric)
            record[metric] = _clean_number(row[header]) if header else None
        records.append(record)
    result.update({"ok": True, "records": records, "imported": len(records), "rejected": rejected})
    return result


# --- Analysis (real data only; missing stays missing) ---------------------------

def engagement_of(record):
    """Sum of the engagement metrics that are PRESENT; None if none are."""
    parts = [record.get(m) for m in ("reactions", "comments", "shares")]
    present = [p for p in parts if p is not None]
    return sum(present) if present else None


def page_analytics(records):
    """Per-Page analytics over imported records (latest metrics per post)."""
    by_page = {}
    for record in records:
        by_page.setdefault(record["page_id"], []).append(record)
    analytics = {}
    for pid, rows in by_page.items():
        stamps = sorted(r["created_time"] for r in rows)
        span_days = 0.0
        if len(stamps) > 1:
            span_days = (datetime.fromisoformat(stamps[-1]) - datetime.fromisoformat(stamps[0])).total_seconds() / 86400
        metric_totals = {}
        for metric in METRIC_COLUMNS:
            present = [r[metric] for r in rows if r.get(metric) is not None]
            metric_totals[metric] = {"total": sum(present) if present else None,
                                     "posts_with_data": len(present)}
        scored = [(engagement_of(r), r) for r in rows]
        scored = [(e, r) for e, r in scored if e is not None]
        best = None
        if scored:
            top_engagement, top = max(scored, key=lambda pair: pair[0])
            best = {"title": top["title"], "permalink": top.get("permalink"),
                    "metric": "reactions+comments+shares", "value": top_engagement}
        formats = {}
        for r in rows:
            key = r.get("post_type") or "unknown"
            bucket = formats.setdefault(key, {"count": 0, "engagements": []})
            bucket["count"] += 1
            e = engagement_of(r)
            if e is not None:
                bucket["engagements"].append(e)
        for bucket in formats.values():
            values = bucket.pop("engagements")
            bucket["median_engagement"] = float(pd.Series(values).median()) if values else None
        analytics[pid] = {
            "page_name": next((r.get("page_name") for r in rows if r.get("page_name")), None),
            "posts": len(rows),
            "posts_per_week": round(len(rows) * 7 / span_days, 2) if span_days >= 1 else None,
            "metrics": metric_totals,
            "best_post": best,
            "formats": formats,
        }
    return analytics


def _cluster_frame(records, origin_by_post):
    frame = pd.DataFrame([{
        "Title": r["title"], "Keyword": "", "Video ID": r["post_id"],
        "Origin": origin_by_post.get(r["post_id"], "facebook"),
        "Engagement": engagement_of(r), "URL": r.get("permalink"),
        "Channel": r["page_id"],
    } for r in records])
    return add_cluster_columns(frame) if not frame.empty else frame


def cross_page_gaps(records):
    """Story clusters present on one Page but absent on another.
    Returns {page_id: [gap, ...]} — topics proven elsewhere to consider."""
    if not records:
        return {}
    clustered = _cluster_frame(records, {})
    gaps = {}
    pages = sorted({r["page_id"] for r in records})
    for cluster_label, group in clustered.groupby("Story cluster"):
        present = set(group["Channel"])
        best = group.loc[group["Engagement"].fillna(-1).idxmax()] if group["Engagement"].notna().any() else group.iloc[0]
        for pid in pages:
            if pid not in present:
                gaps.setdefault(pid, []).append({
                    "Story cluster": cluster_label,
                    "Example title": best["Title"],
                    "Seen on page": best["Channel"],
                    "Posts in cluster": len(group),
                    "Best engagement": None if pd.isna(best["Engagement"]) else int(best["Engagement"]),
                })
    for pid in gaps:
        gaps[pid] = sorted(gaps[pid], key=lambda g: -(g["Best engagement"] or 0))[:10]
    return gaps


def youtube_to_facebook_gaps(records, yt_df):
    """Topics in YouTube research results with no matching Facebook post
    cluster. Source data stays labelled and separate."""
    if yt_df is None or yt_df.empty or not records:
        return []
    fb = pd.DataFrame([{"Title": r["title"], "Keyword": "", "Video ID": r["post_id"],
                        "Origin": "facebook"} for r in records])
    yt = yt_df.copy()
    yt["Origin"] = "youtube"
    yt = yt.rename(columns={"URL": "YT URL"})
    combined = pd.concat([
        fb.assign(**{"Viral Potential Score": 0}),
        yt[["Title", "Keyword", "Video ID", "Origin"]].assign(**{"Viral Potential Score": 0}),
    ], ignore_index=True)
    clustered = add_cluster_columns(combined)
    gaps = []
    yt_titles = {row["Video ID"]: row["Title"] for _, row in yt.iterrows()}
    for cluster_label, group in clustered.groupby("Story cluster"):
        origins = set(group["Origin"])
        if "youtube" in origins and "facebook" not in origins:
            yt_rows = group[group["Origin"] == "youtube"]
            example = yt_rows.iloc[0]
            gaps.append({"Story cluster": cluster_label,
                         "YouTube example": yt_titles.get(example["Video ID"], example["Title"]),
                         "YouTube videos in cluster": len(yt_rows)})
    return gaps[:15]


# --- Exports (formula-injection safe) -------------------------------------------

def sanitize_cell(value):
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def export_csv(rows, columns):
    if not rows:
        return ",".join(columns) + "\n"
    frame = pd.DataFrame(rows)
    for column in frame.columns:
        frame[column] = frame[column].map(sanitize_cell)
    return frame[columns].to_csv(index=False)


# --- Durable snapshots ------------------------------------------------------------

def build_snapshot(records, import_meta):
    """Normalised snapshot files for one import: posts.csv + manifest.json
    (sha256 of posts.csv). Original CSVs are never snapshotted."""
    posts_text = export_csv(records, CANONICAL_COLUMNS)
    manifest = {
        "schema": SNAPSHOT_SCHEMA,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "page_ids": sorted({r["page_id"] for r in records}),
        "source_filename": import_meta.get("filename"),
        "record_count": len(records),
        "posts_sha256": hashlib.sha256(posts_text.encode("utf-8")).hexdigest(),
    }
    return {"posts.csv": posts_text, "manifest.json": json.dumps(manifest, indent=2)}


def parse_snapshot(files):
    """Validate and read snapshot files back into records. Raises
    ValueError on a hash mismatch or a missing file."""
    if "posts.csv" not in files or "manifest.json" not in files:
        raise ValueError("A snapshot needs both posts.csv and manifest.json.")
    manifest = json.loads(files["manifest.json"])
    digest = hashlib.sha256(files["posts.csv"].encode("utf-8")).hexdigest()
    if digest != manifest.get("posts_sha256"):
        raise ValueError("Snapshot integrity check failed: posts.csv does not match its manifest hash.")
    parsed = parse_facebook_csv(files["posts.csv"].encode("utf-8"),
                                page_id=(manifest.get("page_ids") or [""])[0],
                                filename="snapshot posts.csv")
    if not parsed["ok"]:
        raise ValueError(parsed["error"] or "Snapshot posts.csv could not be parsed.")
    return parsed["records"], manifest


class SnapshotConflict(Exception):
    """Raised when a snapshot already exists with different content."""


class LocalSnapshotStore:
    """Filesystem snapshot store with idempotent, conflict-safe writes.
    A write of identical content is a no-op; a write of DIFFERENT content
    under an existing name is refused — snapshots are never overwritten."""

    def __init__(self, root):
        self.root = str(root)

    def _dir(self, name):
        return os.path.join(self.root, name)

    def save(self, name, files):
        target = self._dir(name)
        os.makedirs(target, exist_ok=True)
        for filename, content in files.items():
            path = os.path.join(target, filename)
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as handle:
                    if handle.read() == content:
                        continue
                raise SnapshotConflict(f"Snapshot '{name}' already contains a different {filename}; refusing to overwrite.")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
        return target

    def load(self, name):
        target = self._dir(name)
        files = {}
        for filename in ("posts.csv", "manifest.json"):
            path = os.path.join(target, filename)
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as handle:
                    files[filename] = handle.read()
        return files

    def list(self):
        if not os.path.isdir(self.root):
            return []
        return sorted(d for d in os.listdir(self.root) if os.path.isdir(self._dir(d)))
