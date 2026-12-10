# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the fanfic update candidate/parse/invalidation helpers."""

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


def test_output_update_marker_is_updated():
    result = fanfic_updates.parse_plugin_output(
        0, "Updating /library/book.epub, URL: https://example.org/story", "")

    assert result.status == fanfic_updates.STATUS_UPDATED


def test_output_chapter_comparison_is_unchanged():
    result = fanfic_updates.parse_plugin_output(
        0, "contains 12 chapters, more than source: 11", "")

    assert result.status == fanfic_updates.STATUS_UNCHANGED
    assert "12" in result.message and "11" in result.message


def test_output_clean_exit_without_marker_is_unchanged():
    result = fanfic_updates.parse_plugin_output(0, "Finished checking.", "")

    assert result.status == fanfic_updates.STATUS_UNCHANGED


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


def test_task_updated_result_invalidates_kepub_and_marks_book(monkeypatch, tmp_path):
    from cps.tasks import fanfic_update as task_module

    epub = tmp_path / "Story.epub"
    kepub = tmp_path / "Story.kepub"
    epub.write_bytes(b"new epub")
    kepub.write_bytes(b"stale kepub")

    marked = []
    committed = []

    class _Session:
        def commit(self):
            committed.append(True)

        def rollback(self):
            pytest.fail("updated book should not roll back")

    task = task_module.TaskFanficUpdate(runner=lambda *args, **kwargs: (0, "", ""))
    task._local_db = SimpleNamespace(
        get_book=lambda book_id: SimpleNamespace(id=book_id),
        session=_Session(),
    )
    monkeypatch.setattr(
        task_module.helper,
        "mark_book_modified",
        lambda book, set_dirty=False: marked.append((book.id, set_dirty)),
    )

    candidate = fanfic_updates.FanficCandidate(42, "Story", str(epub), "SpaceBattles")
    result = task._record(
        candidate,
        fanfic_updates.PluginOutput(fanfic_updates.STATUS_UPDATED, "Updated"),
    )

    assert result["status"] == fanfic_updates.STATUS_UPDATED
    assert result["kepub_invalidated"] is True
    assert not kepub.exists()
    assert marked == [(42, False)]
    assert committed == [True]
