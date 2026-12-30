"""Phase 2.6d — repository-channel triggers, commands and job execution.

Implements the FINAL Phase 2.6d technical design (30 Dec 2026):

- Muse (or Muhammad) files small JSON trigger/command documents into
  the PRIVATE facebook-automation-system repo under job-triggers/.
  The app — the sole executor — processes them when its Jobs page is
  opened. A file's presence in that repo is the authentication: only a
  holder of write access to the private repo could have filed it (see
  the design's trust table). The files contain no secrets.
- Validation is strict and ordered (structure, timing, stored-cadence
  window match, kind scope). The app trusts its own stored job records,
  never the file, for what may run.
- Execution claims are atomic: one BEGIN IMMEDIATE transaction on a
  dedicated connection wraps the duplicate check, the manual-run
  equivalence check and the execution-row insertion, and commits BEFORE
  any research fetch begins. No transaction is held during fetching.
- Duplicate prevention is three-layered: single-use nonces (result
  files), the execution-window ledger guard, and manual-run equivalence
  (profile + mode + normalised parameters + window; an equivalent run
  in progress defers the scheduled execution).
- News Lane is excluded from this phase: such jobs cannot be enabled
  or executed here.

The engine is transport- and fetch-agnostic: the GitHub file access is
a small injectable client (RepoFiles) and the research execution is a
callable supplied by the caller (app.py wires the real flows; tests
inject stubs). Standard library only.
"""
import base64
import json
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import yt_research.db as research_db

API_ROOT = "https://api.github.com"
OWNER = "mksaicreation-design"
REPO = "facebook-automation-system"
BASE = "job-triggers"
PENDING_DIR = f"{BASE}/pending"
COMMANDS_DIR = f"{BASE}/commands"
RESULTS_DIR = f"{BASE}/results"

MAX_VALIDITY = timedelta(minutes=30)
CLOCK_SKEW = timedelta(minutes=5)
EXECUTABLE_KINDS = ("standard_research", "competitor_cycle")


class QuotaRefused(Exception):
    """Raised by an executor when the quota guard refuses the run."""


class RepoConflict(Exception):
    """A create-only repo write found different existing content."""


# --------------------------------------------------------------------------
# Repository file channel
# --------------------------------------------------------------------------

def _urllib_transport(method, url, headers, body):
    request = urllib.request.Request(url, data=body, headers=headers,
                                     method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error contacting GitHub: {exc.reason}")


class RepoFiles:
    """Minimal GitHub Contents-API file access for one repo, scoped to
    listing, reading and create-only writing of small JSON documents.
    The token is supplied by the caller and never logged."""

    def __init__(self, owner, repo, token, transport=None):
        if not token:
            raise ValueError("A GitHub token is required.")
        self.owner = owner
        self.repo = repo
        self._token = token
        self._transport = transport or _urllib_transport

    def _request(self, method, path, payload=None):
        url = f"{API_ROOT}/repos/{self.owner}/{self.repo}/contents/{path}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        }
        body = json.dumps(payload).encode() if payload is not None else None
        status, raw = self._transport(method, url, headers, body)
        parsed = json.loads(raw.decode()) if raw else None
        return status, parsed

    def list_names(self, dir_path):
        """File names directly under dir_path; [] when it does not exist."""
        status, parsed = self._request("GET", dir_path)
        if status == 404:
            return []
        if status != 200 or not isinstance(parsed, list):
            raise RuntimeError(f"GitHub listing failed for {dir_path}: {status}")
        return sorted(e["name"] for e in parsed if e.get("type") == "file")

    def read(self, path):
        """File text, or None when absent."""
        status, parsed = self._request("GET", path)
        if status == 404:
            return None
        if status != 200 or not isinstance(parsed, dict):
            raise RuntimeError(f"GitHub read failed for {path}: {status}")
        return base64.b64decode(parsed["content"]).decode()

    def create(self, path, text, message):
        """Create-only write. Identical existing content is a no-op;
        different content raises RepoConflict (never overwritten)."""
        existing = self.read(path)
        if existing is not None:
            if existing == text:
                return
            raise RepoConflict(f"{path} already exists with different content.")
        payload = {
            "message": message,
            "content": base64.b64encode(text.encode()).decode(),
        }
        status, _parsed = self._request("PUT", path, payload)
        if status not in (200, 201):
            raise RuntimeError(f"GitHub create failed for {path}: {status}")


def make_repo_files(token, transport=None):
    return RepoFiles(OWNER, REPO, token, transport=transport)


# --------------------------------------------------------------------------
# Time, cadence and windows (all UTC)
# --------------------------------------------------------------------------

def _parse_ts(value):
    """ISO-8601 UTC timestamp -> aware datetime, or None."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _fmt(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def weekly_window(cadence, now):
    """(window_start, window_end_exclusive, scheduled_dt) for a weekly
    cadence at `now`. The window is the ISO week (Monday 00:00:00 UTC
    to the next Monday 00:00:00 UTC, exclusive); cadence['weekday']
    (Monday=0) names the day inside it and cadence['time_utc'] the
    time of day."""
    monday = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)
    start = monday
    end = monday + timedelta(days=7)
    hour, minute = (int(p) for p in cadence.get("time_utc", "10:00").split(":"))
    scheduled = monday + timedelta(days=int(cadence.get("weekday", 0)),
                                   hours=hour, minutes=minute)
    return start, end, scheduled


def cadence_window(cadence, now):
    """The job's current window for its cadence type, or None for
    manual-only jobs (no cadence)."""
    if not cadence or cadence.get("type") != "weekly":
        return None
    return weekly_window(cadence, now)


def next_execution_info(conn, job, now):
    """(next_dt_iso, last_outcome) for display: the next scheduled time
    that has no terminal execution yet, and the latest execution's
    status for the job."""
    rows = research_db.list_executions(conn, job_id=job["job_id"], limit=1)
    last = rows[0]["status"] if rows else None
    cadence = _job_cadence(job)
    window = cadence_window(cadence, now) if cadence else None
    if window is None:
        return None, last
    start, end, scheduled = window
    if research_db.has_execution_in_window(conn, job["job_id"],
                                           _fmt(start), _fmt(end)):
        _s2, _e2, next_scheduled = weekly_window(cadence, end)
        return _fmt(next_scheduled), last
    return _fmt(scheduled), last


# --------------------------------------------------------------------------
# Document validation
# --------------------------------------------------------------------------

def _load_doc(text):
    try:
        doc = json.loads(text)
    except (ValueError, TypeError):
        return None, "malformed_json"
    if not isinstance(doc, dict):
        return None, "malformed_json"
    return doc, None


def _validate_timing(doc, now):
    """The design's timing rules. Returns a reason string or None."""
    nonce = doc.get("nonce")
    if not isinstance(nonce, str) or len(nonce) < 8:
        return "bad_nonce"
    issued = _parse_ts(doc.get("issued_at"))
    expires = _parse_ts(doc.get("expires_at"))
    if issued is None or expires is None:
        return "bad_timestamps"
    if issued > now + CLOCK_SKEW:
        return "issued_in_future"
    if expires <= issued:
        return "bad_interval"
    if expires - issued > MAX_VALIDITY:
        return "validity_too_long"
    if now > expires:
        return "expired"
    return None


def _validate_trigger_window(doc, job, now):
    """The trigger's window must equal the window recomputed from the
    STORED cadence. Returns a reason string or None."""
    cadence = _job_cadence(job)
    window = cadence_window(cadence, now) if cadence else None
    if window is None:
        return "job_has_no_cadence"
    start, end, _scheduled = window
    t_start = _parse_ts(doc.get("window_start"))
    t_end = _parse_ts(doc.get("window_end"))
    if t_start is None or t_end is None or t_start >= t_end:
        return "bad_window"
    # File format names the last second of the window; the canonical
    # internal bound is the next Monday 00:00:00 (exclusive).
    if t_start != start or t_end not in (end - timedelta(seconds=1), end):
        return "window_mismatch"
    return None


def _job_params(job):
    try:
        return json.loads(job["params_json"])
    except (ValueError, TypeError):
        return {}


def _job_cadence(job):
    try:
        return json.loads(job["cadence_json"])
    except (ValueError, TypeError):
        return {}


# --------------------------------------------------------------------------
# Manual-run equivalence
# --------------------------------------------------------------------------

def _norm_keywords(keywords):
    return {" ".join(str(k).split()) for k in (keywords or [])}


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def run_keywords(conn, run_id):
    rows = conn.execute(
        "SELECT DISTINCT keyword FROM video_snapshots WHERE run_id = ?",
        (run_id,)).fetchall()
    return {r[0] for r in rows if r[0]}


def params_equivalent(job, run_params, run_kw):
    """True only when a manual run is PROVABLY equivalent to the job:
    same mode, same research-defining parameters, same keyword set
    (as evidenced by the run's stored snapshots). A run whose keywords
    cannot be evidenced is never treated as equivalent (safe side)."""
    job_params = _job_params(job)
    kind = job["kind"]
    if kind == "standard_research":
        if run_params.get("mode") == "competitor":
            return False
        for field in ("days", "max_per_keyword", "max_subscribers",
                      "min_views"):
            if _num(run_params.get(field)) != _num(job_params.get(field)):
                return False
        for field in ("region", "language", "include_hidden_subscribers"):
            if run_params.get(field) != job_params.get(field):
                return False
        if not run_kw:
            return False
        return _norm_keywords(run_kw) == _norm_keywords(
            job_params.get("keywords"))
    if kind == "competitor_cycle":
        if run_params.get("mode") != "competitor":
            return False
        job_channels = {c.get("channel_id") for c in
                        job_params.get("channels", [])}
        if set(run_params.get("channels", [])) != job_channels:
            return False
        return (_num(run_params.get("videos_per_channel"))
                == _num(job_params.get("videos_per_channel")))
    return False


def _runs_in_window(conn, profile_key, start, end):
    rows = conn.execute(
        "SELECT run_id, params_json, status FROM runs"
        " WHERE profile_key = ? AND started_at >= ? AND started_at < ?"
        " ORDER BY run_id",
        (profile_key, _fmt(start), _fmt(end))).fetchall()
    out = []
    for run_id, params_json, status in rows:
        try:
            params = json.loads(params_json)
        except (ValueError, TypeError):
            params = {}
        out.append({"run_id": run_id, "params": params, "status": status})
    return out


# --------------------------------------------------------------------------
# The atomic claim
# --------------------------------------------------------------------------

def claim_execution(db_path, job, window, now, trigger_source="claude_scheduler"):
    """Atomically claim (job, window) for execution.

    One BEGIN IMMEDIATE transaction on a dedicated connection (10s busy
    timeout) wraps: the ledger duplicate check, the manual-run
    equivalence check, and — when clear — the execution-row insertion.
    The transaction commits BEFORE any fetch; nothing is held during
    research. Returns a dict with outcome:
      claimed            {execution_id}
      duplicate          (a non-cancelled execution already exists)
      satisfied_by_manual{run_id}  (execution row recorded as
                          skipped_duplicate, linked to the manual run)
      deferred           (an equivalent manual run is in progress;
                          nothing was written)
      contention         (busy timeout / database unreachable; nothing
                          was written and nothing may execute)
    """
    start, end, _scheduled = window
    job_id = job["job_id"]
    conn = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        if research_db.has_execution_in_window(conn, job_id,
                                               _fmt(start), _fmt(end)):
            conn.execute("COMMIT")
            return {"outcome": "duplicate"}
        runs = _runs_in_window(conn, job["profile_key"], start, end)
        for run in runs:
            if not params_equivalent(job, run["params"],
                                     run_keywords(conn, run["run_id"])):
                continue
            if run["status"] == "running":
                conn.execute("ROLLBACK")
                return {"outcome": "deferred", "run_id": run["run_id"]}
            if run["status"] == "complete":
                eid = research_db.record_execution(conn, job_id,
                                                   trigger_source)
                research_db.finish_execution(
                    conn, eid, "skipped_duplicate", run_id=run["run_id"])
                if conn.in_transaction:
                    conn.execute("COMMIT")
                return {"outcome": "satisfied_by_manual",
                        "run_id": run["run_id"], "execution_id": eid}
        eid = research_db.record_execution(conn, job_id, trigger_source)
        research_db.start_execution(conn, eid)
        if conn.in_transaction:
            conn.execute("COMMIT")
        return {"outcome": "claimed", "execution_id": eid}
    except sqlite3.OperationalError:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return {"outcome": "contention"}
    finally:
        conn.close()


def _ordered_docs(files, dir_path, prefix):
    """(name, text, doc) for each channel file, ordered by the
    document's issued_at (then nonce) — channel files are applied in
    the order they were ISSUED, never in filename order (UUID names
    carry no chronology; a create must land before its enable even
    when the enable's filename sorts first). Unparseable documents
    sort last, in filename order, and are rejected on validation."""
    items = []
    for name in files.list_names(dir_path):
        if not name.startswith(prefix) or not name.endswith(".json"):
            continue
        text = files.read(f"{dir_path}/{name}")
        doc, _err = _load_doc(text)
        issued = _parse_ts((doc or {}).get("issued_at"))
        nonce = (doc or {}).get("nonce") or name
        items.append((issued or datetime.max.replace(
            tzinfo=timezone.utc), str(nonce), name, text, doc))
    items.sort(key=lambda t: (t[0], t[1], t[2]))
    return [(name, text, doc) for _i, _n, name, text, doc in items]


# --------------------------------------------------------------------------
# Processing engine (triggers + commands)
# --------------------------------------------------------------------------

def _write_result(files, nonce, result):
    result = dict(result)
    result["processed_at"] = _fmt(datetime.now(timezone.utc))
    files.create(f"{RESULTS_DIR}/{nonce}.json",
                 json.dumps(result, indent=2),
                 f"Phase 2.6d result {nonce}")


def _already_processed(files, nonce):
    return files.read(f"{RESULTS_DIR}/{nonce}.json") is not None


def _missed_previous_window(conn, job, cadence, now):
    """True when the window before the current one has no terminal
    execution — the D3 catch-up signal (reported, executed once via the
    current window's trigger; never piled up)."""
    if not cadence or cadence.get("type") != "weekly":
        return False
    start, _end, _sched = weekly_window(cadence, now)
    prev_start = start - timedelta(days=7)
    return not research_db.has_execution_in_window(
        conn, job["job_id"], _fmt(prev_start), _fmt(start))


def process_triggers(conn, db_path, files, now, execute):
    """Process every pending trigger once. `execute(job)` performs the
    research for a claimed job and returns (run_id, quota_cost); it
    raises QuotaRefused for a guard refusal. Returns result dicts."""
    results = []
    for name, text, doc in _ordered_docs(files, PENDING_DIR, "trigger-"):
        err = None if doc is not None else "malformed_json"
        nonce = (doc or {}).get("nonce") or name[len("trigger-"):-len(".json")]
        if err:
            results.append({"nonce": nonce, "outcome": f"rejected:{err}"})
            _write_result(files, nonce, results[-1] | {"type": "execute"})
            continue
        if _already_processed(files, nonce):
            continue  # replay: single-use nonce already consumed
        base = {"nonce": nonce, "type": "execute",
                "job_key": doc.get("job_key")}
        reason = _validate_timing(doc, now)
        if reason:
            results.append(base | {"outcome": f"rejected:{reason}"})
            _write_result(files, nonce, results[-1])
            continue
        if doc.get("type") != "execute":
            results.append(base | {"outcome": "rejected:bad_type"})
            _write_result(files, nonce, results[-1])
            continue
        job = research_db.get_job(conn, doc.get("job_key") or "")
        if job is None:
            results.append(base | {"outcome": "rejected:unknown_job"})
            _write_result(files, nonce, results[-1])
            continue
        reason = _validate_trigger_window(doc, job, now)
        if reason:
            results.append(base | {"outcome": f"rejected:{reason}"})
            _write_result(files, nonce, results[-1])
            continue
        if job["kind"] not in EXECUTABLE_KINDS:
            results.append(base | {"outcome": "refused_postponed"})
            _write_result(files, nonce, results[-1])
            continue
        cadence = _job_cadence(job)
        start, end, scheduled = cadence_window(cadence, now)
        if not job["enabled"]:
            eid = research_db.record_execution(conn, job["job_id"],
                                               "claude_scheduler")
            research_db.finish_execution(conn, eid, "skipped_disabled")
            results.append(base | {"outcome": "skipped_disabled",
                                   "execution_id": eid})
            _write_result(files, nonce, results[-1])
            continue
        if now < scheduled:
            results.append(base | {"outcome": "not_due"})
            _write_result(files, nonce, results[-1])
            continue
        claim = claim_execution(db_path, job, (start, end, scheduled), now)
        outcome = claim["outcome"]
        if outcome == "duplicate":
            eid = research_db.record_execution(conn, job["job_id"],
                                               "claude_scheduler")
            research_db.finish_execution(conn, eid, "skipped_duplicate")
            results.append(base | {"outcome": "skipped_duplicate",
                                   "execution_id": eid})
            _write_result(files, nonce, results[-1])
            continue
        if outcome == "satisfied_by_manual":
            results.append(base | {"outcome": "skipped_duplicate",
                                   "via": "manual_run",
                                   "run_id": claim["run_id"],
                                   "execution_id": claim["execution_id"]})
            _write_result(files, nonce, results[-1])
            continue
        if outcome == "deferred":
            results.append(base | {"outcome": "deferred_running_equivalent",
                                   "run_id": claim["run_id"]})
            _write_result(files, nonce, results[-1])
            continue
        if outcome == "contention":
            results.append(base | {"outcome": "claim_contention"})
            _write_result(files, nonce, results[-1])
            continue
        # Claimed: the claim transaction has committed; fetch now.
        eid = claim["execution_id"]
        catch_up = _missed_previous_window(conn, job, cadence, now)
        try:
            run_id, quota_cost = execute(job)
            research_db.finish_execution(conn, eid, "complete",
                                         run_id=run_id,
                                         quota_cost=quota_cost)
            results.append(base | {"outcome": "executed",
                                   "execution_id": eid, "run_id": run_id,
                                   "quota_cost": quota_cost,
                                   "catch_up": catch_up})
        except QuotaRefused as exc:
            research_db.finish_execution(conn, eid, "skipped_quota")
            results.append(base | {"outcome": "skipped_quota",
                                   "execution_id": eid,
                                   "detail": str(exc)})
        except Exception as exc:  # research failure: recorded, never retried
            research_db.finish_execution(conn, eid, "error")
            results.append(base | {"outcome": "error",
                                   "execution_id": eid,
                                   "detail": type(exc).__name__})
        _write_result(files, nonce, results[-1])
    return results


def process_commands(conn, files, now):
    """Apply pending management commands (create / enable / disable).
    Every job is created DISABLED (the db helper enforces it); enabling
    a news_lane job is refused (excluded from this phase)."""
    results = []
    for name, text, doc in _ordered_docs(files, COMMANDS_DIR, "command-"):
        err = None if doc is not None else "malformed_json"
        nonce = (doc or {}).get("nonce") or name[len("command-"):-len(".json")]
        if err:
            results.append({"nonce": nonce, "outcome": f"rejected:{err}"})
            _write_result(files, nonce, results[-1] | {"type": "command"})
            continue
        if _already_processed(files, nonce):
            continue
        base = {"nonce": nonce, "type": "command",
                "command": doc.get("type"), "job_key": doc.get("job_key")}
        reason = _validate_timing(doc, now)
        if reason:
            results.append(base | {"outcome": f"rejected:{reason}"})
            _write_result(files, nonce, results[-1])
            continue
        ctype = doc.get("type")
        try:
            if ctype == "create":
                job_id = research_db.create_job(
                    conn, doc["job_key"], doc["kind"], doc["profile_key"],
                    doc.get("params") or {}, doc.get("cadence") or {},
                    created_by=doc.get("created_by") or "command",
                    notes=doc.get("notes") or "")
                results.append(base | {"outcome": "created_disabled",
                                       "job_id": job_id})
            elif ctype in ("enable", "disable"):
                job = research_db.get_job(conn, doc.get("job_key") or "")
                if job is None:
                    results.append(base | {"outcome": "rejected:unknown_job"})
                elif ctype == "enable" and job["kind"] == "news_lane":
                    results.append(base | {
                        "outcome": "rejected:news_lane_excluded"})
                else:
                    research_db.set_job_enabled(
                        conn, job["job_id"], ctype == "enable")
                    results.append(base | {
                        "outcome": "enabled" if ctype == "enable"
                        else "disabled"})
            else:
                results.append(base | {"outcome": "rejected:bad_type"})
        except (ValueError, KeyError) as exc:
            results.append(base | {"outcome": "rejected:invalid",
                                   "detail": str(exc)[:200]})
        _write_result(files, nonce, results[-1])
    return results
