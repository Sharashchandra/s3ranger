# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.6.0] - 2026-12-21

### Added

- Pagination-aware object list filtering for large S3 buckets ([#67](https://github.com/Sharashchandra/s3ranger/issues/67)):
  - Glob wildcards (`*`, `?`) and explicit prefix syntax (`^prefix` / `prefix*`) with automatic S3 `Prefix` pushdown for leading literals (e.g., `2026-*.parquet` pushes `2026-` to S3 `ListObjectsV2`)
  - Bounded, cancellable streaming scans for arbitrary substring and wildcard queries across unloaded pages — discarding non-matches per page for `O(matches)` memory, pausing after 10 pages (10,000 keys) or 200 new matches, and resuming via `Ctrl+n`, `Enter`, banner click, or scrolling past 80%
  - Hard 10,000-match memory ceiling and clickable scan-more banner (`#object-filter-more-banner`)
  - Honest partial-result status badges (`matched/total+ loaded · Enter: scan/S3 prefix`) and two-stage `Esc` (first stops an active scan while keeping found matches, second closes the filter and restores the base prefix in `O(1)` with zero S3 calls)

### Changed

- 10x UI responsiveness and multi-layer in-memory caching across virtualized lists, filtering, and modals:
  - Virtual list fast paths: ASCII/icon display-width & cropping fast paths, hoisted uniform-height geometry rebuilds with lazy offset tables, pre-compiled frozen Rich `Style` tuples and cached padding strips for near-zero per-frame allocations, and memoized object column layout resolution
  - Incremental local filter narrowing for `ObjectList` and `BucketList`, direct `key_lower` matching for substring/prefix/suffix/regex filters, faster object transformation and sorting, coalesced 40 ms UI updates during streaming S3 scans, and elimination of redundant footer refreshes on filter keystrokes
  - Bounded in-memory TTL/LRU caches in `S3ListingCache` for S3 filter/scan results (128 entries), object metadata & tags (128 entries, invalidated on edit or prefix mutation), and decoded/indexed text previews (32 MiB byte cap, max 16 entries, invalidated on mutation), plus `stat`-keyed AWS profile discovery caching, memoized filter query parsing, and shared background pool reuse in `ObjectInfoModal`
- Promoted `Ctrl+a` (`Select All`) directly into the browse-mode contextual footer and only show the `Actions` overflow menu (`a +N more`) in selection mode when valid actions exceed the terminal width (removing redundant `a Actions` whenever all shortcuts already fit, as well as browse-level `Upload`, `Sort`, `Filter`, `Select`, and `Select All` entries)
- Required an explicit single-file selection with `Space` before inspecting metadata and tags with `i`
- Extended the object filter input across the full bar width, removed keyboard shortcut hints from the filter bar, and added a mouse-clickable `Enter` button at the end of `#object-filter-bar`

### Fixed

- Fixed bottom border clipping on the object filter text input (`#object-filter-input`) while keeping `#object-filter-bar` at its existing 3-row height
- Fixed editing the object filter input after a server-side prefix search so follow-up edits immediately re-filter locally and allow running new server queries
- Fixed deleting all visible filtered or first-page items so it no longer navigates up to the parent prefix when unmatched or unloaded objects remain
- Fixed `Ctrl+r` while `#object-filter-input` is focused to refresh the object list instead of the bucket list
- Prevented sparse local filters on paginated prefixes from triggering unintended background pagination fetches

## [1.5.0] - 2026-12-17

### Added

- Contextual footer (`ContextualFooter`) that adapts key hints between browse and selection modes with overflow indicators
- Contextual actions popup menu (`a`) listing valid actions for the current selection or focused item
- Object filter and prefix jump bar (`Ctrl+f`) supporting live local substring filtering, server-side prefix search, and direct jumps to `s3://bucket/prefix` or path prefixes
- Copy URL modal (`y`) to copy `s3://` URIs, HTTPS URLs, or generate time-limited presigned URLs
- Object info modal (`i`) to inspect object properties (size, ETag, storage class, content type, last modified) and view, add, edit, or remove custom metadata and S3 object tags
- Live AWS profile, region, custom endpoint, and theme switcher (`Ctrl+g`) with optional config persistence, plus Textual Command Palette (`Ctrl+p`) integration
- Determinate byte-level transfer progress bars with throughput speed, ETA, and `Esc`/button cancellation across downloads, uploads, copies, and moves
- High-scale performance and stress-test suite (`pytest -m stress`) guarding startup latency, 10,000-object virtualization, large-file preview search, S3 pipelining, cache concurrency, and navigation races

### Changed

- Replaced per-row DOM widget trees in the bucket list, object list, and bulk download/delete modals with O(1) line-API virtualized list views (`0` child DOM widgets, dirty-line repaints, cached theme palettes)
- Added thread-safe in-memory TTL LRU listing cache (`S3ListingCache`, 120s TTL, 256 entries), cached pre-transformed UI objects, raised default page sizes to 1,000 for buckets and objects, and added background next-page prefetching
- Reused a shared `boto3` S3 client (`max_pool_connections=64`), increased parallel transfer concurrency (`MAX_TRANSFER_WORKERS=16`), pipelined directory downloads/copies/deletes/uploads starting from page 1, and added zero-`HEAD` fast paths for small-file directory downloads (`< 8 MiB`) and copies (`< 5 GiB`)
- Improved startup latency and responsiveness by switching config reads to stdlib `tomllib`, lazily loading `boto3`, the Textual app, file picker, and secondary modals, removing the unused `awscli` runtime dependency, offloading preview indexing to a worker thread with O(1)-allocation substring search, and using O(1) `frozenset` conflict checks in the rename modal

## [1.4.0] - 2026-10-16

### Added

- Read-only preview of text files smaller than 10 MB, with scrolling and case-insensitive search
- Preview one file selected with `Space` by pressing `p`, preserving the selection and list position when closing
- Support for approved text, data, configuration, and source-code extensions, with UTF-8 and BOM-marked UTF-16 decoding
- GitHub Actions workflow (`publish.yml`) to build, validate, and publish release wheels to TestPyPI and PyPI
- Comprehensive automated test suite covering unit tests, 49 visual SVG snapshots across terminal sizes and themes, Docker RustFS integration tests, and a 90% line/branch coverage gate

### Fixed

- Unsupported extensions and binary content are rejected in preview instead of displaying a hex dump
- Pressing `Enter`, `F3`, or `Shift+F3` with an empty search query preserves focus; `Ctrl+f` focuses the preview search field
- Fixed `s3://` URI parsing so object keys containing `#` or `?` are preserved intact instead of truncated

## [1.3.0] - 2026-01-18

### Added

- Copy (`c`) and move (`m`) functionality for files and folders within the same bucket or across different S3 buckets
- Interactive destination selection screen (`MoveScreen`) for choosing the target bucket and prefix during copy/move operations
- Progress modal indicator during copy and move operations

## [1.2.1] - 2025-12-28

### Added

- Configurable download directory via CLI (`--download-directory`) and config file (`download_directory`)
- Priority-based fallback for download directory: CLI → Config → `~/Downloads/` → Current working directory
- Warning notifications when download directory falls back to a different path

### Fixed

- Fixed crash when opening file picker in download modal if `~/Downloads/` doesn't exist

## [1.2.0] - 2025-12-27

### Added

- Multi-select checkboxes (`Space`) in the object list with action gating based on selection count
- Multi-file download modal and multi-file delete modal for batch operations within the same prefix
- Pagination for bucket list (250 buckets per page) and object list (25 objects per page)
- Infinite scroll: more items load automatically as you scroll down using mouse or arrow keys
- Server-side bucket filtering when bucket pagination is enabled
- Toggle pagination on or off via config file (`enable_pagination`), `s3ranger configure`, or CLI flags (`--enable-pagination` / `--disable-pagination`)
- Updated keybindings documentation in the Help modal

### Changed

- Simplified credential handling: `--aws-access-key-id`, `--aws-secret-access-key`, and `--aws-session-token` are now only supported via CLI arguments (no longer supported in `~/.s3ranger.config`, which relies on AWS profiles)
- Updated credential priority order for clarity and predictability, falling back to `boto3`'s default credential resolution chain when no CLI credentials or profile are configured

### Fixed

- Fixed actions being applied to the focused object instead of selected objects
- Fixed pagination not triggering when scrolling with the mouse

## [1.1.0] - 2025-08-23

### Added

- Sorting functionality for the object list (`Ctrl+s` sort overlay) — sort objects by name, type, modification date, and size in ascending or descending order

### Fixed

- Fixed sorting by file size not ordering objects accurately

## [1.0.0] - 2025-08-17

### Initial Release

- Terminal-based user interface for browsing and managing AWS S3 buckets and objects
- Browse S3 buckets with live filtering and navigate through object hierarchies with calculated folder sizes
- Upload, download, delete, and rename S3 files and folders with animated progress indicators
- Support for custom AWS endpoints (displayed in the title bar), AWS profiles, and explicit credentials
- Persistent configuration via `~/.s3ranger.config` and `s3ranger configure`, plus `--version` CLI flag and Help modal (`Ctrl+h` / `F1`)
- Multiple UI themes (GitHub Dark, Dracula, Solarized, Sepia)

[1.6.0]: https://github.com/Sharashchandra/s3ranger/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/Sharashchandra/s3ranger/compare/b456903...v1.5.0
[1.4.0]: https://github.com/Sharashchandra/s3ranger/compare/v1.3.0...b456903
[1.3.0]: https://github.com/Sharashchandra/s3ranger/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/Sharashchandra/s3ranger/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/Sharashchandra/s3ranger/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/Sharashchandra/s3ranger/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/Sharashchandra/s3ranger/releases/tag/v1.0.0
