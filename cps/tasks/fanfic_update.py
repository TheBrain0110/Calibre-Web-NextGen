# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""Background task that checks and updates fanfic EPUBs with FanFicFare.

``check`` fetches into a staged copy and caches the result; the library file is
never written. ``update`` installs what a check already fetched and only
fetches again when there is no usable cache entry for the book.
"""

import os
import time

from flask_babel import lazy_gettext as N_

from .. import config, db, helper, logger
from ..services import fanfic_updates
from ..services.worker import CalibreTask, STAT_CANCELLED, STAT_ENDED

log = logger.create()


class TaskFanficUpdate(CalibreTask):
    def __init__(self, book_ids=None, mode=fanfic_updates.MODE_CHECK,
                 timeout=fanfic_updates.DEFAULT_UPDATE_TIMEOUT_SECONDS,
                 runner=None, task_message=None):
        super(TaskFanficUpdate, self).__init__(task_message or N_('Fanfic updates'))
        self.book_ids = sorted({
            int(book_id) for book_id in (book_ids or [])
            if str(book_id).isdigit() and int(book_id) > 0
        })
        self.mode = mode if mode in fanfic_updates.MODES else fanfic_updates.MODE_CHECK
        self.timeout = timeout
        self.runner = runner or fanfic_updates.run_plugin_update
        self.results = []
        self.processed = 0
        self.total = 0
        self.updated = 0
        self.unchanged = 0
        self.unsupported = 0
        self.failed = 0
        self.from_cache = 0

    @property
    def name(self):
        return str(N_('Fanfic updates'))

    @property
    def is_cancellable(self):
        return True

    def _cancelled(self):
        return self.stat in (STAT_CANCELLED, STAT_ENDED)

    def _summary_message(self):
        return N_(
            'Fanfic updates finished: %(updated)s updated, %(unchanged)s unchanged, '
            '%(unsupported)s unsupported, %(failed)s failed',
            updated=self.updated,
            unchanged=self.unchanged,
            unsupported=self.unsupported,
            failed=self.failed,
        )

    @staticmethod
    def _result(candidate, status, message, source=fanfic_updates.SOURCE_FETCHED,
                kepub_invalidated=False):
        return {
            'book_id': candidate.book_id,
            'title': candidate.title,
            'site': candidate.site,
            'status': status,
            'message': message,
            'source': source,
            'kepub_invalidated': kepub_invalidated,
        }

    # -- library side effects ------------------------------------------------

    def _mark_library_changed(self, book_id):
        """Stamp the book so Kobo's entitlement fingerprint changes."""
        book = self._local_db.get_book(book_id)
        if book is None:
            raise LookupError('book %s is no longer in the library' % book_id)
        # last_modified drives Kobo's entitlement fingerprint and sync
        # selection. set_dirty stays off: FanFicFare already wrote the new
        # content, and a metadata write-back must not replace it.
        helper.mark_book_modified(book, set_dirty=False)
        self._local_db.session.commit()

    def _apply(self, candidate, staged_path):
        """Install a fetched EPUB, drop the stale KEPUB and stamp the book.

        Returns ``(kepub_invalidated, error_message)``; a non-empty message means
        the file may have been installed but the library state could not be
        completed.
        """
        try:
            fanfic_updates.install_staged_epub(staged_path, candidate.epub_path)
        except OSError as error:
            return None, 'Could not write the updated EPUB: %s' % error
        try:
            kepub_invalidated = fanfic_updates.invalidate_derived_kepub(
                candidate.epub_path)
        except OSError as error:
            return None, 'EPUB was updated, but the stale KEPUB could not be removed: %s' % error

        try:
            self._mark_library_changed(candidate.book_id)
        except Exception as error:
            self._local_db.session.rollback()
            return None, ('EPUB was updated, but the library record could not be marked '
                          'changed: %s' % error)
        return kepub_invalidated, None

    # -- fetching ------------------------------------------------------------

    def _run_plugin(self, staged_path, force):
        return self.runner(
            staged_path,
            force=force,
            timeout=self.timeout,
            cancelled=self._cancelled,
        )

    def _fetch(self, candidate, force):
        """Fetch into a staged copy and classify the outcome.

        Returns ``None`` when the run was cancelled, otherwise a dict with the
        status, message, staged path and the source fingerprint the fetch was
        made from.
        """
        source_path = candidate.epub_path
        try:
            source_fingerprint = fanfic_updates.file_fingerprint(source_path)
        except OSError as error:
            return {
                'status': fanfic_updates.STATUS_FAILED,
                'message': 'EPUB file was not found on disk: %s' % error,
                'staged_path': None,
                'source': None,
            }

        try:
            staged_path = fanfic_updates.stage_source(candidate.book_id, source_path)
        except OSError as error:
            return {
                'status': fanfic_updates.STATUS_FAILED,
                'message': 'Could not stage a copy of the EPUB: %s' % error,
                'staged_path': None,
                'source': source_fingerprint,
            }
        try:
            returncode, stdout, stderr = self._run_plugin(staged_path, force)
        except Exception as error:
            log.error_or_exception(
                'FanFicFare runner failed for book %s: %s', candidate.book_id, error)
            return {
                'status': fanfic_updates.STATUS_FAILED,
                'message': 'Could not run FanFicFare: %s' % error,
                'staged_path': staged_path,
                'source': source_fingerprint,
            }

        if returncode is None:
            fanfic_updates.clear_work_dir(candidate.book_id)
            return None

        output = fanfic_updates.parse_plugin_output(returncode, stdout, stderr)
        if output.status in (fanfic_updates.STATUS_UNSUPPORTED,
                             fanfic_updates.STATUS_FAILED):
            status, message = output.status, output.message
        elif fanfic_updates.files_differ(source_path, staged_path):
            # The staged copy is the authority on whether anything was written;
            # the printed output only explains it.
            status = fanfic_updates.STATUS_UPDATED
            message = output.message if output.status == fanfic_updates.STATUS_UPDATED else (
                'Fetched content differs from the library file')
        else:
            status = fanfic_updates.STATUS_UNCHANGED
            message = output.message if output.status == fanfic_updates.STATUS_UNCHANGED else (
                'No new chapters')

        return {
            'status': status,
            'message': message,
            'staged_path': staged_path,
            'source': source_fingerprint,
        }

    def _store_fetch(self, candidate, outcome):
        """Cache one check outcome, keeping an earlier good result over a failure."""
        book_id = candidate.book_id
        definitive = outcome['status'] in (fanfic_updates.STATUS_UPDATED,
                                           fanfic_updates.STATUS_UNCHANGED)
        existing = fanfic_updates.read_cache_entry(book_id)
        if (not definitive
                and fanfic_updates.cache_entry_is_current(existing, candidate.epub_path)
                and existing.get('has_epub')):
            # A failed or unsupported re-check must not throw away content an
            # earlier check already fetched; "Update" still has something to use.
            fanfic_updates.clear_work_dir(book_id)
            fanfic_updates.prune_entry_files(book_id)
            return

        cached_path = fanfic_updates.cached_epub_path(book_id)
        has_epub = outcome['status'] == fanfic_updates.STATUS_UPDATED
        if has_epub and outcome.get('staged_path'):
            fanfic_updates.promote_staged(book_id, outcome['staged_path'])
        else:
            try:
                os.remove(cached_path)
            except OSError:
                pass
        fanfic_updates.write_cache_entry({
            'book_id': book_id,
            'title': candidate.title,
            'site': candidate.site,
            'status': outcome['status'],
            'message': outcome['message'],
            'source': outcome.get('source'),
            'has_epub': bool(has_epub),
            'fetched_at': time.time(),
        })
        fanfic_updates.prune_entry_files(book_id)

    # -- per-book actions ----------------------------------------------------

    def _missing_epub_result(self, candidate):
        if not candidate.epub_path:
            message = 'No EPUB format is available for this book'
        else:
            message = 'EPUB file was not found on disk'
        return self._result(candidate, fanfic_updates.STATUS_FAILED, message)

    def _check_candidate(self, candidate):
        if not candidate.epub_path or not os.path.isfile(candidate.epub_path):
            return self._missing_epub_result(candidate)

        outcome = self._fetch(candidate, force=False)
        if outcome is None:
            return None
        self._store_fetch(candidate, outcome)
        fanfic_updates.clear_work_dir(candidate.book_id)
        return self._result(candidate, outcome['status'], outcome['message'])

    def _update_candidate(self, candidate):
        if not candidate.epub_path or not os.path.isfile(candidate.epub_path):
            return self._missing_epub_result(candidate)

        book_id = candidate.book_id
        entry = fanfic_updates.read_cache_entry(book_id)
        if fanfic_updates.cache_entry_is_current(entry, candidate.epub_path):
            cached_path = fanfic_updates.cached_epub_path(book_id)
            if entry.get('status') != fanfic_updates.STATUS_UPDATED:
                return self._result(
                    candidate, entry.get('status') or fanfic_updates.STATUS_UNCHANGED,
                    entry.get('message') or '', source=fanfic_updates.SOURCE_CACHE)
            if os.path.isfile(cached_path) and fanfic_updates.files_differ(
                    cached_path, candidate.epub_path):
                kepub_invalidated, error = self._apply(candidate, cached_path)
                if error:
                    return self._result(
                        candidate, fanfic_updates.STATUS_FAILED, error,
                        source=fanfic_updates.SOURCE_CACHE)
                fanfic_updates.clear_cache_entry(book_id)
                return self._result(
                    candidate, fanfic_updates.STATUS_UPDATED,
                    entry.get('message') or 'Applied the fetched update',
                    source=fanfic_updates.SOURCE_CACHE,
                    kepub_invalidated=bool(kepub_invalidated))
            # The entry claims an update but the file is gone or identical to
            # the library: fall through and fetch again.

        outcome = self._fetch(candidate, force=True)
        if outcome is None:
            return None

        if outcome['status'] == fanfic_updates.STATUS_UPDATED:
            kepub_invalidated, error = self._apply(candidate, outcome['staged_path'])
            if error:
                # Keep the fetched copy so a retry can apply it without
                # fetching the story again.
                self._store_fetch(candidate, outcome)
                fanfic_updates.clear_work_dir(book_id)
                return self._result(candidate, fanfic_updates.STATUS_FAILED, error)
            fanfic_updates.clear_work_dir(book_id)
            fanfic_updates.clear_cache_entry(book_id)
            return self._result(
                candidate, fanfic_updates.STATUS_UPDATED, outcome['message'],
                kepub_invalidated=bool(kepub_invalidated))

        self._store_fetch(candidate, outcome)
        fanfic_updates.clear_work_dir(book_id)
        return self._result(candidate, outcome['status'], outcome['message'])

    def _process_candidate(self, candidate):
        if self.mode == fanfic_updates.MODE_UPDATE:
            return self._update_candidate(candidate)
        return self._check_candidate(candidate)

    def run(self, worker_thread):
        self._local_db = db.CalibreDB(expire_on_commit=False, init=True)
        try:
            candidates = fanfic_updates.find_fanfic_candidates(
                session=self._local_db.session,
                library_path=config.get_book_path(),
            )
            if self.book_ids:
                allowed = set(self.book_ids)
                candidates = [item for item in candidates if item.book_id in allowed]

            self.total = len(candidates)
            if not self.total:
                self.progress = 1
                self.message = N_('No fanfic books found')
                self._handleSuccess()
                return

            # Do not keep a metadata.db read transaction open across a long
            # external plugin run. Candidate rows are already detached values.
            self._local_db.session.rollback()

            for index, candidate in enumerate(candidates, start=1):
                if self._cancelled():
                    self.message = N_(
                        'Fanfic update cancelled after %(processed)s/%(total)s',
                        processed=self.processed,
                        total=self.total,
                    )
                    return
                result = self._process_candidate(candidate)
                if result is None:
                    self.message = N_(
                        'Fanfic update cancelled after %(processed)s/%(total)s',
                        processed=self.processed,
                        total=self.total,
                    )
                    return
                self.results.append(result)
                self.processed = index
                self.progress = index / self.total
                if result['status'] == fanfic_updates.STATUS_UPDATED:
                    self.updated += 1
                elif result['status'] == fanfic_updates.STATUS_UNCHANGED:
                    self.unchanged += 1
                elif result['status'] == fanfic_updates.STATUS_UNSUPPORTED:
                    self.unsupported += 1
                else:
                    self.failed += 1
                if result.get('source') == fanfic_updates.SOURCE_CACHE:
                    self.from_cache += 1
                self.message = N_(
                    'Fanfic updates: %(processed)s/%(total)s',
                    processed=self.processed,
                    total=self.total,
                )

            try:
                fanfic_updates.prune_cache()
            except Exception as error:
                log.warning('Fanfic update cache prune failed: %s', error)

            self.progress = 1
            self.message = self._summary_message()
            self._handleSuccess()
        except Exception as error:
            log.error_or_exception('Fanfic update task failed: %s', error)
            try:
                self._local_db.session.rollback()
            except Exception:
                pass
            self._handleError(str(error))
        finally:
            try:
                self._local_db.session.close()
            except Exception:
                pass
