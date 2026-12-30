"""Phase 2.6a — state snapshot export/restore tests.

All tests run on isolated synthetic databases created with the real
production schema (db.connect on temp files). No production database
is read, modified or deleted. The principal test exports a complete
snapshot, deletes the database file, restores into a fresh database
and compares everything.
"""
import base64
import json
import os
import sqlite3
import tempfile

import yt_research.db as research_db
import yt_research.state_snapshots as ss


def assert_raises(exc_type, fn):
    try:
        fn()
    except exc_type as exc:
        return exc
    raise AssertionError(f"expected {exc_type.__name__} to be raised")


def _fresh_db(tmp, name):
    path = os.path.join(tmp, name)
    return research_db.connect(path), path


def _seed(conn):
    """Representative records in every included table (+ the profiles
    rows the runs reference — profiles itself is NOT snapshotted)."""
    conn.execute("INSERT INTO profiles (profile_key, display_name, platform, external_id, niche, enabled) "
                 "VALUES ('curious-explorer', 'The Curious Explorer', 'youtube', 'UCx', 'science', 1)")
    conn.execute("INSERT INTO runs (run_id, profile_key, started_at, finished_at, params_json, quota_cost, status) "
                 "VALUES (1, 'curious-explorer', '2026-12-29T08:00:00+00:00', '2026-12-29T08:01:00+00:00', '{\"days\": 7}', 804, 'complete')")
    conn.execute("INSERT INTO runs (run_id, profile_key, started_at, finished_at, params_json, quota_cost, status) "
                 "VALUES (2, 'curious-explorer', '2026-12-30T08:00:00+00:00', NULL, '{}', 23, 'complete')")
    conn.execute("INSERT INTO videos (video_id, channel_id, channel_title, title, description_snippet, published_at, thumbnail_url, duration_seconds, width, height, format_class, first_seen_run, last_seen_run) "
                 "VALUES ('v1', 'UCa', 'Space Lab', 'Black Holes Explained', 'snippet', '2026-12-20T00:00:00+00:00', 'https://i/v1.jpg', 300, 1920, 1080, 'long', 1, 1)")
    conn.execute("INSERT INTO videos (video_id, channel_id, channel_title, title, description_snippet, published_at, thumbnail_url, duration_seconds, width, height, format_class, first_seen_run, last_seen_run) "
                 "VALUES ('v2', 'UCb', 'سائنس ڈائجسٹ', 'مریخ پر زندگی کے آثار', NULL, '2026-12-27T00:00:00+00:00', NULL, 45, NULL, NULL, 'short', 1, 2)")
    conn.execute("INSERT INTO video_snapshots (snapshot_id, run_id, video_id, captured_at, keyword, views, likes, comments, subscribers, views_per_day, views_per_sub, viral_score, viral_potential, opportunity_score, opportunity_label, topic_competition, regions) "
                 "VALUES (1, 1, 'v1', '2026-12-29T08:01:00+00:00', 'black holes explained', 50000, 900, 40, 12000, 900.5, 4.16, 71.5, 80, 82, 'High opportunity', 'medium', NULL)")
    conn.execute("INSERT INTO video_snapshots (snapshot_id, run_id, video_id, captured_at, keyword, views, likes, comments, subscribers, views_per_day, views_per_sub, viral_score, viral_potential, opportunity_score, opportunity_label, topic_competition, regions) "
                 "VALUES (2, 1, 'v2', '2026-12-29T08:01:00+00:00', 'Mars exploration', 9001, 100, 3, NULL, 300.25, NULL, 40.0, 55, 63, 'Worth testing', 'low', 'GB,US')")
    conn.execute("INSERT INTO quota_ledger (date_pt, units_used, units_cap) VALUES ('2026-12-29', 1008, 9000)")
    conn.execute("INSERT INTO quota_ledger (date_pt, units_used, units_cap) VALUES ('2026-12-30', 202, 9000)")
    conn.execute("INSERT INTO competitor_channels (profile_key, channel_id, name, source, added_at) "
                 "VALUES ('curious-explorer', 'UCcomp', 'Rival Channel', 'manual', '2026-12-30T07:00:00+00:00')")
    conn.execute("INSERT INTO competitor_snapshots (run_id, channel_id, captured_at, subscribers, total_views, video_count) "
                 "VALUES (2, 'UCcomp', '2026-12-30T08:01:00+00:00', 5000, 900000, 120)")
    conn.execute("INSERT INTO competitor_videos (run_id, channel_id, video_id, title, published_at, views, subscribers, views_per_day) "
                 "VALUES (2, 'UCcomp', 'cv1', 'Rival Mars Video', '2026-12-28T00:00:00+00:00', 44000, 5000, 1100.5)")
    conn.commit()


def _dump(conn):
    out = {}
    for table in ss.TABLES:
        columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        rows = [dict(zip(columns, values)) for values in conn.execute(f"SELECT * FROM {table}")]
        rows.sort(key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False))
        out[table] = rows
    return out


def _seeded(tmp, name="source.db"):
    conn, path = _fresh_db(tmp, name)
    _seed(conn)
    return conn, path


def test_coverage_manifest():
    # Phase 2.6c extended the set with jobs + job_executions (in
    # dependency order, last); the exclusions are unchanged.
    assert ss.TABLES == ("runs", "videos", "video_snapshots", "competitor_channels",
                         "competitor_snapshots", "competitor_videos", "quota_ledger",
                         "jobs", "job_executions")
    for excluded in ("fb_pages", "fb_imports", "fb_posts", "fb_post_snapshots", "profiles"):
        assert excluded not in ss.TABLES
    assert ss.SNAPSHOT_FILES[-1] == "manifest.json"
    assert len(ss.SNAPSHOT_FILES) == 10


def test_roundtrip_full():
    with tempfile.TemporaryDirectory() as tmp:
        source, source_path = _seeded(tmp)
        before = _dump(source)
        files = ss.export_state(source, exported_at="2026-12-30T09:00:00+00:00")
        source.close()
        os.remove(source_path)  # the database is gone — the snapshot is all that remains
        target, _ = _fresh_db(tmp, "restored.db")
        # profiles are re-seeded from profiles.yaml in the real app; simulate that seed
        target.execute("INSERT INTO profiles (profile_key, display_name, platform, external_id, niche, enabled) "
                       "VALUES ('curious-explorer', 'The Curious Explorer', 'youtube', 'UCx', 'science', 1)")
        target.commit()
        report = ss.restore_state(target, files)
        assert report["total_rows"] == 11
        assert report["snapshot_exported_at"] == "2026-12-30T09:00:00+00:00"
        assert _dump(target) == before
        assert target.execute("PRAGMA foreign_key_check").fetchall() == []
        # quota totals preserved exactly
        total = target.execute("SELECT SUM(units_used) FROM quota_ledger").fetchone()[0]
        assert total == 1210
        # repeating the restore introduces no duplicates — it is refused
        assert_raises(ValueError, lambda: ss.restore_state(target, files))
        assert _dump(target) == before


def test_null_unicode_and_types_preserved():
    with tempfile.TemporaryDirectory() as tmp:
        source, _ = _seeded(tmp)
        files = ss.export_state(source)
        target, _ = _fresh_db(tmp, "restored.db")
        target.execute("INSERT INTO profiles (profile_key, display_name, platform) VALUES ('curious-explorer', 'T', 'youtube')")
        target.commit()
        ss.restore_state(target, files)
        row = target.execute("SELECT title, width, description_snippet FROM videos WHERE video_id='v2'").fetchone()
        assert row[0] == "مریخ پر زندگی کے آثار"
        assert row[1] is None and row[2] is None
        snap = target.execute("SELECT views, views_per_day, subscribers FROM video_snapshots WHERE snapshot_id=1").fetchone()
        assert isinstance(snap[0], int) and isinstance(snap[1], float)
        snap2 = target.execute("SELECT subscribers, views_per_sub FROM video_snapshots WHERE snapshot_id=2").fetchone()
        assert snap2 == (None, None)


def test_quota_days_kept_separate():
    with tempfile.TemporaryDirectory() as tmp:
        source, _ = _seeded(tmp)
        files = ss.export_state(source)
        target, _ = _fresh_db(tmp, "restored.db")
        target.execute("INSERT INTO profiles (profile_key, display_name, platform) VALUES ('curious-explorer', 'T', 'youtube')")
        target.commit()
        ss.restore_state(target, files)
        rows = target.execute("SELECT date_pt, units_used FROM quota_ledger ORDER BY date_pt").fetchall()
        assert rows == [("2026-12-29", 1008), ("2026-12-30", 202)]


def test_wal_mode_export():
    with tempfile.TemporaryDirectory() as tmp:
        source, _ = _seeded(tmp)
        source.execute("PRAGMA journal_mode=WAL")
        files = ss.export_state(source)
        data, manifest = ss.parse_state_snapshot(files)
        assert manifest["record_count"] == 11
        assert len(data["runs"]) == 2


def test_empty_tables_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        source, _ = _fresh_db(tmp, "empty.db")
        files = ss.export_state(source)
        target, _ = _fresh_db(tmp, "restored.db")
        report = ss.restore_state(target, files)
        assert report["total_rows"] == 0


def test_corrupt_hash_rejected_and_target_untouched():
    with tempfile.TemporaryDirectory() as tmp:
        source, _ = _seeded(tmp)
        files = ss.export_state(source)
        files["videos.json"] = files["videos.json"].replace("Black Holes", "Black Holez")
        target, _ = _fresh_db(tmp, "restored.db")
        exc = assert_raises(ValueError, lambda: ss.restore_state(target, files))
        assert "integrity" in str(exc)
        assert _dump(target)["videos"] == []


def test_missing_manifest_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        source, _ = _seeded(tmp)
        files = ss.export_state(source)
        del files["manifest.json"]
        assert_raises(ValueError, lambda: ss.parse_state_snapshot(files))


def test_missing_table_file_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        source, _ = _seeded(tmp)
        files = ss.export_state(source)
        del files["quota_ledger.json"]
        exc = assert_raises(ValueError, lambda: ss.parse_state_snapshot(files))
        assert "quota_ledger.json" in str(exc)


def test_incompatible_schema_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        source, _ = _seeded(tmp)
        files = ss.export_state(source)
        manifest = json.loads(files["manifest.json"])
        manifest["schema"] = "state-snapshot/99"
        files["manifest.json"] = json.dumps(manifest)
        exc = assert_raises(ValueError, lambda: ss.parse_state_snapshot(files))
        assert "Incompatible" in str(exc)


def test_failed_restore_rolls_back():
    """Hashes valid, but a row violates a foreign key mid-restore: the
    whole transaction rolls back and the target stays empty."""
    with tempfile.TemporaryDirectory() as tmp:
        source, _ = _seeded(tmp)
        files = ss.export_state(source)
        data, manifest = ss.parse_state_snapshot(files)
        data["video_snapshots"][0]["run_id"] = 999  # dangling reference
        text = json.dumps(data["video_snapshots"], ensure_ascii=False)
        files["video_snapshots.json"] = text
        manifest["tables"]["video_snapshots"]["sha256"] = ss._sha256(text)
        files["manifest.json"] = json.dumps(manifest, indent=2, ensure_ascii=False)
        target, _ = _fresh_db(tmp, "restored.db")
        target.execute("INSERT INTO profiles (profile_key, display_name, platform) VALUES ('curious-explorer', 'T', 'youtube')")
        target.commit()
        assert_raises(sqlite3.IntegrityError, lambda: ss.restore_state(target, files))
        dumped = _dump(target)
        assert all(rows == [] for rows in dumped.values())


def test_healthy_database_protection():
    with tempfile.TemporaryDirectory() as tmp:
        source, _ = _seeded(tmp)
        files = ss.export_state(source)
        target, _ = _seeded(tmp, "healthy.db")
        exc = assert_raises(ValueError, lambda: ss.restore_state(target, files))
        assert "non-empty" in str(exc)
        assert len(_dump(target)["runs"]) == 2  # original data intact


def test_interrupted_export_produces_no_snapshot():
    with tempfile.TemporaryDirectory() as tmp:
        raw = sqlite3.connect(os.path.join(tmp, "schemaless.db"))  # no tables at all
        assert_raises(ValueError, lambda: ss.export_state(raw))


def test_snapshot_naming_and_latest_selection():
    assert ss.next_snapshot_name([]) == "state-000001"
    assert ss.next_snapshot_name(["state-000001", "state-000003"]) == "state-000004"
    manifests = {
        "state-000001": {"exported_at": "2026-12-29T09:00:00+00:00"},
        "state-000002": {"exported_at": "2026-12-30T09:00:00+00:00"},
        "state-000003": {"exported_at": "2026-12-30T09:00:00+00:00"},
    }
    assert ss.select_latest(manifests) == "state-000003"  # tie -> higher suffix
