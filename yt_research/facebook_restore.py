"""Restore-All orchestration for Facebook snapshots (Phase 2.5b1).

Retrieval reuses github_store; integrity verification reuses
facebook_import.parse_snapshot (SHA-256 manifest check); persistence
reuses db.restore_fb_records (single-transaction writes). This module
adds only the sequencing:

  * discover the snapshot list;
  * skip snapshots already restored (provenance check — restoration is
    idempotent and never duplicates history);
  * load and verify every remaining snapshot BEFORE writing anything,
    classifying incomplete pairs as skipped and integrity failures as
    failed — a corrupt snapshot is never restored and never hidden;
  * order the verified snapshots by their manifests' own export times
    (the true import sequence), tie-broken by the numeric snapshot
    suffix, and restore them in that order;
  * report everything: a run with any failure or skip is reported as
    incomplete, never as a clean success.
"""
import re

from yt_research import db as research_db
from yt_research.facebook_import import parse_snapshot
from yt_research.github_store import GitHubNotFound, GitHubStoreError

RESTORE_SOURCE = "snapshot-restore"


def snapshot_provenance(name):
    return f"github:{name}"


def _order_key(item):
    name, manifest, _records = item
    exported = str(manifest.get("exported_at") or "")
    match = re.search(r"(\d+)$", name)
    number = int(match.group(1)) if match else 0
    return (exported, number, name)


def _already_restored(conn, name):
    return research_db.find_fb_import(
        conn, RESTORE_SOURCE, snapshot_provenance(name)) is not None


def _load_verified(store, name):
    """(records, manifest) for one snapshot. Raises GitHubNotFound for
    an incomplete pair, GitHubStoreError for retrieval failures and
    ValueError for integrity failures — callers classify them."""
    files = store.load_snapshot(name)
    return parse_snapshot(files)


def restore_one(store, conn, name):
    """Restore a single named snapshot (the existing individual-restore
    path, now sharing Restore All's safeguards). Returns a result dict:
    {name, status, reason, records} with status one of restored,
    already_restored, skipped, failed."""
    if _already_restored(conn, name):
        return {"name": name, "status": "already_restored", "records": 0,
                "reason": "Already restored earlier; skipped to prevent duplicate history."}
    try:
        records, manifest = _load_verified(store, name)
    except GitHubNotFound as exc:
        return {"name": name, "status": "skipped", "records": 0, "reason": str(exc)}
    except (GitHubStoreError, ValueError) as exc:
        return {"name": name, "status": "failed", "records": 0, "reason": str(exc)}
    pages = manifest.get("page_ids") or sorted({r["page_id"] for r in records})
    try:
        research_db.restore_fb_records(conn, records, ",".join(pages),
                                       snapshot_provenance(name), RESTORE_SOURCE,
                                       timestamp=manifest.get("exported_at"))
    except Exception as exc:
        return {"name": name, "status": "failed", "records": 0,
                "reason": f"Database write failed (rolled back): {exc}"}
    return {"name": name, "status": "restored", "records": len(records), "reason": ""}


def restore_all(store, conn):
    """Restore every snapshot in the store, in manifest export order.

    Returns a report dict: discovered, restored[], already_restored[],
    failed[], skipped[], total_records, operation_error, complete.
    `complete` is True only when nothing failed or was skipped."""
    report = {"discovered": 0, "restored": [], "already_restored": [],
              "failed": [], "skipped": [], "total_records": 0,
              "operation_error": None, "complete": False}
    try:
        names = store.list_snapshots()
    except GitHubStoreError as exc:
        report["operation_error"] = f"Could not list snapshots on GitHub: {exc}"
        return report
    report["discovered"] = len(names)

    verified = []
    for name in names:
        if _already_restored(conn, name):
            report["already_restored"].append(
                {"name": name, "reason": "Already restored earlier; skipped to prevent duplicate history."})
            continue
        try:
            records, manifest = _load_verified(store, name)
        except GitHubNotFound as exc:
            report["skipped"].append({"name": name, "reason": str(exc)})
            continue
        except (GitHubStoreError, ValueError) as exc:
            report["failed"].append({"name": name, "reason": str(exc)})
            continue
        verified.append((name, manifest, records))

    verified.sort(key=_order_key)
    for name, manifest, records in verified:
        pages = manifest.get("page_ids") or sorted({r["page_id"] for r in records})
        try:
            research_db.restore_fb_records(conn, records, ",".join(pages),
                                           snapshot_provenance(name), RESTORE_SOURCE,
                                           timestamp=manifest.get("exported_at"))
        except Exception as exc:
            report["failed"].append(
                {"name": name, "reason": f"Database write failed (rolled back): {exc}"})
            continue
        report["restored"].append({"name": name, "records": len(records)})
        report["total_records"] += len(records)

    report["complete"] = (not report["failed"] and not report["skipped"]
                          and report["operation_error"] is None)
    return report
