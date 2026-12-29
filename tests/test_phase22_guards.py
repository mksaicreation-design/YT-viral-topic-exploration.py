"""Phase 2.2 offline tests — W1 (error sanitisation), W2 (fail-closed
quota gate), P3 (single chunks definition), cap unchanged.

Added 29 Dec 2026 under Muhammad's Phase 2.2 authorisation. No network,
no API key: requests.get is stubbed in-process where needed.
"""
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests

from yt_research import api
from yt_research import db as research_db
from yt_research.quota import DEFAULT_CAP, QuotaGuard, check_run_allowed

FAKE_KEY = "TESTKEY-SECRET-1234567890"


def test_network_error_never_leaks_key():
    """W1: a transport failure whose exception text embeds the request URL
    (and therefore the key) must surface as a sanitised message."""
    original_get = api.requests.get

    def boom(url, params=None, timeout=None):
        raise requests.ConnectionError(
            "HTTPSConnectionPool(host='www.googleapis.com', port=443): "
            f"Max retries exceeded with url: /youtube/v3/search?part=snippet&key={FAKE_KEY}"
        )

    api.requests.get = boom
    try:
        try:
            api.api_get(api.SEARCH_URL, {"key": FAKE_KEY})
            raise AssertionError("api_get should have raised RuntimeError")
        except RuntimeError as exc:
            assert FAKE_KEY not in str(exc), "API key leaked into the error message"
            assert "Network request failed" in str(exc)
    finally:
        api.requests.get = original_get


def test_http_error_message_is_googles_and_key_free():
    """W1 (control): API-level errors still surface Google's own message —
    which never contains the key — so diagnostics are preserved."""

    class FakeResponse:
        status_code = 400

        def json(self):
            return {"error": {"message": "API key not valid. Please pass a valid API key."}}

    original_get = api.requests.get
    api.requests.get = lambda url, params=None, timeout=None: FakeResponse()
    try:
        try:
            api.api_get(api.SEARCH_URL, {"key": FAKE_KEY})
            raise AssertionError("api_get should have raised RuntimeError")
        except RuntimeError as exc:
            assert "API key not valid" in str(exc)
            assert FAKE_KEY not in str(exc)
    finally:
        api.requests.get = original_get


def test_chunks_defined_once():
    """P3: exactly one chunks() definition remains, and it still works."""
    source = Path(api.__file__).read_text(encoding="utf-8")
    assert len(re.findall(r"^def chunks\(", source, flags=re.M)) == 1
    assert list(api.chunks([1, 2, 3, 4, 5], 2)) == [[1, 2], [3, 4], [5]]


def test_guard_fails_closed_without_connection():
    """W2: no database connection -> the run is BLOCKED, never allowed."""
    allowed, message = check_run_allowed(None, 100)
    assert allowed is False
    assert "blocked" in message


class _BrokenConn:
    """A connection whose every query fails (corrupt/unreadable ledger)."""

    def execute(self, *args, **kwargs):
        raise sqlite3.DatabaseError("file is not a database")


def test_guard_fails_closed_on_broken_ledger():
    """W2: an unreadable quota ledger -> the run is BLOCKED."""
    allowed, message = check_run_allowed(_BrokenConn(), 100)
    assert allowed is False
    assert "blocked" in message


def test_guard_normal_path_still_works(tmp_path):
    """W2 (control): with a healthy ledger the gate behaves exactly as
    before — allows under the cap, refuses at/over it."""
    conn = research_db.connect(str(tmp_path / "research.db"))
    allowed, _ = check_run_allowed(conn, 100)
    assert allowed is True
    QuotaGuard(conn).record(DEFAULT_CAP)
    allowed, message = check_run_allowed(conn, 1)
    assert allowed is False
    assert "cap" in message


def test_quota_cap_unchanged():
    """The Phase 2.2 changes must not move the cap."""
    assert DEFAULT_CAP == 9000
