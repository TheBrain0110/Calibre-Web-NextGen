# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""Admin endpoints for checking and updating fanfic EPUBs.

Runs are ordinary worker tasks, so progress and cancellation stay visible
through /api/v1/tasks and /api/v1/tasks/<id>/cancel. These views only queue a
run, list candidates with their cached check result, and expose every run's
per-book results — several runs may be queued at once and each keeps its own
status.
"""

from flask import jsonify, request

from . import api_v1
from .. import logger
from ..cw_login import current_user
from ..usermanagement import login_required_if_no_ano
from ..services import fanfic_updates
from ..services.worker import WorkerThread
from ..tasks.fanfic_update import TaskFanficUpdate

log = logger.create()


def _err(code, message, status):
    return jsonify({"error": {"code": code, "message": message}}), status


def _require_admin():
    if not current_user.is_authenticated or current_user.is_anonymous:
        return _err("unauthorized", "You must be signed in", 401)
    if not current_user.role_admin():
        return _err("forbidden", "Admin access required", 403)
    return None


def _fanfic_tasks():
    """Every fanfic run the worker still knows about, oldest first."""
    return [
        task for __, __, __, task, __ in WorkerThread.get_instance().tasks
        if isinstance(task, TaskFanficUpdate)
    ]


def _task_payload(task):
    return {
        "task_id": str(task.id),
        "mode": getattr(task, "mode", fanfic_updates.MODE_CHECK),
        "status": task.stat,
        "progress": task.progress,
        "message": str(task.message or ""),
        "error": str(task.error) if task.error else "",
        "processed": int(getattr(task, "processed", 0)),
        "total": int(getattr(task, "total", 0)),
        "counts": {
            "updated": int(getattr(task, "updated", 0)),
            "unchanged": int(getattr(task, "unchanged", 0)),
            "unsupported": int(getattr(task, "unsupported", 0)),
            "failed": int(getattr(task, "failed", 0)),
            "from_cache": int(getattr(task, "from_cache", 0)),
        },
        "results": list(getattr(task, "results", [])),
    }


def _runs_payload():
    return [_task_payload(task) for task in reversed(_fanfic_tasks())]


def _cache_payload(candidate):
    """The cached check result for a candidate, or ``None``."""
    entry = fanfic_updates.read_cache_entry(candidate.book_id)
    if not entry:
        return None
    return {
        "status": entry.get("status"),
        "message": entry.get("message") or "",
        "fetched_at": entry.get("fetched_at"),
        "has_epub": bool(entry.get("has_epub")),
        "current": fanfic_updates.cache_entry_is_current(entry, candidate.epub_path),
    }


def _candidate_payload(candidate, results_by_book):
    result = results_by_book.get(candidate.book_id)
    return {
        "book_id": candidate.book_id,
        "title": candidate.title,
        "site": candidate.site,
        "has_epub": bool(candidate.epub_path),
        "last_result": result,
        "cache": _cache_payload(candidate),
    }


def _results_by_book():
    """Latest per-book result across every run, newest run wins."""
    results = {}
    for task in _fanfic_tasks():
        for result in getattr(task, "results", []):
            book_id = result.get("book_id")
            if book_id is not None:
                results[int(book_id)] = result
    return results


@api_v1.route("/admin/fanfic-updates")
@login_required_if_no_ano
def admin_fanfic_updates():
    """Candidates with their cached check result, plus every run."""
    guard = _require_admin()
    if guard:
        return guard

    try:
        candidates = fanfic_updates.find_fanfic_candidates()
    except Exception as error:
        log.error_or_exception("Could not list fanfic update candidates: %s", error)
        return _err("library_unavailable", "Could not read the Calibre library", 503)

    results_by_book = _results_by_book()
    return jsonify({
        "items": [_candidate_payload(item, results_by_book) for item in candidates],
        "runs": _runs_payload(),
    })


@api_v1.route("/admin/fanfic-updates/runs/<task_id>")
@login_required_if_no_ano
def admin_fanfic_update_run(task_id):
    """One run's status and results."""
    guard = _require_admin()
    if guard:
        return guard
    for task in reversed(_fanfic_tasks()):
        if str(task.id) == str(task_id):
            return jsonify({"run": _task_payload(task)})
    return _err("not_found", "Fanfic update run not found", 404)


@api_v1.route("/admin/fanfic-updates/run", methods=["POST"])
@login_required_if_no_ano
def admin_fanfic_update_run_start():
    """Queue a ``check`` or ``update`` run for all or the selected books.

    Runs are queued, not rejected: several checks can wait behind each other
    and each keeps its own status.
    """
    guard = _require_admin()
    if guard:
        return guard

    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode") or fanfic_updates.MODE_CHECK).strip().lower()
    if mode not in fanfic_updates.MODES:
        return _err("invalid_request", "mode must be 'check' or 'update'", 400)

    raw_book_ids = data.get("book_ids")
    book_ids = None
    if raw_book_ids is not None:
        if not isinstance(raw_book_ids, list):
            return _err("invalid_request", "book_ids must be a list", 400)
        book_ids = []
        for raw in raw_book_ids:
            try:
                book_id = int(raw)
            except (TypeError, ValueError):
                return _err("invalid_request", "book_ids must contain integers", 400)
            if book_id > 0 and book_id not in book_ids:
                book_ids.append(book_id)
        if not book_ids:
            return _err("invalid_request", "Select at least one book", 400)

    task = TaskFanficUpdate(book_ids=book_ids, mode=mode)
    WorkerThread.add(current_user.name, task)
    return jsonify({
        "success": True,
        "queued": True,
        "mode": mode,
        "task_id": str(task.id),
    }), 202
