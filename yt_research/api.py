"""YouTube Data API v3 access layer.

Extracted VERBATIM from the original app.py in Phase A (api_get, chunks and
the endpoint constants are byte-for-byte the original logic). The API key is
passed in by the caller and is never stored, logged or committed.
"""
import requests

API_BASE = "https://www.googleapis.com/youtube/v3"
SEARCH_URL = f"{API_BASE}/search"
VIDEOS_URL = f"{API_BASE}/videos"
CHANNELS_URL = f"{API_BASE}/channels"


def api_get(url, params):
    try:
        response = requests.get(url, params=params, timeout=25)
    except requests.RequestException as exc:
        raise RuntimeError(f"Network request failed: {exc}") from exc
    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError(f"YouTube API returned a non-JSON response (HTTP {response.status_code}).") from exc
    if response.status_code >= 400 or "error" in data:
        err = data.get("error", {}).get("message", f"HTTP {response.status_code}")
        raise RuntimeError(err)
    return data

def chunks(items, size=50):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def chunks(items, size=50):
    for i in range(0, len(items), size):
        yield items[i:i + size]

