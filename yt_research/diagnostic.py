"""Phase 2.3 (P4) — one-unit YouTube API connectivity diagnostic.

Kept in its own module, separate from research.py, so the diagnostic can
be imported and tested without Streamlit (research.py imports Streamlit
for the research UI's progress display; this module needs only the API
and quota layers).

Behaviour:
  * exactly one channels.list request, part=id, for the approved public
    diagnostic channel ID;
  * the existing fail-closed quota gate (Phase 2.2) runs first — if quota
    cannot be verified, no request is attempted;
  * the 1 unit is recorded in the quota ledger BEFORE the request, so an
    attempted call is always counted, even if it fails;
  * the API key is used only as the request's key parameter — never
    returned, logged or embedded in any message (api_get's errors are
    sanitised, Phase 2.2 P1).
"""
from .api import CHANNELS_URL, api_get
from .quota import QuotaGuard, check_run_allowed

# The Curious Explorer's PUBLIC channel ID, approved by Muhammad for
# this test (29 Dec 2026).
DIAGNOSTIC_CHANNEL_ID = "UCxkv0n44HuitqTRMQeOereA"
DIAGNOSTIC_COST = 1  # channels.list costs 1 unit (official API cost table)


def check_api_connection(api_key, conn):
    """Run the one-unit diagnostic.

    Returns (ok, message, channel_id_or_None).
    """
    allowed, message = check_run_allowed(conn, DIAGNOSTIC_COST)
    if not allowed:
        return False, message, None
    try:
        QuotaGuard(conn).record(DIAGNOSTIC_COST)
    except Exception:
        return False, (
            "Quota guard unavailable: the diagnostic could not be recorded "
            "in the quota ledger, so it was not attempted."
        ), None
    try:
        data = api_get(
            CHANNELS_URL,
            {"part": "id", "id": DIAGNOSTIC_CHANNEL_ID, "key": api_key},
        )
    except RuntimeError as exc:
        return False, f"YouTube API error: {exc}", None
    items = data.get("items") or []
    if items and items[0].get("id"):
        return True, "API connection OK.", items[0]["id"]
    return False, (
        "The API answered but returned no channel for the diagnostic ID."
    ), None
