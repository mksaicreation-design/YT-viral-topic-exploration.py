"""Phase A — implemented 29 Dec 2026 on branch work/phase-a.

Duration parsing and format classification (Short / Long / Unknown).

CORRECTED per Muhammad's instruction, 29 Dec 2026 — supersedes the
original 60-second draft rule:

YouTube Shorts may be up to 180 seconds (3 minutes, since Oct 2024), and
Shorts status depends on the format criteria (vertical or square), NOT on
duration alone. The classification is therefore:

  duration is None                              -> "unknown"
  duration > 180s                               -> "long"
      (duration alone can EXCLUDE Shorts status, never assign it)
  duration <= 180s and aspect is vertical       -> "short"
  duration <= 180s and aspect is square         -> "short"
  duration <= 180s and aspect is landscape      -> "long"
  duration <= 180s and aspect is unavailable    -> "unknown"
      (never guess Shorts or Long without the format evidence)

Aspect information: the YouTube Data API v3 does NOT return video width
or height, so research.py stores width/height as NULL when no aspect
source has supplied them, and videos of 180s or under then classify as
"unknown" until an aspect source is added in a later phase. This is a
recorded limitation, not a silent assumption.

Format classification NEVER feeds any score (scoring.py is untouched by
this module).
"""
import re

_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?$"
)

SHORTS_MAX_SECONDS = 180


def parse_duration_seconds(iso8601: str | None) -> int | None:
    """'PT4M58S' -> 298. Returns None for missing/unparseable values."""
    if not iso8601:
        return None
    m = _DURATION_RE.match(iso8601.strip())
    if not m:
        return None
    parts = {k: int(v) if v else 0 for k, v in m.groupdict().items()}
    return parts["days"] * 86400 + parts["hours"] * 3600 + parts["minutes"] * 60 + parts["seconds"]


def aspect_class(width: int | None, height: int | None) -> str | None:
    """'vertical' | 'square' | 'landscape', or None when unavailable/invalid."""
    if not width or not height:
        return None
    if height > width:
        return "vertical"
    if height == width:
        return "square"
    return "landscape"


def classify_format(
    duration_seconds: int | None,
    width: int | None = None,
    height: int | None = None,
) -> str:
    """'short' | 'long' | 'unknown' — see module docstring for the full rule."""
    if duration_seconds is None:
        return "unknown"
    if duration_seconds > SHORTS_MAX_SECONDS:
        return "long"
    aspect = aspect_class(width, height)
    if aspect in ("vertical", "square"):
        return "short"
    if aspect == "landscape":
        return "long"
    return "unknown"
