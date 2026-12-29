"""Phase A — implemented 29 Dec 2026 on branch work/phase-a.

YouTube Data API v3 quota monitoring and protection. The current app has no
quota awareness at all: a default 18-keyword run silently costs ~1,800 of
the free 10,000 units/day. Official unit costs (Google documentation):
  search.list   = 100 units per call
  videos.list   =   1 unit  per call (up to 50 IDs per call)
  channels.list =   1 unit  per call (up to 50 IDs per call)
Quota resets at midnight Pacific Time. Default project quota: 10,000/day.
"""
import math
from datetime import datetime
from zoneinfo import ZoneInfo

SEARCH_COST = 100
LIST_COST = 1
DEFAULT_DAILY_QUOTA = 10_000
DEFAULT_CAP = 9_000  # stop 1,000 short to leave headroom for manual use


def estimate_run_cost(num_keywords: int, max_per_keyword: int) -> int:
    """Worst-case units for one fetch_research run with these settings."""
    max_videos = num_keywords * max_per_keyword
    video_calls = math.ceil(max_videos / 50)
    channel_calls = video_calls  # upper bound: one channel batch per video batch
    return num_keywords * SEARCH_COST + video_calls * LIST_COST + channel_calls * LIST_COST


def quota_day_pt(now_utc: datetime | None = None) -> str:
    """The current quota day (Pacific) as YYYY-MM-DD."""
    now_utc = now_utc or datetime.now(ZoneInfo("UTC"))
    return now_utc.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()


class QuotaGuard:
    """Ledger-backed guard: refuses a run whose estimate would breach the cap."""

    def __init__(self, conn, cap: int = DEFAULT_CAP):
        self.conn = conn
        self.cap = cap

    def used_today(self) -> int:
        row = self.conn.execute(
            "SELECT units_used FROM quota_ledger WHERE date_pt = ?",
            (quota_day_pt(),),
        ).fetchone()
        return row[0] if row else 0

    def check(self, estimated_cost: int) -> tuple[bool, str]:
        used = self.used_today()
        if used + estimated_cost > self.cap:
            return False, (
                f"Quota guard: this run would cost ~{estimated_cost} units; "
                f"{used} already used today (cap {self.cap} of "
                f"{DEFAULT_DAILY_QUOTA} free daily units). Reduce keywords "
                f"or results-per-keyword, or wait for the midnight-PT reset."
            )
        return True, f"Quota OK: ~{estimated_cost} units; {used} used today."

    def record(self, units: int) -> None:
        day = quota_day_pt()
        self.conn.execute(
            "INSERT INTO quota_ledger (date_pt, units_used, units_cap) VALUES (?,?,?) "
            "ON CONFLICT(date_pt) DO UPDATE SET units_used = units_used + excluded.units_used",
            (day, units, self.cap),
        )
        self.conn.commit()


def check_run_allowed(conn, estimated_cost: int) -> tuple[bool, str]:
    """Fail-closed quota gate (Phase 2.2, P2).

    Returns (allowed, message). ANY failure to verify today's quota —
    no connection, an unreadable ledger, a guard error — BLOCKS the run.
    Quota protection must never silently disable itself: the Phase A
    wiring of this check failed open, so a broken local database quietly
    removed all quota protection from subsequent runs.
    """
    if conn is None:
        return False, (
            "Quota guard unavailable: the local quota database could not be "
            "opened, so this run is blocked to protect your daily YouTube "
            "API quota. Restart the app, or remove a corrupt research.db "
            "file, then try again."
        )
    try:
        return QuotaGuard(conn).check(estimated_cost)
    except Exception:
        return False, (
            "Quota guard unavailable: today's quota usage could not be "
            "verified, so this run is blocked to protect your daily "
            "YouTube API quota."
        )
