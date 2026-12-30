"""Phase 2.6a — GitHubSnapshotStore generalisation tests.

The store gained snapshot_files/label constructor parameters (defaults
preserve the Facebook behaviour exactly). Everything runs against an
in-memory fake of the GitHub Contents API; no live calls.
"""
import base64
import json

from yt_research.github_store import (
    GitHubConflict,
    GitHubNotFound,
    GitHubSnapshotStore,
)
import yt_research.state_snapshots as ss

TOKEN = "fake-token-for-tests"


def assert_raises(exc_type, fn):
    try:
        fn()
    except exc_type as exc:
        return exc
    raise AssertionError(f"expected {exc_type.__name__} to be raised")


class FakeGitHub:
    """In-memory Contents API (same contract as test_github_store's)."""

    def __init__(self):
        self.files = {}
        self.put_count = 0
        self.messages = []

    def __call__(self, method, url, headers, body):
        path = url.split("/contents/", 1)[1].split("?", 1)[0]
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
            self.messages.append(payload["message"])
            self.files[path] = base64.b64decode(payload["content"]).decode()
            return 201, b"{}"
        raise AssertionError(f"unexpected method {method}")


def _state_files():
    files = {f"{t}.json": "[]" for t in ss.TABLES}
    files["manifest.json"] = '{"schema": "state-snapshot/1"}'
    return files


def test_default_configuration_is_facebook():
    store = GitHubSnapshotStore("o", "r", TOKEN, transport=FakeGitHub())
    assert store.snapshot_files == ("posts.csv", "manifest.json")
    assert store.label == "Facebook import"
    assert store.base_path == "fb-snapshots"


def test_facebook_commit_message_unchanged():
    fake = FakeGitHub()
    store = GitHubSnapshotStore("o", "r", TOKEN, transport=fake)
    store.save_snapshot("import-000001", {"posts.csv": "a,b", "manifest.json": "{}"})
    assert fake.messages[0] == "Add Facebook import snapshot import-000001 (posts.csv)"
    assert fake.messages[-1] == "Add Facebook import snapshot import-000001 (manifest.json)"


def test_multi_file_state_roundtrip_via_store():
    fake = FakeGitHub()
    store = ss.make_store("o", "private-repo", TOKEN, transport=fake)
    assert store.base_path == "state-snapshots"
    assert store.snapshot_files == ss.SNAPSHOT_FILES
    assert len(store.snapshot_files) == 10  # nine tables + manifest (2.6c)
    written = store.save_snapshot("state-000001", _state_files())
    assert written[-1] == "manifest.json"  # manifest still written LAST
    assert len(written) == 10
    assert "state-snapshots/state-000001/quota_ledger.json" in fake.files
    assert all("App state snapshot" in m for m in fake.messages)
    loaded = store.load_snapshot("state-000001")
    assert loaded == _state_files()


def test_custom_file_set_missing_payload_file_rejected():
    store = ss.make_store("o", "private-repo", TOKEN, transport=FakeGitHub())
    files = _state_files()
    del files["quota_ledger.json"]
    exc = assert_raises(ValueError, lambda: store.save_snapshot("state-000001", files))
    assert "quota_ledger.json" in str(exc)


def test_custom_file_set_incomplete_on_load_rejected():
    fake = FakeGitHub()
    store = ss.make_store("o", "private-repo", TOKEN, transport=fake)
    store.save_snapshot("state-000001", _state_files())
    del fake.files["state-snapshots/state-000001/videos.json"]
    exc = assert_raises(GitHubNotFound, lambda: store.load_snapshot("state-000001"))
    assert "videos.json" in str(exc)


def test_custom_file_set_conflict_preserved():
    fake = FakeGitHub()
    store = ss.make_store("o", "private-repo", TOKEN, transport=fake)
    store.save_snapshot("state-000001", _state_files())
    changed = _state_files()
    changed["runs.json"] = '[{"run_id": 9}]'
    assert_raises(GitHubConflict, lambda: store.save_snapshot("state-000001", changed))


def test_invalid_snapshot_files_config_rejected():
    assert_raises(ValueError, lambda: GitHubSnapshotStore(
        "o", "r", TOKEN, transport=FakeGitHub(), snapshot_files=()))
    assert_raises(ValueError, lambda: GitHubSnapshotStore(
        "o", "r", TOKEN, transport=FakeGitHub(), snapshot_files=("a/b.json",)))
    assert_raises(ValueError, lambda: GitHubSnapshotStore(
        "o", "r", TOKEN, transport=FakeGitHub(), snapshot_files=("x.json", "x.json")))
