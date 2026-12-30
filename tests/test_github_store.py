"""Phase 2.5a storage correction — GitHub snapshot store tests.

Everything runs against an in-memory fake of the GitHub Contents API.
No live GitHub calls are made. Covers: save/load round trip, identical
re-save no-op, conflict protection, partial-write recovery, network and
auth failures, missing/corrupt snapshots, listing/latest, token hygiene
and wiring guards.
"""
import base64
import json

import yt_research.facebook_import as fb
from yt_research.github_store import (
    GitHubAuthError,
    GitHubConflict,
    GitHubNotFound,
    GitHubSnapshotStore,
    GitHubStoreError,
    GitHubUnavailable,
)

TOKEN = "test-token-not-real"
RECORDS = [
    {"post_id": "p1", "page_id": "1341329995730890", "page_name": None,
     "title": "Cats love sunny windows", "created_time": "2026-12-20T10:00:00+00:00",
     "post_type": "Photo", "permalink": "https://fb/p1", "reach": 1000,
     "impressions": None, "reactions": 50, "comments": 5, "shares": 2,
     "video_views": None},
]


def assert_raises(exc_type, fn):
    try:
        fn()
    except exc_type as exc:
        return exc
    raise AssertionError(f"expected {exc_type.__name__} to be raised")


class FakeGitHub:
    """In-memory Contents API: files dict path -> text, Contents-style
    responses, plus one-shot failure injection."""

    def __init__(self):
        self.files = {}
        self.calls = []          # (method, path, headers)
        self.put_count = 0
        self._failures = []      # (method, path_substr, mode)

    def fail_next(self, method, path_substr, mode):
        self._failures.append((method, path_substr, mode))

    def __call__(self, method, url, headers, body):
        path = url.split("/contents/", 1)[1].split("?", 1)[0]
        self.calls.append((method, path, dict(headers)))
        for i, (m, substr, mode) in enumerate(self._failures):
            if m == method and substr in path:
                del self._failures[i]
                if mode == "network":
                    raise GitHubUnavailable("Network error contacting GitHub: simulated")
                return int(mode), b'{"message": "simulated failure"}'
        if method == "GET":
            if path in self.files:
                return 200, json.dumps({
                    "content": base64.b64encode(self.files[path].encode()).decode(),
                    "sha": "fake-sha",
                }).encode()
            prefix = path.rstrip("/") + "/"
            entries = sorted({p[len(prefix):].split("/", 1)[0]
                              for p in self.files if p.startswith(prefix)})
            if entries:
                return 200, json.dumps(
                    [{"name": e, "type": "dir", "path": prefix + e} for e in entries]).encode()
            return 404, b'{"message": "Not Found"}'
        if method == "PUT":
            self.put_count += 1
            payload = json.loads(body.decode())
            if path in self.files and "sha" not in payload:
                return 422, b'{"message": "sha was not supplied"}'
            self.files[path] = base64.b64decode(payload["content"]).decode()
            return 201, b"{}"
        raise AssertionError(f"unexpected method {method}")


def _store(fake):
    return GitHubSnapshotStore("owner", "private-repo", TOKEN, transport=fake)


def _files():
    return fb.build_snapshot(RECORDS, {"filename": "export.csv"})


def test_save_and_load_roundtrip():
    fake = FakeGitHub()
    store = _store(fake)
    written = store.save_snapshot("import-000001", _files())
    assert written == ["posts.csv", "manifest.json"]  # manifest written LAST
    assert "fb-snapshots/import-000001/posts.csv" in fake.files
    loaded = store.load_snapshot("import-000001")
    records, manifest = fb.parse_snapshot(loaded)  # hash verifies end-to-end
    assert len(records) == 1 and records[0]["post_id"] == "p1"
    assert manifest["record_count"] == 1


def test_identical_resave_is_noop():
    fake = FakeGitHub()
    store = _store(fake)
    store.save_snapshot("import-000001", _files())
    puts_after_first = fake.put_count
    written = store.save_snapshot("import-000001", _files())
    assert written == [] and fake.put_count == puts_after_first


def test_conflict_protection():
    fake = FakeGitHub()
    store = _store(fake)
    store.save_snapshot("import-000001", _files())
    other = fb.build_snapshot([dict(RECORDS[0], post_id="p9", title="Different")], {"filename": "b.csv"})
    assert_raises(GitHubConflict, lambda: store.save_snapshot("import-000001", other))
    records, _ = fb.parse_snapshot(store.load_snapshot("import-000001"))
    assert records[0]["post_id"] == "p1"  # original untouched


def test_partial_write_recovery():
    fake = FakeGitHub()
    store = _store(fake)
    fake.fail_next("PUT", "manifest.json", "500")  # posts.csv lands, manifest fails
    assert_raises(GitHubUnavailable, lambda: store.save_snapshot("import-000001", _files()))
    assert "fb-snapshots/import-000001/posts.csv" in fake.files
    assert "fb-snapshots/import-000001/manifest.json" not in fake.files
    # Incomplete snapshot is refused at load, not silently half-restored.
    assert_raises(GitHubNotFound, lambda: store.load_snapshot("import-000001"))
    # Retry with the SAME content completes the snapshot safely.
    written = store.save_snapshot("import-000001", _files())
    assert written == ["manifest.json"]
    records, _ = fb.parse_snapshot(store.load_snapshot("import-000001"))
    assert len(records) == 1


def test_network_failure_leaves_nothing():
    fake = FakeGitHub()
    store = _store(fake)
    fake.fail_next("GET", "posts.csv", "network")
    assert_raises(GitHubUnavailable, lambda: store.save_snapshot("import-000001", _files()))
    assert fake.files == {}


def test_auth_failure_and_token_hygiene():
    fake = FakeGitHub()
    store = _store(fake)
    fake.fail_next("GET", "posts.csv", "401")
    exc = assert_raises(GitHubAuthError, lambda: store.save_snapshot("import-000001", _files()))
    assert TOKEN not in str(exc)
    # The token travels in the Authorization header, never in a URL.
    for method, path, headers in fake.calls:
        assert headers.get("Authorization") == f"Bearer {TOKEN}"
        assert TOKEN not in path


def test_missing_snapshot_handling():
    fake = FakeGitHub()
    store = _store(fake)
    assert store.list_snapshots() == []
    assert store.latest_snapshot() is None
    assert_raises(GitHubNotFound, lambda: store.load_snapshot("import-999999"))


def test_list_and_latest():
    fake = FakeGitHub()
    store = _store(fake)
    store.save_snapshot("import-000002", _files())
    store.save_snapshot("import-000001", _files())
    assert store.list_snapshots() == ["import-000001", "import-000002"]
    assert store.latest_snapshot() == "import-000002"


def test_corrupt_remote_manifest_rejected():
    fake = FakeGitHub()
    store = _store(fake)
    store.save_snapshot("import-000001", _files())
    fake.files["fb-snapshots/import-000001/manifest.json"] = "{corrupted"
    assert_raises(ValueError, lambda: fb.parse_snapshot(store.load_snapshot("import-000001")))


def test_race_conflict_surfaced_not_overwritten():
    fake = FakeGitHub()
    store = _store(fake)

    def racing_transport(method, url, headers, body):
        # Someone else creates posts.csv between our check and our write.
        if method == "PUT" and "posts.csv" in url and "fb-snapshots/import-000001/posts.csv" not in fake.files:
            fake.files["fb-snapshots/import-000001/posts.csv"] = "someone else's data"
        return fake(method, url, headers, body)

    racing = GitHubSnapshotStore("owner", "private-repo", TOKEN, transport=racing_transport)
    assert_raises(GitHubConflict, lambda: racing.save_snapshot("import-000001", _files()))
    assert fake.files["fb-snapshots/import-000001/posts.csv"] == "someone else's data"


def test_unsafe_names_rejected():
    store = _store(FakeGitHub())
    assert_raises(ValueError, lambda: store.save_snapshot("../evil", _files()))
    assert_raises(ValueError, lambda: store.load_snapshot("a/b"))


def test_wiring():
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    app_src = root.joinpath("app.py").read_text(encoding="utf-8")
    assert "GitHubSnapshotStore" in app_src and "github_snapshots_token" in app_src
    assert "facebook-automation-system" in app_src  # private repo only
    store_src = root.joinpath("yt_research", "github_store.py").read_text(encoding="utf-8")
    assert "streamlit" not in store_src  # module stays UI-free and testable
    assert "graph.facebook" not in store_src and "access_token" not in store_src  # no Meta API in the storage layer
    assert TOKEN not in store_src and "ghp_" not in store_src  # no embedded credentials
