"""GitHub snapshot store — durable snapshot persistence via the GitHub
Contents API (Phase 2.5a storage correction).

Mirrors LocalSnapshotStore's rules exactly, one layer up:

  * create-only writes — an existing snapshot is never overwritten;
  * re-saving identical content is a no-op;
  * different content under an existing name raises GitHubConflict;
  * files are written in a fixed order (posts.csv first, manifest.json
    LAST — a snapshot only counts as complete once its manifest exists),
    so a failed save leaves a visibly incomplete snapshot that a retry
    with the same content safely completes (partial-write recovery).

Standard library only. The HTTP transport is injectable: production uses
urllib; tests pass a fake transport, so nothing here ever needs a live
call to be verified. The access token is supplied by the caller (the app
reads it from Streamlit Secrets) and is never logged, returned or
included in error messages.
"""
import base64
import json
import urllib.error
import urllib.request

API_ROOT = "https://api.github.com"
DEFAULT_BASE_PATH = "fb-snapshots"
SNAPSHOT_FILES = ("posts.csv", "manifest.json")


class GitHubStoreError(Exception):
    """Base class for snapshot-store failures."""


class GitHubConflict(GitHubStoreError):
    """A snapshot already exists with different content (never overwritten)."""


class GitHubAuthError(GitHubStoreError):
    """The token was rejected or lacks permission for the repository."""


class GitHubUnavailable(GitHubStoreError):
    """GitHub could not be reached or returned a server error."""


class GitHubNotFound(GitHubStoreError):
    """The requested snapshot does not exist (or is incomplete)."""


def _urllib_transport(method, url, headers, body):
    """Default transport: one real HTTP request via urllib."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise GitHubUnavailable(f"Network error contacting GitHub: {exc.reason}")


class GitHubSnapshotStore:
    """Create-only snapshot storage in one GitHub repository."""

    def __init__(self, owner, repo, token, branch="main",
                 base_path=DEFAULT_BASE_PATH, transport=None,
                 snapshot_files=SNAPSHOT_FILES, label="Facebook import"):
        if not token:
            raise ValueError("A GitHub token is required.")
        files = tuple(snapshot_files or ())
        if not files:
            raise ValueError("snapshot_files must name at least one file.")
        if len(set(files)) != len(files):
            raise ValueError("snapshot_files must not contain duplicates.")
        for filename in files:
            if (not filename or "/" in filename or "\\" in filename
                    or filename in (".", "..")):
                raise ValueError(
                    "snapshot_files entries must be single safe path segments.")
        self.snapshot_files = files
        self.label = label
        self.owner = owner
        self.repo = repo
        self.branch = branch
        self.base_path = base_path.strip("/")
        self._token = token
        self._transport = transport or _urllib_transport

    # -- transport layer -------------------------------------------------
    def _request(self, method, path, payload=None):
        url = f"{API_ROOT}/repos/{self.owner}/{self.repo}/contents/{path}"
        if method == "GET":
            url += f"?ref={self.branch}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "muse-research-app-snapshots",
        }
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        status, raw = self._transport(method, url, headers, body)
        if status in (401, 403):
            raise GitHubAuthError(
                "GitHub rejected the snapshot token or it lacks Contents "
                "permission for this repository.")
        if status >= 500:
            raise GitHubUnavailable(f"GitHub returned a server error (HTTP {status}).")
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                parsed = None
        return status, parsed

    def _get_file(self, repo_path):
        """Decoded text of one file, or None when it does not exist."""
        status, parsed = self._request("GET", repo_path)
        if status == 404:
            return None
        if status != 200 or not isinstance(parsed, dict) or "content" not in parsed:
            raise GitHubUnavailable(f"Unexpected GitHub response reading {repo_path}.")
        encoded = "".join(str(parsed["content"]).split())
        return base64.b64decode(encoded).decode("utf-8")

    def _put_file(self, repo_path, text, message):
        payload = {
            "message": message,
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "branch": self.branch,
        }
        status, _ = self._request("PUT", repo_path, payload)
        if status in (200, 201):
            return
        if status in (409, 422):
            raise GitHubConflict(
                f"GitHub refused to create {repo_path} — it appeared or "
                "changed during the save. Nothing was overwritten.")
        raise GitHubUnavailable(f"Unexpected GitHub response writing {repo_path} (HTTP {status}).")

    # -- snapshot operations ----------------------------------------------
    @staticmethod
    def _check_name(name):
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise ValueError("Snapshot name must be a single safe path segment.")

    def _snapshot_path(self, name, filename):
        return f"{self.base_path}/{name}/{filename}"

    def save_snapshot(self, name, files):
        """Create snapshot `name` from {filename: text}. Idempotent for
        identical content; GitHubConflict for different content; a failure
        part-way leaves an incomplete snapshot that a retry with the same
        files completes safely."""
        self._check_name(name)
        written = []
        for filename in self.snapshot_files:
            if filename not in files:
                raise ValueError(f"Snapshot is missing {filename}.")
            path = self._snapshot_path(name, filename)
            existing = self._get_file(path)
            if existing is not None:
                if existing == files[filename]:
                    continue
                raise GitHubConflict(
                    f"Snapshot '{name}' already contains a different "
                    f"{filename} on GitHub; refusing to overwrite.")
            self._put_file(path, files[filename],
                           f"Add {self.label} snapshot {name} ({filename})")
            written.append(filename)
        return written

    def load_snapshot(self, name):
        """All configured snapshot files as {filename: text};
        GitHubNotFound when any file is missing (an incomplete snapshot
        is not a snapshot)."""
        self._check_name(name)
        files = {}
        missing = []
        for filename in self.snapshot_files:
            content = self._get_file(self._snapshot_path(name, filename))
            if content is None:
                missing.append(filename)
            else:
                files[filename] = content
        if missing:
            raise GitHubNotFound(
                f"Snapshot '{name}' is missing on GitHub: {', '.join(missing)}.")
        return files

    def load_files(self, name, filenames):
        """Exactly the named files of one snapshot as {filename: text};
        GitHubNotFound when any named file is missing. Unlike
        load_snapshot (which demands the store's full configured file
        set), this serves callers whose authority on a snapshot's
        contents is the snapshot's own manifest — e.g. state snapshots
        written before a table existed carry fewer files, and their
        manifest names precisely the files they do carry."""
        self._check_name(name)
        files = {}
        missing = []
        for filename in filenames:
            content = self._get_file(self._snapshot_path(name, filename))
            if content is None:
                missing.append(filename)
            else:
                files[filename] = content
        if missing:
            raise GitHubNotFound(
                f"Snapshot '{name}' is missing on GitHub: {', '.join(missing)}.")
        return files

    def list_snapshots(self):
        """Snapshot names in the store, sorted (oldest first)."""
        status, parsed = self._request("GET", self.base_path)
        if status == 404:
            return []
        if status != 200 or not isinstance(parsed, list):
            raise GitHubUnavailable("Unexpected GitHub response listing snapshots.")
        return sorted(entry["name"] for entry in parsed
                      if isinstance(entry, dict) and entry.get("type") == "dir")

    def latest_snapshot(self):
        names = self.list_snapshots()
        return names[-1] if names else None
