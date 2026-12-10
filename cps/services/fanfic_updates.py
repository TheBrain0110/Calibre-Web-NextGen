# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""FanFicFare candidate discovery and headless plugin execution.

The Calibre FanFicFare plugin rewrites the EPUB in place. Only books that
identify a supported fanfic host (through a ``url`` identifier) or carry the
``FanFiction`` / ``Serial`` tag are candidates. Everything here is deliberately
free of Flask request state so the background task can call it on WorkerThread.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
from collections import namedtuple
from urllib.parse import urlsplit

from .. import config

# Canonical host -> label. A book may use a subdomain (e.g.
# forums.spacebattles.com), so matching is by exact host or a dotted suffix.
SUPPORTED_FANFIC_HOSTS = (
    ("sufficientvelocity.com", "Sufficient Velocity"),
    ("spacebattles.com", "SpaceBattles"),
    ("questionablequesting.com", "Questionable Questing"),
    ("archiveofourown.org", "Archive of Our Own"),
    ("fanfiction.net", "FanFiction.net"),
    ("royalroad.com", "Royal Road"),
)

FANFIC_TAGS = frozenset({"fanfiction", "serial"})

STATUS_UPDATED = "updated"
STATUS_UNCHANGED = "unchanged"
STATUS_UNSUPPORTED = "unsupported"
STATUS_FAILED = "failed"

DEFAULT_UPDATE_TIMEOUT_SECONDS = 300

FanficCandidate = namedtuple("FanficCandidate", "book_id title epub_path site")
PluginOutput = namedtuple("PluginOutput", "status message")

_UNSUPPORTED_MARKERS = (
    "calibre.web.automate.recipes",
    "no module named 'calibre.web.automate",
    'no module named "calibre.web.automate',
)
_UNCHANGED_MARKERS = (
    "more than source",
    "no new chapters",
    "already up to date",
    "already up-to-date",
    "not updating",
)
_CHAPTERS_COMPARISON = re.compile(
    r"contains\s+(\d+)\s+chapters?,\s*more than source:\s*(\d+)", re.IGNORECASE)


def fanfic_site_for_url(url):
    """Return the supported site label named by ``url``, or ``None``."""
    try:
        hostname = (urlsplit(url or "").hostname or "").strip().lower().rstrip(".")
    except (TypeError, ValueError):
        return None
    if not hostname:
        return None
    for host, label in SUPPORTED_FANFIC_HOSTS:
        if hostname == host or hostname.endswith("." + host):
            return label
    return None


def fanfic_site_for_book(book):
    """Return the site label for a book's supported URL or fanfic tag."""
    for identifier in getattr(book, "identifiers", None) or ():
        if (getattr(identifier, "type", "") or "").strip().lower() != "url":
            continue
        site = fanfic_site_for_url(getattr(identifier, "val", ""))
        if site:
            return site

    for tag in getattr(book, "tags", None) or ():
        name = (getattr(tag, "name", "") or "").strip().lower()
        if name in FANFIC_TAGS:
            return "FanFiction tag" if name == "fanfiction" else "Serial tag"
    return None


def epub_path_for_book(book, library_path):
    """Return the book's EPUB path, or ``None`` when it has no EPUB format."""
    for data in getattr(book, "data", None) or ():
        if (getattr(data, "format", "") or "").upper() != "EPUB":
            continue
        name = (getattr(data, "name", "") or "").strip()
        if not name:
            continue
        book_path = (getattr(book, "path", "") or "").strip()
        return os.path.join(library_path, book_path, name + ".epub")
    return None


def select_candidates(books, library_path):
    """Map matching ORM-like books to :class:`FanficCandidate` rows."""
    candidates = []
    for book in books:
        site = fanfic_site_for_book(book)
        if not site:
            continue
        candidates.append(FanficCandidate(
            book_id=int(book.id),
            title=getattr(book, "title", "") or "",
            epub_path=epub_path_for_book(book, library_path),
            site=site,
        ))
    return candidates


def find_fanfic_candidates(session=None, library_path=None):
    """Query the Calibre library and return fanfic update candidates.

    Only books with a ``url`` identifier or a ``FanFiction``/``Serial`` tag are
    loaded, so the eager relationships on :class:`cps.db.Books` do not make
    this scan proportional to the whole library.
    """
    from .. import db

    if session is None:
        from .. import calibre_db
        calibre_db.ensure_session()
        session = calibre_db.session
    if library_path is None:
        library_path = config.get_book_path()

    url_book_ids = {
        row[0] for row in session.query(db.Identifiers.book)
        .filter(db.func.lower(db.Identifiers.type) == "url")
        .all()
    }
    tag_book_ids = {
        row[0] for row in session.query(db.books_tags_link.c.book)
        .join(db.Tags, db.Tags.id == db.books_tags_link.c.tag)
        .filter(db.func.lower(db.Tags.name).in_(sorted(FANFIC_TAGS)))
        .all()
    }
    candidate_ids = sorted(url_book_ids | tag_book_ids)
    if not candidate_ids:
        return []

    books = (
        session.query(db.Books)
        .filter(db.Books.id.in_(candidate_ids))
        .order_by(db.Books.id)
        .all()
    )
    return select_candidates(books, library_path)


def parse_plugin_output(returncode, stdout="", stderr=""):
    """Classify one FanFicFare run into updated/unchanged/unsupported/failed."""
    combined = "\n".join(part for part in (stdout, stderr) if part)
    lower = combined.lower()

    if any(marker in lower for marker in _UNSUPPORTED_MARKERS):
        return PluginOutput(STATUS_UNSUPPORTED, _unsupported_reason(combined))

    if returncode not in (0, None):
        return PluginOutput(
            STATUS_FAILED,
            "FanFicFare failed (exit %s): %s" % (
                returncode, _last_line(combined) or "no output"),
        )

    comparison = _CHAPTERS_COMPARISON.search(combined)
    if comparison:
        return PluginOutput(
            STATUS_UNCHANGED,
            "No new chapters (contains %s, source has %s)" % (
                comparison.group(1), comparison.group(2)),
        )
    if any(marker in lower for marker in _UNCHANGED_MARKERS):
        return PluginOutput(STATUS_UNCHANGED, _last_line(combined) or "No new chapters")

    if re.search(r"(?im)^\s*updating\b", combined):
        return PluginOutput(STATUS_UPDATED, _last_line(combined) or "Updated")

    # -u only writes when new chapters exist. A clean exit with no update marker
    # therefore means there was nothing to write.
    return PluginOutput(STATUS_UNCHANGED, _last_line(combined) or "No update reported")


def _last_line(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:500] if lines else ""


def _unsupported_reason(text):
    detail = ""
    for line in (text or "").splitlines():
        if "calibre.web.automate" in line or "ModuleNotFoundError" in line:
            detail = line.strip()
            break
    reason = ("This site needs camoufox (calibre.web.automate.recipes), which "
              "requires a newer Calibre than this server has")
    return reason + (": " + detail if detail else "")


def derived_kepub_path(epub_path):
    """The sibling KEPUB path for an EPUB path."""
    base, _extension = os.path.splitext(epub_path)
    return base + ".kepub"


def invalidate_derived_kepub(epub_path):
    """Remove a stale derived KEPUB so the next request rebuilds it.

    Returns ``True`` when a file was removed and ``False`` when there was none.
    Other filesystem errors propagate so the caller can report them.
    """
    kepub_path = derived_kepub_path(epub_path)
    try:
        os.remove(kepub_path)
    except FileNotFoundError:
        return False
    return True


def calibre_debug_path(binaries_dir=None):
    """Resolve ``calibre-debug`` from the configured Calibre install or PATH."""
    if binaries_dir is None:
        binaries_dir = getattr(config, "config_binariesdir", "") or ""
    if binaries_dir:
        candidate = os.path.join(binaries_dir, "calibre-debug")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    override = os.environ.get("CWNG_CALIBRE_DEBUG_PATH", "")
    if override:
        return override if os.path.isfile(override) and os.access(override, os.X_OK) else ""
    return shutil.which("calibre-debug") or ""


def _plugin_env():
    """Environment that lets the Calibre subprocess see FanFicFare.

    The normal opt-in (``CWA_CALIBRE_USER_PLUGINS``) is honoured first. The
    deployment also commonly has FanFicFare dropped straight into the Calibre
    config directory; when that specific plugin is present we use that config
    directory for this one subprocess even if the global opt-in is off.
    """
    from . import calibre_user_plugins

    env = calibre_user_plugins.apply_to_env(os.environ.copy())
    if calibre_user_plugins.is_enabled():
        return env
    try:
        plugin_present = any(
            path.suffix.lower() == ".zip"
            and path.name.lower().startswith("fanficfare")
            for path in calibre_user_plugins.plugins_dir().iterdir()
        )
    except OSError:
        plugin_present = False
    if plugin_present:
        env["HOME"] = calibre_user_plugins.home_path()
        env["CALIBRE_CONFIG_DIRECTORY"] = str(calibre_user_plugins.config_dir())
    return env


def _terminate_process(process):
    """Kill a hanging plugin run (and any children) without leaving a zombie."""
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        else:
            process.kill()
    except (OSError, ProcessLookupError, PermissionError):
        try:
            process.kill()
        except OSError:
            pass


def run_plugin_update(epub_path, *, force=False, timeout=DEFAULT_UPDATE_TIMEOUT_SECONDS,
                      cancelled=None, library_path=None):
    """Run FanFicFare headlessly for one EPUB.

    Returns ``(returncode, stdout, stderr)``. ``returncode`` is ``None`` when
    the caller cancelled the run. The process is polled so cancellation is
    noticed without waiting for the whole timeout.
    """
    if library_path is None:
        library_path = config.get_book_path()
    debug_binary = calibre_debug_path()
    if not debug_binary:
        return 127, "", "calibre-debug was not found"

    switch = "-U" if force else "-u"
    command = [
        debug_binary,
        "--run-plugin=FanFicFare",
        "--",
        "--library-path=" + library_path,
        switch,
        epub_path,
    ]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_plugin_env(),
            start_new_session=(os.name == "posix"),
        )
    except OSError as error:
        return 127, "", str(error)

    deadline = time.monotonic() + timeout
    while True:
        try:
            stdout, stderr = process.communicate(timeout=1.0)
            return process.returncode, stdout or "", stderr or ""
        except subprocess.TimeoutExpired:
            if cancelled is not None and cancelled():
                _terminate_process(process)
                stdout, stderr = process.communicate()
                return None, stdout or "", (stderr or "") + "\nCancelled"
            if time.monotonic() >= deadline:
                _terminate_process(process)
                stdout, stderr = process.communicate()
                return 124, stdout or "", (stderr or "") + (
                    "\nFanFicFare update timed out after %ss" % timeout)
