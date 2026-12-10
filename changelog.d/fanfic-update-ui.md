### Added

- **Fanfic books can be checked and updated from the admin UI.** Books with a
  supported fanfiction URL or the FanFiction/Serial tag are listed with their
  site and last result. Checks and forced updates run as a cancellable
  background task, and an updated book's stale derived KEPUB is removed so the
  next Kobo sync rebuilds it.
