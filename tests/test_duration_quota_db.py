"""Phase A — implemented 29 Dec 2026 on branch work/phase-a.
Unit tests for the three genuinely NEW Phase A behaviours: duration
parsing/classification, quota estimation/guard, and SQLite round-trip.
"""
import sqlite3

from yt_research.db import connect, start_run, finish_run
from yt_research.duration import parse_duration_seconds, classify_format
from yt_research.quota import estimate_run_cost, QuotaGuard


def test_parse_duration():
    assert parse_duration_seconds("PT45S") == 45
    assert parse_duration_seconds("PT4M58S") == 298
    assert parse_duration_seconds("PT1H2M3S") == 3723
    assert parse_duration_seconds("PT0S") == 0
    assert parse_duration_seconds("") is None
    assert parse_duration_seconds(None) is None
    assert parse_duration_seconds("garbage") is None


def test_classify_format():
    # Corrected rule (Muhammad, 29 Dec 2026): Shorts up to 180s AND
    # vertical/square format; duration alone never assigns Shorts status.
    # Vertical (portrait) within the limit -> short
    assert classify_format(59, 1080, 1920) == "short"
    assert classify_format(60, 1080, 1920) == "short"
    assert classify_format(179, 1080, 1920) == "short"
    assert classify_format(180, 1080, 1920) == "short"
    # Square within the limit -> short
    assert classify_format(120, 1080, 1080) == "short"
    # Landscape within the limit -> long (it is not a Short)
    assert classify_format(60, 1920, 1080) == "long"
    assert classify_format(180, 1920, 1080) == "long"
    # Over the limit -> long regardless of aspect
    assert classify_format(181, 1080, 1920) == "long"
    assert classify_format(3600, 1080, 1920) == "long"
    # Aspect unavailable -> unknown (never guessed), any duration <= 180
    assert classify_format(45) == "unknown"
    assert classify_format(180) == "unknown"
    assert classify_format(45, None, None) == "unknown"
    # Duration unavailable -> unknown
    assert classify_format(None) == "unknown"
    assert classify_format(None, 1080, 1920) == "unknown"


def test_estimate_run_cost():
    # 18 keywords x 10 results: 1800 search + 4 videos.list + 4 channels.list
    assert estimate_run_cost(18, 10) == 1808
    # 8 keywords x 10 results: 800 + 2 + 2
    assert estimate_run_cost(8, 10) == 804
    assert estimate_run_cost(1, 5) == 102


def test_quota_guard_blocks_over_cap():
    conn = sqlite3.connect(":memory:")
    conn.executescript(open("yt_research/db.py").read().split('SCHEMA = """')[1].split('"""')[0])
    guard = QuotaGuard(conn, cap=9000)
    ok, _ = guard.check(1000)
    assert ok
    guard.record(8500)
    ok, msg = guard.check(1000)
    assert not ok and "Quota guard" in msg


def test_db_run_round_trip(tmp_path):
    conn = connect(str(tmp_path / "research.db"))
    conn.execute(
        "INSERT INTO profiles (profile_key, display_name, platform) VALUES ('curious-explorer','The Curious Explorer','youtube')"
    )
    run_id = start_run(conn, "curious-explorer", {"days": 7}, 804)
    finish_run(conn, run_id)
    row = conn.execute("SELECT status, quota_cost FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    assert row == ("complete", 804)
