# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""Admin endpoints for checking and updating fanfic EPUBs.

The work itself runs on the existing worker queue, so progress and cancellation
stay visible through /api/v1/tasks and /api/v1/tasks/<id>/cancel. These views
only start a run, list candidates, and expose the latest run's per-book results.
"""

from flask import jsonify, request

from . import api_v1
from .. import logger
from ..cw_login import current_user
from ..usermanagement import login_required_if_no_ano
from ..services import fanfic_updates
from ..services.worker import (STAT_CANCELLED, STAT_ENDED, STAT_FAIL,
                               STAT_FINISH_SUCCESS, WorkerThread)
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
    return [
        task for __, __, __, task, __ in WorkerThread.get_instance().tasks
        if isinstance(task, TaskFanficUpdate)
    ]


def _latest_task():
    tasks = _fanfic_tasks()
    return tasks[-1] if tasks else None


def _active_task():
    for task in reversed(_fanfic_tasks()):
        if task.stat not in (STAT_FAIL, STAT_FINISH_SUCCESS, STAT_ENDED, STAT_CANCELLED):
            return task
    return None


def _task_payload(task):
    if task is None:
        return None
    return {
        "task_id": str(task.id),
        "status": task.stat,
        "progress": task.progress,
        "message": str(task.message or ""),
        "error": str(task.error) if task.error else "",
        "force": bool(getattr(task, "force", False)),
        "processed": int(getattr(task, "processed", 0)),
        "total": int(getattr(task, "total", 0)),
        "counts": {
            "updated": int(getattr(task, "updated", 0)),
            "unchanged": int(getattr(task, "unchanged", 0)),
            "unsupported": int(getattr(task, "unsupported", 0)),
            "failed": int(getattr(task, "failed", 0)),
        },
        "results": list(getattr(task, "results", [])),
    }


def _candidate_payload(candidate, results_by_book):
    result = results_by_book.get(candidate.book_id)
    return {
        "book_id": candidate.book_id,
        "title": candidate.title,
        "site": candidate.site,
        "has_epub": bool(candidate.epub_path),
        "last_result": result,
    }


def _results_by_book(task):
    return {
        int(result["book_id"]): result
        for result in getattr(task, "results", [])
        if result.get("book_id") is not None
    }


@api_v1.route("/admin/fanfic-updates")
@login_required_if_no_ano
def admin_fanfic_updates():
    """Candidate books plus the latest run's per-book state."""
    guard = _require_admin()
    if guard:
        return guard

    try:
        candidates = fanfic_updates.find_fanfic_candidates()
    except Exception as error:
        log.error_or_exception("Could not list fanfic update candidates: %s", error)
        return _err("library_unavailable", "Could not read the Calibre library", 503)

    task = _latest_task()
    results_by_book = _results_by_book(task)
    return jsonify({
        "items": [_candidate_payload(item, results_by_book) for item in candidates],
        "last_run": _task_payload(task),
    })


@api_v1.route("/admin/fanfic-updates/runs/<task_id>")
@login_required_if_no_ano
def admin_fanfic_update_run(task_id):
    """One run's status and results, for polling after POST /run."""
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
    """Queue a check (``force`` false) or forced update for all/selected books."""
    guard = _require_admin()
    if guard:
        return guard

    data = request.get_json(silent=True) or {}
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

    active = _active_task()
    if active is not None:
        return jsonify({
            "success": True,
            "queued": False,
            "already_running": True,
            "task_id": str(active.id),
        })

    task = TaskFanficUpdate(book_ids=book_ids, force=bool(data.get("force")))
    WorkerThread.add(current_user.name, task)
    return jsonify({
        "success": True,
        "queued": True,
        "task_id": str(task.id),
    }), 202
