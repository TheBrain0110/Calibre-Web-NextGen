# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for fanfic candidates, plugin output, the fetch cache and the task."""

import os
from types import SimpleNamespace

import pytest

from cps.services import fanfic_updates


pytestmark = pytest.mark.unit


def _book(book_id, *, identifiers=(), tags=(), data=(), path="Author/Book"):
    return SimpleNamespace(
        id=book_id,
        title="Book %s" % book_id,
        path=path,
        identifiers=list(identifiers),
        tags=list(tags),
        data=list(data),
    )


def _identifier(identifier_type, value):
    return SimpleNamespace(type=identifier_type, val=value)


def _tag(name):
    return SimpleNamespace(name=name)


def _data(name="Book"):
    return SimpleNamespace(format="EPUB", name=name)


# -- candidate selection -----------------------------------------------------

def test_supported_url_identifier_selects_book_with_epub_path():
    books = [
        _book(
            7,
            identifiers=[_identifier("url", "https://forums.spacebattles.com/threads/x")],
            data=[_data("Book Seven")],
        ),
    ]

    candidates = fanfic_updates.select_candidates(books, "/calibre-library")

    assert len(candidates) == 1
    assert candidates[0] == fanfic_updates.FanficCandidate(
        7, "Book 7", "/calibre-library/Author/Book/Book Seven.epub", "SpaceBattles")


def test_matching_is_case_insensitive_and_accepts_bare_host():
    books = [
        _book(1, identifiers=[_identifier("URL", "https://ArchiveOfOurOwn.org/works/1")]),
        _book(2, identifiers=[_identifier("url", "https://www.royalroad.com/fiction/2")]),
    ]

    candidates = fanfic_updates.select_candidates(books, "/library")

    assert [(item.book_id, item.site) for item in candidates] == [
        (1, "Archive of Our Own"),
        (2, "Royal Road"),
    ]


def test_fanfiction_and_serial_tags_select_books_without_url():
    books = [
        _book(3, tags=[_tag("FanFiction")]),
        _book(4, tags=[_tag("serial")]),
        _book(5, tags=[_tag("Fantasy")]),
    ]

    candidates = fanfic_updates.select_candidates(books, "/library")

    assert [(item.book_id, item.site) for item in candidates] == [
        (3, "FanFiction tag"),
        (4, "Serial tag"),
    ]


def test_unsupported_url_without_matching_tag_is_not_a_candidate():
    books = [
        _book(8, identifiers=[_identifier("url", "https://example.com/story")]),
    ]

    assert fanfic_updates.select_candidates(books, "/library") == []


def test_supported_url_without_epub_is_returned_with_no_path():
    books = [
        _book(9, identifiers=[_identifier("url", "https://www.questionablequesting.com/threads/1")],
              data=[SimpleNamespace(format="PDF", name="Book Nine")]),
    ]

    candidates = fanfic_updates.select_candidates(books, "/library")

    assert len(candidates) == 1
    assert candidates[0].epub_path is None
    assert candidates[0].site == "Questionable Questing"


# -- output parsing ----------------------------------------------------------

def test_output_update_decision_is_updated():
    result = fanfic_updates.parse_plugin_output(
        0,
        "Updating /library/book.epub, URL: https://example.org/story\n"
        "Do update - epub(3) vs url(5)",
        "",
    )

    assert result.status == fanfic_updates.STATUS_UPDATED


def test_announcement_line_alone_is_not_an_update():
    """FanFicFare prints "Updating ..." before it knows the outcome."""
    result = fanfic_updates.parse_plugin_output(
        0,
        "Updating /library/book.epub, URL: https://example.org/story\n"
        "/library/book.epub already contains 12 chapters.",
        "",
    )

    assert result.status == fanfic_updates.STATUS_UNCHANGED


def test_output_chapter_comparison_is_unchanged():
    result = fanfic_updates.parse_plugin_output(
        0, "contains 12 chapters, more than source: 11", "")

    assert result.status == fanfic_updates.STATUS_UNCHANGED
    assert "12" in result.message and "11" in result.message


def test_output_clean_exit_without_marker_is_unchanged():
    result = fanfic_updates.parse_plugin_output(0, "Finished checking.", "")

    assert result.status == fanfic_updates.STATUS_UNCHANGED


def test_output_file_newer_than_story_is_unchanged_with_the_reason():
    """The "Skipping" warning means FanFicFare wrote nothing; the message must
    say so instead of looking like a successful check."""
    line = ("FFF: WARNING: base_writer.py(212): File(/calibre-library/A/B.epub) "
            "Updated(2026-12-11) more recently than Story(2026-12-07) - Skipping")
    result = fanfic_updates.parse_plugin_output(0, line, "")

    assert result.status == fanfic_updates.STATUS_UNCHANGED
    assert "more recently than Story" in result.message


def test_plugin_command_always_overwrites_but_keeps_the_update_switch():
    """`always_overwrite` defeats the file-date guard; -u/-U still decide
    whether FanFicFare rewrites at all."""
    check = fanfic_updates.plugin_command(
        "/opt/calibre/calibre-debug", "/cache/staged.epub",
        force=False, library_path="/calibre-library")
    update = fanfic_updates.plugin_command(
        "/opt/calibre/calibre-debug", "/cache/staged.epub",
        force=True, library_path="/calibre-library")

    assert "-u" in check and "-U" not in check
    assert "-U" in update and "-u" not in update
    for command in (check, update):
        assert command[command.index("-o") + 1] == "always_overwrite=true"
        assert "--library-path=/calibre-library" in command
        assert command[-1] == "/cache/staged.epub"


def test_output_camoufox_module_error_is_unsupported():
    result = fanfic_updates.parse_plugin_output(
        1,
        "",
        "ModuleNotFoundError: No module named 'calibre.web.automate.recipes'",
    )

    assert result.status == fanfic_updates.STATUS_UNSUPPORTED
    assert "camoufox" in result.message
    assert "calibre.web.automate.recipes" in result.message


def test_output_nonzero_exit_is_failed():
    result = fanfic_updates.parse_plugin_output(
        2, "Updating /library/book.epub", "Traceback: network is unreachable")

    assert result.status == fanfic_updates.STATUS_FAILED
    assert "exit 2" in result.message
    assert "network is unreachable" in result.message


def test_output_missing_story_url_is_failed_even_on_clean_exit():
    result = fanfic_updates.parse_plugin_output(
        0, "No story URL found in epub to update.", "")

    assert result.status == fanfic_updates.STATUS_FAILED


# -- KEPUB invalidation ------------------------------------------------------

def test_invalidate_derived_kepub_removes_only_the_sibling(tmp_path):
    epub = tmp_path / "Story.epub"
    kepub = tmp_path / "Story.kepub"
    other = tmp_path / "Story.kepub.epub"
    epub.write_bytes(b"epub")
    kepub.write_bytes(b"stale")
    other.write_bytes(b"keep")

    assert fanfic_updates.invalidate_derived_kepub(str(epub)) is True
    assert not kepub.exists()
    assert other.exists()


def test_invalidate_derived_kepub_reports_when_absent(tmp_path):
    epub = tmp_path / "Story.epub"
    epub.write_bytes(b"epub")

    assert fanfic_updates.invalidate_derived_kepub(str(epub)) is False


# -- fetch cache -------------------------------------------------------------

@pytest.fixture
def cache_root(tmp_path, monkeypatch):
    root = tmp_path / "cache"
    monkeypatch.setenv("CWA_FANFIC_UPDATE_CACHE_DIR", str(root))
    return root


def test_cache_entry_round_trip_and_validity(tmp_path, cache_root):
    source = tmp_path / "Story.epub"
    source.write_bytes(b"library bytes")
    fanfic_updates.write_cache_entry({
        "book_id": 5,
        "status": fanfic_updates.STATUS_UPDATED,
        "message": "Updated",
        "source": fanfic_updates.file_fingerprint(str(source)),
        "has_epub": True,
        "fetched_at": 1000.0,
    })

    entry = fanfic_updates.read_cache_entry(5)
    assert entry["status"] == fanfic_updates.STATUS_UPDATED
    assert fanfic_updates.cache_entry_is_current(entry, str(source)) is True

    source.write_bytes(b"library bytes changed after the check")
    assert fanfic_updates.cache_entry_is_current(entry, str(source)) is False


def test_read_cache_entry_is_none_when_absent(cache_root):
    assert fanfic_updates.read_cache_entry(42) is None


def test_stage_and_promote_keep_the_fetched_file(tmp_path, cache_root):
    source = tmp_path / "Story.epub"
    source.write_bytes(b"library bytes")

    staged = fanfic_updates.stage_source(5, str(source))
    with open(staged, "wb") as handle:
        handle.write(b"fetched bytes")
    promoted = fanfic_updates.promote_staged(5, staged)

    assert os.path.isfile(promoted)
    with open(promoted, "rb") as handle:
        assert handle.read() == b"fetched bytes"
    assert not os.path.exists(staged)


def test_prune_entry_files_keeps_only_manifest_and_epub(cache_root):
    entry_dir = os.path.join(str(cache_root), "5")
    os.makedirs(entry_dir, exist_ok=True)
    for name in ("manifest.json", "fetched.epub", "stray.txt"):
        with open(os.path.join(entry_dir, name), "w", encoding="utf-8") as handle:
            handle.write("x")
    os.makedirs(os.path.join(entry_dir, "work"), exist_ok=True)

    fanfic_updates.prune_entry_files(5)

    assert sorted(os.listdir(entry_dir)) == ["fetched.epub", "manifest.json"]


def test_prune_cache_drops_aged_entries(cache_root):
    fanfic_updates.write_cache_entry({
        "book_id": 1, "status": fanfic_updates.STATUS_UNCHANGED, "message": "",
        "source": None, "has_epub": False, "fetched_at": 0.0,
    })
    fanfic_updates.write_cache_entry({
        "book_id": 2, "status": fanfic_updates.STATUS_UNCHANGED, "message": "",
        "source": None, "has_epub": False, "fetched_at": 900.0,
    })

    removed = fanfic_updates.prune_cache(max_age_seconds=100, now=1000.0)

    assert removed == 1
    assert fanfic_updates.read_cache_entry(1) is None
    assert fanfic_updates.read_cache_entry(2) is not None


def test_install_staged_epub_replaces_destination(tmp_path):
    staged = tmp_path / "staged.epub"
    destination = tmp_path / "Story.epub"
    staged.write_bytes(b"fetched")
    destination.write_bytes(b"library")

    fanfic_updates.install_staged_epub(str(staged), str(destination))

    assert destination.read_bytes() == b"fetched"
    assert sorted(os.listdir(tmp_path)) == ["Story.epub", "staged.epub"]


def test_files_differ_compares_bytes_not_just_names(tmp_path):
    first = tmp_path / "a.epub"
    second = tmp_path / "b.epub"
    first.write_bytes(b"same")
    second.write_bytes(b"same")
    assert fanfic_updates.files_differ(str(first), str(second)) is False

    second.write_bytes(b"different")
    assert fanfic_updates.files_differ(str(first), str(second)) is True


# -- task behaviour ----------------------------------------------------------

class _Session:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


def _task(runner, mode=fanfic_updates.MODE_CHECK):
    from cps.tasks import fanfic_update as task_module

    task = task_module.TaskFanficUpdate(mode=mode, runner=runner)
    session = _Session()
    task._local_db = SimpleNamespace(
        get_book=lambda book_id: SimpleNamespace(id=book_id),
        session=session,
    )
    return task, session


def _writing_runner(payload, stdout):
    calls = []

    def runner(path, *, force=False, timeout=None, cancelled=None):
        calls.append({"path": path, "force": force})
        with open(path, "wb") as handle:
            handle.write(payload)
        return 0, stdout, ""

    runner.calls = calls
    return runner


def _exploding_runner():
    def runner(path, *, force=False, timeout=None, cancelled=None):
        raise AssertionError("the plugin must not run for a cached result")

    return runner


def _candidate(tmp_path, book_id=42):
    epub = tmp_path / "Story.epub"
    if not epub.exists():
        epub.write_bytes(b"library bytes")
    return fanfic_updates.FanficCandidate(book_id, "Story", str(epub), "SpaceBattles")


def test_check_caches_fetched_file_and_leaves_library_alone(tmp_path, cache_root):
    candidate = _candidate(tmp_path)
    runner = _writing_runner(
        b"fetched bytes",
        "Updating x, URL: https://example.org/story\nDo update - epub(3) vs url(5)",
    )
    task, _session = _task(runner)

    result = task._check_candidate(candidate)

    assert result["status"] == fanfic_updates.STATUS_UPDATED
    assert result["source"] == fanfic_updates.SOURCE_FETCHED
    with open(candidate.epub_path, "rb") as handle:
        assert handle.read() == b"library bytes"

    entry = fanfic_updates.read_cache_entry(candidate.book_id)
    assert entry["status"] == fanfic_updates.STATUS_UPDATED
    assert entry["has_epub"] is True
    with open(fanfic_updates.cached_epub_path(candidate.book_id), "rb") as handle:
        assert handle.read() == b"fetched bytes"


def test_check_without_new_chapters_caches_no_file(tmp_path, cache_root):
    candidate = _candidate(tmp_path)
    runner = _writing_runner(
        b"library bytes", "Updating x, URL: https://example.org/story\n"
        "x already contains 3 chapters.")
    task, _session = _task(runner)

    result = task._check_candidate(candidate)

    assert result["status"] == fanfic_updates.STATUS_UNCHANGED
    entry = fanfic_updates.read_cache_entry(candidate.book_id)
    assert entry["status"] == fanfic_updates.STATUS_UNCHANGED
    assert entry["has_epub"] is False
    assert not os.path.exists(fanfic_updates.cached_epub_path(candidate.book_id))


def test_update_applies_cached_fetch_without_running_the_plugin(
        tmp_path, cache_root, monkeypatch):
    candidate = _candidate(tmp_path)
    kepub = tmp_path / "Story.kepub"
    kepub.write_bytes(b"stale kepub")

    check_task, _check_session = _task(_writing_runner(
        b"fetched bytes",
        "Updating x, URL: https://example.org/story\nDo update - epub(3) vs url(5)",
    ))
    assert check_task._check_candidate(candidate)["status"] == fanfic_updates.STATUS_UPDATED

    from cps.tasks import fanfic_update as task_module
    marked = []
    monkeypatch.setattr(
        task_module.helper,
        "mark_book_modified",
        lambda book, set_dirty=False: marked.append((book.id, set_dirty)),
    )
    update_task, session = _task(_exploding_runner(), mode=fanfic_updates.MODE_UPDATE)

    result = update_task._update_candidate(candidate)

    assert result["status"] == fanfic_updates.STATUS_UPDATED
    assert result["source"] == fanfic_updates.SOURCE_CACHE
    assert result["kepub_invalidated"] is True
    with open(candidate.epub_path, "rb") as handle:
        assert handle.read() == b"fetched bytes"
    assert not kepub.exists()
    assert marked == [(42, False)]
    assert session.commits == 1
    # The cached copy was consumed by the update.
    assert fanfic_updates.read_cache_entry(candidate.book_id) is None


def test_update_reuses_a_cached_unchanged_result_without_fetching(tmp_path, cache_root):
    candidate = _candidate(tmp_path)
    kepub = tmp_path / "Story.kepub"
    kepub.write_bytes(b"stale kepub")

    check_task, _check_session = _task(_writing_runner(
        b"library bytes", "Updating x, URL: https://example.org/story\n"
        "x already contains 3 chapters."))
    assert check_task._check_candidate(candidate)["status"] == fanfic_updates.STATUS_UNCHANGED

    update_task, session = _task(_exploding_runner(), mode=fanfic_updates.MODE_UPDATE)
    result = update_task._update_candidate(candidate)

    assert result["status"] == fanfic_updates.STATUS_UNCHANGED
    assert result["source"] == fanfic_updates.SOURCE_CACHE
    with open(candidate.epub_path, "rb") as handle:
        assert handle.read() == b"library bytes"
    assert kepub.exists()
    assert session.commits == 0


def test_update_refetches_when_the_library_file_changed(tmp_path, cache_root, monkeypatch):
    candidate = _candidate(tmp_path)
    check_task, _check_session = _task(_writing_runner(
        b"fetched bytes",
        "Updating x, URL: https://example.org/story\nDo update - epub(3) vs url(5)",
    ))
    assert check_task._check_candidate(candidate)["status"] == fanfic_updates.STATUS_UPDATED

    with open(candidate.epub_path, "wb") as handle:
        handle.write(b"library changed underneath the cache")

    from cps.tasks import fanfic_update as task_module
    monkeypatch.setattr(task_module.helper, "mark_book_modified",
                        lambda book, set_dirty=False: None)
    runner = _writing_runner(
        b"second fetch",
        "Updating x, URL: https://example.org/story\nDo update - epub(4) vs url(6)",
    )
    update_task, _session = _task(runner, mode=fanfic_updates.MODE_UPDATE)

    result = update_task._update_candidate(candidate)

    assert len(runner.calls) == 1
    assert runner.calls[0]["force"] is True
    assert result["status"] == fanfic_updates.STATUS_UPDATED
    assert result["source"] == fanfic_updates.SOURCE_FETCHED
    with open(candidate.epub_path, "rb") as handle:
        assert handle.read() == b"second fetch"


def test_failed_recheck_keeps_an_earlier_fetched_result(tmp_path, cache_root):
    candidate = _candidate(tmp_path)
    check_task, _check_session = _task(_writing_runner(
        b"fetched bytes",
        "Updating x, URL: https://example.org/story\nDo update - epub(3) vs url(5)",
    ))
    check_task._check_candidate(candidate)

    def failing_runner(path, *, force=False, timeout=None, cancelled=None):
        return 1, "", "Traceback: network is unreachable"

    second_task, _session = _task(failing_runner)
    assert second_task._check_candidate(candidate)["status"] == fanfic_updates.STATUS_FAILED

    entry = fanfic_updates.read_cache_entry(candidate.book_id)
    assert entry["status"] == fanfic_updates.STATUS_UPDATED
    assert entry["has_epub"] is True


# -- API queueing ------------------------------------------------------------

def test_multiple_runs_can_be_queued(monkeypatch):
    import inspect
    from cps.api import fanfic_updates as api_module

    added = []
    admin = SimpleNamespace(is_authenticated=True, is_anonymous=False,
                            role_admin=lambda: True, name="admin")
    monkeypatch.setattr(api_module, "WorkerThread",
                        SimpleNamespace(add=lambda user, task: added.append(task)))
    monkeypatch.setattr(api_module, "current_user", admin)
    monkeypatch.setattr(api_module, "request",
                        SimpleNamespace(get_json=lambda silent=True: {"mode": "check"}))
    monkeypatch.setattr(api_module, "jsonify", lambda payload: payload)

    for _ in range(3):
        _response, status = inspect.unwrap(api_module.admin_fanfic_update_run_start)()
        assert status == 202

    assert len(added) == 3
    assert {task.mode for task in added} == {fanfic_updates.MODE_CHECK}


def test_run_rejects_an_unknown_mode(monkeypatch):
    import inspect
    from cps.api import fanfic_updates as api_module

    monkeypatch.setattr(api_module, "current_user", SimpleNamespace(
        is_authenticated=True, is_anonymous=False, role_admin=lambda: True, name="admin"))
    monkeypatch.setattr(api_module, "request",
                        SimpleNamespace(get_json=lambda silent=True: {"mode": "destroy"}))
    monkeypatch.setattr(api_module, "jsonify", lambda payload: payload)

    _response, status = inspect.unwrap(api_module.admin_fanfic_update_run_start)()

    assert status == 400
