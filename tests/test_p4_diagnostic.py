"""Phase 2.3 (P4) offline tests — the one-unit API connection diagnostic.

Added 29 Dec 2026 under Muhammad's authorisation. NO live API calls:
requests.get is stubbed in-process for every test. The fake key used here
is a test string, not a credential.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests

from yt_research import api
from yt_research import db as research_db
from yt_research.quota import DEFAULT_CAP, QuotaGuard
from yt_research.diagnostic import (
    DIAGNOSTIC_CHANNEL_ID,
    check_api_connection,
)

FAKE_KEY = "TESTKEY-DIAGNOSTIC-0000000000"
APPROVED_CHANNEL_ID = "UCxkv0n44HuitqTRMQeOereA"


class _OkResponse:
    status_code = 200

    def json(self):
        return {"items": [{"id": APPROVED_CHANNEL_ID}]}


class _ErrorResponse:
    status_code = 400

    def json(self):
        return {"error": {"message": "API key not valid. Please pass a valid API key."}}


class _EmptyResponse:
    status_code = 200

    def json(self):
        return {"items": []}


def _stub(response=None, exc=None):
    """Replace requests.get with a recording stub; returns (calls, restore)."""
    calls = []
    original = api.requests.get

    def fake_get(url, params=None, timeout=None):
        calls.append((url, dict(params or {})))
        if exc is not None:
            raise exc
        return response

    api.requests.get = fake_get
    return calls, lambda: setattr(api.requests, "get", original)


def _fresh_conn(tmp_path):
    return research_db.connect(str(tmp_path / "research.db"))


def test_diagnostic_uses_exact_request_parameters(tmp_path):
    """Exactly one channels.list call: part=id, the approved public channel
    ID, the caller's key — and nothing else."""
    assert DIAGNOSTIC_CHANNEL_ID == APPROVED_CHANNEL_ID
    conn = _fresh_conn(tmp_path)
    calls, restore = _stub(response=_OkResponse())
    try:
        ok, message, channel_id = check_api_connection(FAKE_KEY, conn)
    finally:
        restore()
    assert ok is True
    assert channel_id == APPROVED_CHANNEL_ID
    assert len(calls) == 1
    url, params = calls[0]
    assert url == api.CHANNELS_URL
    assert params == {"part": "id", "id": APPROVED_CHANNEL_ID, "key": FAKE_KEY}


def test_diagnostic_blocked_when_quota_exhausted(tmp_path):
    """The fail-closed gate stops the diagnostic at the cap — and no
    request is attempted."""
    conn = _fresh_conn(tmp_path)
    QuotaGuard(conn).record(DEFAULT_CAP)
    calls, restore = _stub(response=_OkResponse())
    try:
        ok, message, channel_id = check_api_connection(FAKE_KEY, conn)
    finally:
        restore()
    assert ok is False
    assert channel_id is None
    assert calls == [], "no API request may be attempted when the gate blocks"


def test_diagnostic_blocked_without_connection():
    """No quota database -> blocked, no request."""
    calls, restore = _stub(response=_OkResponse())
    try:
        ok, message, channel_id = check_api_connection(FAKE_KEY, None)
    finally:
        restore()
    assert ok is False
    assert "blocked" in message
    assert calls == []


def test_diagnostic_records_one_unit_on_success(tmp_path):
    conn = _fresh_conn(tmp_path)
    calls, restore = _stub(response=_OkResponse())
    try:
        ok, _, _ = check_api_connection(FAKE_KEY, conn)
    finally:
        restore()
    assert ok is True
    assert QuotaGuard(conn).used_today() == 1


def test_diagnostic_records_unit_even_when_api_fails(tmp_path):
    """Conservative recording: an attempted request counts even if the
    API rejects it. Google's error message surfaces; the key does not."""
    conn = _fresh_conn(tmp_path)
    calls, restore = _stub(response=_ErrorResponse())
    try:
        ok, message, channel_id = check_api_connection(FAKE_KEY, conn)
    finally:
        restore()
    assert ok is False
    assert "API key not valid" in message
    assert FAKE_KEY not in message
    assert QuotaGuard(conn).used_today() == 1


def test_diagnostic_network_error_never_leaks_key(tmp_path):
    """A transport failure whose exception text embeds the request URL
    (and key) must surface sanitised (Phase 2.2 P1 behaviour, end-to-end)."""
    conn = _fresh_conn(tmp_path)
    boom = requests.ConnectionError(
        "Max retries exceeded with url: "
        f"/youtube/v3/channels?part=id&id={APPROVED_CHANNEL_ID}&key={FAKE_KEY}"
    )
    calls, restore = _stub(exc=boom)
    try:
        ok, message, channel_id = check_api_connection(FAKE_KEY, conn)
    finally:
        restore()
    assert ok is False
    assert FAKE_KEY not in message
    assert "Network request failed" in message


def test_app_diagnostic_connection_is_closed_in_finally():
    """Code-quality guard: app.py's diagnostic block must close its SQLite
    connection in a finally block (app.py itself needs Streamlit to run,
    so this checks the wiring in source, like the chunks test in the
    Phase 2.2 suite)."""
    app_source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    block_start = app_source.index("Test API connection (1 unit)")
    block = app_source[block_start:block_start + 1600]
    assert "check_api_connection" in block
    assert "finally:" in block
    assert "_diag_conn.close()" in block
    assert block.index("check_api_connection") < block.index("finally:") < block.index("_diag_conn.close()")


def test_diagnostic_empty_result_is_not_success(tmp_path):
    conn = _fresh_conn(tmp_path)
    calls, restore = _stub(response=_EmptyResponse())
    try:
        ok, message, channel_id = check_api_connection(FAKE_KEY, conn)
    finally:
        restore()
    assert ok is False
    assert channel_id is None
    assert "no channel" in message
    assert QuotaGuard(conn).used_today() == 1
