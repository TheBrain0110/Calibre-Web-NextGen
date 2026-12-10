# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""Background task that checks and updates fanfic EPUBs with FanFicFare."""

import os

from flask_babel import lazy_gettext as N_

from .. import config, db, helper, logger
from ..services import fanfic_updates
from ..services.worker import CalibreTask, STAT_CANCELLED, STAT_ENDED

log = logger.create()


class TaskFanficUpdate(CalibreTask):
    def __init__(self, book_ids=None, force=False,
                 timeout=fanfic_updates.DEFAULT_UPDATE_TIMEOUT_SECONDS,
                 runner=None, task_message=None):
        super(TaskFanficUpdate, self).__init__(task_message or N_('Fanfic updates'))
        self.book_ids = sorted({
            int(book_id) for book_id in (book_ids or [])
            if str(book_id).isdigit() and int(book_id) > 0
        })
        self.force = bool(force)
        self.timeout = timeout
        self.runner = runner or fanfic_updates.run_plugin_update
        self.results = []
        self.processed = 0
        self.total = 0
        self.updated = 0
        self.unchanged = 0
        self.unsupported = 0
        self.failed = 0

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

    def _record(self, candidate, output):
        result = {
            'book_id': candidate.book_id,
            'title': candidate.title,
            'site': candidate.site,
            'status': output.status,
            'message': output.message,
            'kepub_invalidated': False,
        }
        if output.status == fanfic_updates.STATUS_UPDATED:
            try:
                result['kepub_invalidated'] = fanfic_updates.invalidate_derived_kepub(
                    candidate.epub_path)
            except OSError as error:
                result['status'] = fanfic_updates.STATUS_FAILED
                result['message'] = (
                    'EPUB was updated, but the stale KEPUB could not be removed: %s'
                    % error)
                return result

            try:
                book = self._local_db.get_book(candidate.book_id)
                if book is None:
                    raise LookupError('book %s is no longer in the library' % candidate.book_id)
                # last_modified drives Kobo's entitlement fingerprint and sync
                # selection. set_dirty stays off: FanFicFare already wrote the
                # new content, and a metadata write-back must not replace it.
                helper.mark_book_modified(book, set_dirty=False)
                self._local_db.session.commit()
            except Exception as error:
                self._local_db.session.rollback()
                result['status'] = fanfic_updates.STATUS_FAILED
                result['message'] = (
                    'EPUB was updated, but the library record could not be marked '
                    'changed: %s' % error)
        return result

    def _process_candidate(self, candidate):
        if not candidate.epub_path:
            return {
                'book_id': candidate.book_id,
                'title': candidate.title,
                'site': candidate.site,
                'status': fanfic_updates.STATUS_FAILED,
                'message': 'No EPUB format is available for this book',
                'kepub_invalidated': False,
            }
        if not os.path.isfile(candidate.epub_path):
            return {
                'book_id': candidate.book_id,
                'title': candidate.title,
                'site': candidate.site,
                'status': fanfic_updates.STATUS_FAILED,
                'message': 'EPUB file was not found on disk',
                'kepub_invalidated': False,
            }

        try:
            returncode, stdout, stderr = self.runner(
                candidate.epub_path,
                force=self.force,
                timeout=self.timeout,
                cancelled=self._cancelled,
            )
        except Exception as error:
            log.error_or_exception(
                'FanFicFare runner failed for book %s: %s', candidate.book_id, error)
            return {
                'book_id': candidate.book_id,
                'title': candidate.title,
                'site': candidate.site,
                'status': fanfic_updates.STATUS_FAILED,
                'message': 'Could not run FanFicFare: %s' % error,
                'kepub_invalidated': False,
            }

        if returncode is None:
            return {
                'book_id': candidate.book_id,
                'title': candidate.title,
                'site': candidate.site,
                'status': fanfic_updates.STATUS_FAILED,
                'message': 'Cancelled',
                'kepub_invalidated': False,
            }
        return self._record(candidate, fanfic_updates.parse_plugin_output(
            returncode, stdout, stderr))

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
                self.message = N_(
                    'Fanfic updates: %(processed)s/%(total)s',
                    processed=self.processed,
                    total=self.total,
                )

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
