# Changelog

Changes in how the sync behaves, newest first. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.1] - 2026-12-26

### Added

- The "News Explorer Favorites" shortcut, ready to add to the Shortcuts app.

## [0.3.0] - 2026-12-26

### Added

- Articles favorited in News Explorer are added to Raindrop, in Unsorted and tagged only
  `_readlater`, and to GoodLinks as unread without tags. If a favorite is already
  bookmarked, it becomes unread in both apps and keeps its tags and collection. This
  happens once per favorite, and nothing is ever changed in News Explorer. It needs the
  "News Explorer Favorites" shortcut.
- GoodLinks and News Explorer are opened in the background before a sync if they aren't open.

## [0.2.0] - 2026-12-26

### Added

- Full two-way sync: every bookmark, read or unread, is now in both apps.
- Tags sync both ways. The first match gives both apps the union; after that, adding
  or removing a tag in one app does the same in the other. Upper and lower case
  count as the same tag.
- Links marked unread in GoodLinks get the `_readlater` tag in Raindrop, even if they
  were only ever saved in GoodLinks. The tag is never created in GoodLinks.
- A sync that would delete more than 25 bookmarks, or mark more than 25 as read, stops
  and sends a notification. `--force` overrides this.
- Both libraries are saved to a backup file before the first full sync.

### Changed

- The Raindrop tag for unread bookmarks is `_readlater` instead of `unread`.
- Deleting a bookmark in one app moves it to the Trash in the other. Before, it only
  cleared the unread status. If an app has several copies of a bookmark, this happens
  once the last one is gone.
- Bookmarks on `api.raindrop.io`, including files uploaded to Raindrop, are skipped.

### Fixed

- Adding a sub-tag such as `fonts/sans` in GoodLinks, which then drops `fonts`, no longer
  removes `fonts` in Raindrop.
- Old pages that now redirect to the same address each keep their own GoodLinks link.

## [0.1.0] - 2026-12-25

### Added

- First version: Raindrop bookmarks tagged `unread` are added to GoodLinks as unread, and
  marking them read or unread syncs both ways, every 5 minutes.
