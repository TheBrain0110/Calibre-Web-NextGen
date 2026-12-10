# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""A shared KoSync place reaches a Kobo as an exact span (#1446, #1425).

The web reader's CFI already converts at write time, and a KOReader's XPointer
converts when its document digest is the library EPUB's. Two KoSync shapes
could not produce a span:

* an OPDS-identified client names the book by its decimal Calibre id, not a
  digest;
* a word-based client shares only a percentage.

The first converts at serve time when the client's own journal records that
the XPointer was sent under a decimal book id and this Kobo has completed a
download of the current library KEPUB. The second converts at serve time to
the nearest span start and is never written back. Both keep today's held
behaviour when the proof or the alignment is missing.

Real book, real kosync HTTP, real Kobo handlers (``share_place_span_world``).
"""

from datetime import timedelta, timezone

import pytest

from cps import ub
from cps.progress_syncing.models import KOSyncProgress
from cps.progress_syncing.protocols.kosync import PERCENTAGE_ONLY_LOCATOR
from cps.services import kepub_alignment
from tests.unit.koreader_library_world import LibraryWorld
from tests.unit.share_place_span_world import (  # noqa: F401  (fixture)
    BOOK, _now, after_now, location_of, span_location, span_rows, sw,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def gates_enforced(monkeypatch):
    monkeypatch.setenv("CWNG_SHARE_PLACE_GATES", "1")


@pytest.fixture
def rows():
    found = span_rows()
    return {"kobo-own": found[5], "early": found[100], "late": found[300]}


@pytest.fixture
def account(sw, rows):
    """A checked KOReader, and a checked Kobo holding the current KEPUB that
    last reported its own span (5%) an hour ago, fully synced."""
    sw.koreader_device = sw.koreader("koreader-1", "KOReader", checked=True)
    sw.checked = sw.kobo_device("Kobo Checked", checked=True)
    sw.download(sw.checked)
    own = rows["kobo-own"]
    sw.put(sw.checked, own["source"], own["span"], 5, _now() - timedelta(hours=1))
    sw.settle(sw.checked)
    # Warm the bounded serve-time conversions so a loaded test runner does not
    # exercise the budget instead of the placement.
    kepub_alignment.xpointer_to_span(sw.epub, sw.kepub, rows["late"]["xpointer"])
    kepub_alignment.percent_to_span(sw.epub, sw.kepub, 40)
    return sw


def _expected(sw, row):
    found = kepub_alignment.xpointer_to_span(sw.epub, sw.kepub, row["xpointer"])
    assert found == (row["source"], row["span"])
    return span_location(*found)


def _bookmark(sw, device):
    return sw.get(device).get("CurrentBookmark") or {}


def _push_percentage(sw, percent, *, document=None, identified=True):
    """A KoSync PUT that names only a book-wide percentage (no XPointer)."""
    headers = LibraryWorld.basic("reader")
    headers["Accept"] = "application/vnd.koreader.v1+json"
    if identified:
        headers["X-CWNG-Device-ID"] = "koreader-1"
        headers["X-CWNG-Device-Name"] = "KOReader"
    client_at = after_now()
    response = sw.client.put("/kosync/syncs/progress", json={
        "document": document or str(BOOK),
        "position_kind": "percentage",
        "percentage": percent / 100.0,
        "device": "KOReader",
        "device_id": "koreader-1",
        "timestamp": int(client_at.replace(tzinfo=timezone.utc).timestamp()),
    }, headers=headers)
    assert response.status_code == 200, response.get_data(as_text=True)
    sw.session.expire_all()


# == A numeric document plus a proven Kobo lands exactly =====================

def test_numeric_document_xpointer_lands_on_the_kobo_span(account, rows):
    sw = account
    sw.push(rows["late"]["xpointer"], 40, document=str(BOOK))

    bookmark = _bookmark(sw, sw.checked)
    assert location_of(bookmark) == _expected(sw, rows["late"])
    assert bookmark.get("ProgressPercent") == pytest.approx(
        kepub_alignment.kobo_progress_percent(
            sw.kepub, rows["late"]["source"], rows["late"]["span"]), abs=0.01)
    assert sw.synced_location(sw.checked) == _expected(sw, rows["late"])


# == Without the download proof, today's held place is unchanged =============

def test_numeric_document_without_proof_keeps_the_kobos_held_place(account, rows):
    sw = account
    sw.session.query(ub.KoboDeviceBookDownload).delete()
    sw.session.commit()

    sw.push(rows["late"]["xpointer"], 40, document=str(BOOK))

    own = rows["kobo-own"]
    bookmark = _bookmark(sw, sw.checked)
    assert bookmark.get("ProgressPercent") == pytest.approx(40)
    assert location_of(bookmark) == span_location(own["source"], own["span"])


# == A percentage-only place lands on the nearest span, at serve time ========

def test_percentage_only_place_lands_on_the_nearest_span(account, rows):
    sw = account
    _push_percentage(sw, 40)

    source, span = kepub_alignment.percent_to_span(sw.epub, sw.kepub, 40)
    bookmark = _bookmark(sw, sw.checked)
    assert location_of(bookmark) == span_location(source, span)
    assert bookmark.get("ProgressPercent") == pytest.approx(
        kepub_alignment.kobo_progress_percent(sw.kepub, source, span), abs=0.01)
    # The synthetic span is computed at serve time and never stored.
    shared = sw.session.query(KOSyncProgress).filter_by(
        user_id=sw.reader.id, document=str(BOOK)).one()
    assert shared.progress == PERCENTAGE_ONLY_LOCATOR


def test_percentage_only_place_without_proof_keeps_the_held_place(account, rows):
    sw = account
    sw.session.query(ub.KoboDeviceBookDownload).delete()
    sw.session.commit()

    _push_percentage(sw, 40)

    own = rows["kobo-own"]
    bookmark = _bookmark(sw, sw.checked)
    assert bookmark.get("ProgressPercent") == pytest.approx(40)
    assert location_of(bookmark) == span_location(own["source"], own["span"])


# == Regression: the existing digest path still converts at write time =======

def test_md5_document_xpointer_still_uses_the_existing_conversion(account, rows):
    sw = account
    sw.push(rows["late"]["xpointer"], 40)

    shared = sw.session.query(KOSyncProgress).filter_by(
        user_id=sw.reader.id, document=str(BOOK)).one()
    bookmark = _bookmark(sw, sw.checked)
    assert location_of(bookmark) == _expected(sw, rows["late"])
    assert shared.progress == rows["late"]["xpointer"]
