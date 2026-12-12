# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""FanFicFare candidate discovery, headless plugin runs and the fetch cache.

The Calibre FanFicFare plugin rewrites an EPUB in place. It reads the story
address and chapter count from the EPUB's own ``dc:source`` metadata and only
opens the library (read-only) to read its plugin preferences, so a *copy* of the
book can be fetched without touching the library file.

That is what makes the two actions different:

``check``
    Stage a copy, run the plugin against the copy, and keep the fetched file in
    the cache when it changed. The library is never written.

``update``
    Install what a previous check already fetched. Only a book without a usable
    cache entry is fetched again.

Everything here is deliberately free of Flask request state so the background
task can call it on WorkerThread.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections import namedtuple
from urllib.parse import urlsplit

from .. import config, constants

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

MODE_CHECK = "check"
MODE_UPDATE = "update"
MODES = (MODE_CHECK, MODE_UPDATE)

SOURCE_CACHE = "cache"
SOURCE_FETCHED = "fetched"

DEFAULT_UPDATE_TIMEOUT_SECONDS = 300

#: Fetched EPUBs are kept until they are applied or they age out.
CACHE_RETENTION_SECONDS = 7 * 24 * 60 * 60

FanficCandidate = namedtuple("FanficCandidate", "book_id title epub_path site")
PluginOutput = namedtuple("PluginOutput", "status message")

CACHE_MANIFEST_NAME = "manifest.json"
CACHE_EPUB_NAME = "fetched.epub"
CACHE_WORK_DIR_NAME = "work"
CACHE_STAGED_EPUB_NAME = "staged.epub"

_UNSUPPORTED_MARKERS = (
    "calibre.web.automate.recipes",
    "no module named 'calibre.web.automate",
    'no module named "calibre.web.automate',
)
# FanFicFare prints "Updating <path>, URL: <url>" for *every* attempt, so that
# line says nothing about the outcome. Only "Do update" means it wrote a file.
_UPDATED_MARKERS = (
    "do update - epub(",
)
_UNCHANGED_MARKERS = (
    "more than source",
    "already contains",
    "no new chapters",
    "already up to date",
    "already up-to-date",
    "not updating",
    "doesn't contain any recognizable chapters",
    "more recently than story",
)
_FAILED_MARKERS = (
    "no story url found in epub to update",
    "failed to read file",
    "login failed",
    "adult check required",
    "story does not exist",
    "unknown site",
    "invalid story url",
    "access denied",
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
    """Classify one FanFicFare run into updated/unchanged/unsupported/failed.

    ``Updating <path>, URL: <url>`` is printed before the plugin knows the
    outcome, so it is deliberately not an "updated" signal. Callers that stage
    a copy should still confirm with :func:`files_differ`, which is authoritative
    about whether bytes were actually written.
    """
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

    for marker in _FAILED_MARKERS:
        if marker in lower:
            return PluginOutput(
                STATUS_FAILED, _line_containing(combined, marker) or _last_line(combined))

    if any(marker in lower for marker in _UPDATED_MARKERS):
        return PluginOutput(STATUS_UPDATED, _last_line(combined) or "Updated")

    comparison = _CHAPTERS_COMPARISON.search(combined)
    if comparison:
        return PluginOutput(
            STATUS_UNCHANGED,
            "No new chapters (contains %s, source has %s)" % (
                comparison.group(1), comparison.group(2)),
        )
    if any(marker in lower for marker in _UNCHANGED_MARKERS):
        return PluginOutput(
            STATUS_UNCHANGED,
            _line_containing(combined, _first_matching_marker(lower, _UNCHANGED_MARKERS))
            or "No new chapters")

    # A clean exit that announced nothing: -u only writes when new chapters
    # exist, so the safest reading is that there was nothing to write.
    return PluginOutput(STATUS_UNCHANGED, _last_line(combined) or "No update reported")


def _first_matching_marker(lower, markers):
    for marker in markers:
        if marker in lower:
            return marker
    return ""


def _line_containing(text, needle):
    if not needle:
        return ""
    for line in (text or "").splitlines():
        if needle in line.lower():
            return line.strip()[:500]
    return ""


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


# ---------------------------------------------------------------------------
# File identity
# ---------------------------------------------------------------------------

def file_fingerprint(path):
    """Cheap identity (size + mtime) used to decide whether a cache entry is
    still describing the library file it was fetched from."""
    stat_result = os.stat(path)
    return {"size": stat_result.st_size, "mtime_ns": stat_result.st_mtime_ns}


def file_digest(path):
    """SHA-256 of a file, read in bounded chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def files_differ(first, second):
    """True when two files do not hold the same bytes.

    A missing or unreadable file counts as different so a caller never treats
    an absent file as "already up to date".
    """
    try:
        if os.stat(first).st_size != os.stat(second).st_size:
            return True
        return file_digest(first) != file_digest(second)
    except OSError:
        return True


def install_staged_epub(staged_path, destination):
    """Replace ``destination`` with ``staged_path`` without a partial file.

    The copy lands next to the destination first, so a failure can never leave
    the library holding half a book.
    """
    directory = os.path.dirname(destination) or "."
    handle, temp_path = tempfile.mkstemp(prefix=".cwng-fanfic-", dir=directory)
    os.close(handle)
    try:
        shutil.copy2(staged_path, temp_path)
        os.replace(temp_path, destination)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return destination


# ---------------------------------------------------------------------------
# Fetch cache
# ---------------------------------------------------------------------------

def cache_root():
    """Where fetched EPUBs and their manifests live.

    Follows the resolved config directory (``/config`` in the image) so a
    packager's ``CALIBRE_DBPATH`` moves it with the rest of the writable state.
    """
    override = (os.environ.get("CWA_FANFIC_UPDATE_CACHE_DIR") or "").strip()
    return override or constants.config_path("fanfic_update_cache")


def _entry_paths(book_id):
    entry_dir = os.path.join(cache_root(), str(int(book_id)))
    return (entry_dir,
            os.path.join(entry_dir, CACHE_MANIFEST_NAME),
            os.path.join(entry_dir, CACHE_EPUB_NAME))


def cached_epub_path(book_id):
    """Path of the fetched EPUB kept for ``book_id`` (may not exist)."""
    return _entry_paths(book_id)[2]


def _read_manifest(manifest_path):
    try:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            entry = json.load(handle)
    except (OSError, ValueError):
        return None
    return entry if isinstance(entry, dict) else None


def read_cache_entry(book_id):
    """Return the stored check result for ``book_id``, or ``None``."""
    return _read_manifest(_entry_paths(book_id)[1])


def write_cache_entry(entry):
    """Persist one check result. ``entry`` must carry a ``book_id``."""
    entry_dir, manifest_path, _epub_path = _entry_paths(entry["book_id"])
    os.makedirs(entry_dir, exist_ok=True)
    temp_path = manifest_path + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(entry, handle, ensure_ascii=False, indent=2)
    os.replace(temp_path, manifest_path)
    return manifest_path


def clear_cache_entry(book_id):
    """Drop everything cached for ``book_id``."""
    shutil.rmtree(_entry_paths(book_id)[0], ignore_errors=True)


def clear_work_dir(book_id):
    """Drop the scratch directory a run stages its copy in."""
    entry_dir = _entry_paths(book_id)[0]
    shutil.rmtree(os.path.join(entry_dir, CACHE_WORK_DIR_NAME), ignore_errors=True)


def prune_entry_files(book_id, keep=(CACHE_MANIFEST_NAME, CACHE_EPUB_NAME)):
    """Remove anything in the entry directory that is not part of the cache.

    A plugin run can leave side files next to the staged copy; they must not
    survive into the cache or be mistaken for the fetched book.
    """
    entry_dir = _entry_paths(book_id)[0]
    try:
        names = os.listdir(entry_dir)
    except OSError:
        return
    for name in names:
        if name in keep:
            continue
        path = os.path.join(entry_dir, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.remove(path)
            except OSError:
                pass


def stage_source(book_id, source_path):
    """Copy the library EPUB into this book's scratch directory."""
    entry_dir = _entry_paths(book_id)[0]
    work_dir = os.path.join(entry_dir, CACHE_WORK_DIR_NAME)
    shutil.rmtree(work_dir, ignore_errors=True)
    os.makedirs(work_dir, exist_ok=True)
    staged_path = os.path.join(work_dir, CACHE_STAGED_EPUB_NAME)
    shutil.copy2(source_path, staged_path)
    return staged_path


def promote_staged(book_id, staged_path):
    """Keep a fetched EPUB as this book's cached result."""
    entry_dir, _manifest_path, cached_path = _entry_paths(book_id)
    os.makedirs(entry_dir, exist_ok=True)
    try:
        os.replace(staged_path, cached_path)
    except OSError:
        shutil.copy2(staged_path, cached_path)
        try:
            os.remove(staged_path)
        except OSError:
            pass
    return cached_path


def cache_entry_is_current(entry, source_path):
    """True when ``entry`` was fetched from the file at ``source_path`` as it
    is now. A rewritten, replaced or missing library file invalidates it."""
    if not entry or not source_path:
        return False
    recorded = entry.get("source")
    if not isinstance(recorded, dict):
        return False
    try:
        current = file_fingerprint(source_path)
    except OSError:
        return False
    return (recorded.get("size") == current["size"]
            and recorded.get("mtime_ns") == current["mtime_ns"])


def prune_cache(max_age_seconds=CACHE_RETENTION_SECONDS, now=None):
    """Remove cache entries older than ``max_age_seconds``.

    Returns the number of entries removed. Best effort: a cache that cannot be
    listed is simply left alone.
    """
    root = cache_root()
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return 0
    moment = time.time() if now is None else now
    removed = 0
    for name in names:
        entry_dir = os.path.join(root, name)
        if not os.path.isdir(entry_dir):
            continue
        entry = _read_manifest(os.path.join(entry_dir, CACHE_MANIFEST_NAME))
        fetched_at = (entry or {}).get("fetched_at")
        try:
            age = moment - float(fetched_at)
        except (TypeError, ValueError):
            age = max_age_seconds + 1
        if age > max_age_seconds:
            shutil.rmtree(entry_dir, ignore_errors=True)
            removed += 1
    return removed


# ---------------------------------------------------------------------------
# Plugin execution
# ---------------------------------------------------------------------------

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


def plugin_command(debug_binary, epub_path, *, force=False, library_path=""):
    """The FanFicFare command line for one run.

    ``always_overwrite`` is set deliberately. Without it FanFicFare refuses to
    write when the EPUB's file date is newer than the story's ``dateUpdated``
    ("File(...) Updated(...) more recently than Story(...) - Skipping") and the
    run silently reports nothing new even when the site has more chapters. That
    is common here because a KEPUB conversion or metadata write touches the
    file. Setting it is safe because the run only ever writes a staged copy,
    and it does not force a rewrite: FanFicFare still decides whether there are
    new chapters before it writes.
    """
    return [
        debug_binary,
        "--run-plugin=FanFicFare",
        "--",
        "--library-path=" + library_path,
        "-U" if force else "-u",
        "-o", "always_overwrite=true",
        epub_path,
    ]


def run_plugin_update(epub_path, *, force=False, timeout=DEFAULT_UPDATE_TIMEOUT_SECONDS,
                      cancelled=None, library_path=None):
    """Run FanFicFare headlessly against ``epub_path``.

    The file is rewritten in place, so callers that must not touch the library
    pass a staged copy. Returns ``(returncode, stdout, stderr)``; ``returncode``
    is ``None`` when the caller cancelled the run. The process is polled so
    cancellation is noticed without waiting for the whole timeout.
    """
    if library_path is None:
        library_path = config.get_book_path()
    debug_binary = calibre_debug_path()
    if not debug_binary:
        return 127, "", "calibre-debug was not found"

    command = plugin_command(
        debug_binary, epub_path, force=force, library_path=library_path)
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
