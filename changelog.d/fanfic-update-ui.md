### Added

- **Fanfic books can be checked and updated from the admin UI.** Books with a
  supported fanfiction URL or the FanFiction/Serial tag are listed with their
  site, cached check and last result. Checks and updates are queued as ordinary
  cancellable background tasks, so several runs can wait and each keeps its own
  status. A check fetches into a cached copy and never writes the library; an
  update installs what the check already fetched instead of fetching again. An
  applied update removes the book's stale derived KEPUB and marks it changed so
  the next Kobo sync rebuilds it. The same actions are on a book's detail page
  and in the NextGen library's multi-select bar, so a check can start from where
  the book is.
