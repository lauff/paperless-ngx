# How files from sources are indexed

This describes what the sync does with the changes an adapter reports. Code: `src/sources/sync.py` (runner), `src/sources/indexer.py` (event handling), `src/sources/consumer.py` (index-only consumption), `src/sources/duplicates.py` (one document, several locations).

## Principles

- paperless only **reads** a source. A file is copied into `PAPERLESS_SOURCES_TMP_DIR/borrowed/` and the regular consumer processes that copy. No copy is kept under `media/originals/`; archive, thumbnail and search index are stored as usual.
- Every file in a source is a `DocumentLocation`. Files with identical content share one `Document`, so tags, correspondent, custom fields etc. are the same for all copies.
- Everything is idempotent: a page of events may be processed again after an aborted run.

## Filter before download

A file is only downloaded if

1. it is not on the drive's ignore list (by external ID, survives moves),
2. the drive's include/exclude rules include it (see [PATH_RULES.md](PATH_RULES.md)), and
3. an installed parser supports its file extension.

Skipped files are counted per run (`ignored`, `filtered`, `unsupported` in the sync status), not stored. An indexed file that becomes excluded or ignored is removed from the index (`excluded`), never from the source. After a rule change the next run must be a full listing: `sources.sync.request_full_resync(drive)`.

## Events

| Situation                                               | Result                                                                                                                          | Counter                 |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- | ----------------------- |
| New file, size + hash (SHA-256 or source hash) known    | Attached to that document without download; a trashed document is restored                                                      | `attached`              |
| New file, unknown content                               | Copied and queued for index-only consumption; the consumer attaches it to an identical document by SHA-256 or creates a new one | `queued`                |
| Known file, same content, new path or name              | Location updated, no reprocessing                                                                                               | `moved` / `unchanged`   |
| Known file, new content matching another document       | Location moves to that document                                                                                                 | `attached`              |
| Known file, new content, document has other files       | Splits off: new document that starts with the old document's metadata                                                           | `split`                 |
| Known file, new content, it is the document's only file | New version of the document (upstream versioning), metadata kept                                                                | `modified`              |
| File deleted (or missing from a full listing)           | Location marked deleted; the document goes to the trash when its last file is gone and paperless holds no original of its own   | `deleted`               |
| File reappears                                          | Location and document restored                                                                                                  | `restored` / `attached` |
| Document was moved to the trash by a user               | Left in the trash                                                                                                               | `trashed`               |

Content is compared by the strongest fingerprint both sides have: SHA-256, then the source hash (Graph `quickXorHash`, also computed for local files), then cTag, then size and modification time.

## Deleting and renaming in paperless

- Metadata changes, `FILENAME_FORMAT` and storage paths never rename or move a file in a source: indexed documents have no stored original (`filename` is empty), so upstream's file mover skips them. The storage path stays as metadata.
- Moving a document to the trash can be undone; the sync leaves its files alone (`trashed`). Emptying the trash deletes archive, thumbnail and index entry, never the file in the source, and puts the files that were still present on the drive's ignore list (reason "Document deleted"), so the next sync does not index them again. `PAPERLESS_SOURCES_IGNORE_DELETED=false` turns this off.

## Workflows

Indexed files run through workflows like files from the consume folder (source "Consume folder"). Workflow path filters see `/<drive short name>/<path in the drive>`, e.g. `/nas/Taxes/2026/notice.pdf`, so a filter `*/Taxes/*` works for every drive. Barcode splitting and double-sided collation are skipped for indexed files.

## Reading originals

Indexed documents have no stored original. Every upstream feature that reads
one goes through `sources.access` and gets it from the preferred present
location, falling back to the next one:

| Feature                                                                                   | How                                                                                                                                                                                                                           |
| ----------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Download, preview, share links                                                            | Streamed from the source (`open_original`), no temp file; `Content-Length` from the adapter. Archive PDFs and thumbnails are still served from `MEDIA_ROOT`.                                                                  |
| Metadata                                                                                  | Original fetched once and cached like upstream; `original_size` is the size reported by the last sync, nothing is fetched for it.                                                                                             |
| Reprocess, thumbnail regeneration, zone OCR, bulk download, email, workflow email/webhook | A _lease_ (`local_original`): a private copy below `PAPERLESS_SOURCES_TMP_DIR/leases`, shared by all calls for the same document in the same task or request and removed when it ends (or after 6 hours, e.g. after a crash). |

A document that has a stored original is always read from `MEDIA_ROOT`,
even if a source contains a copy.

### When the source can't be reached

If no location can be read, a subclass of `OriginalUnavailable` is raised.
Which one depends on why the locations failed:

| Case                                                                                       | Exception                      | API answer                                                               |
| ------------------------------------------------------------------------------------------ | ------------------------------ | ------------------------------------------------------------------------ |
| Every location is gone (`ItemNotFound`, missing file)                                      | `OriginalMissing`              | 404, as upstream for a missing original (it is a `FileNotFoundError`)    |
| At least one location is only temporarily unreadable (offline, throttled, expired sign-in) | `SourceTemporarilyUnavailable` | 503 `{"detail": "..."}` with code `source_unavailable` and `Retry-After` |

`Retry-After` is the largest delay a throttled adapter asked for, otherwise
60 seconds. The detail text is generic; the adapter's message is only logged.
An expired sign-in (`AuthExpired`) also marks the account as
`reauth_required`, so the sources page asks for a new sign-in.

DRF views (download, preview, metadata, bulk download) turn the 503 into a
normal API error. Share links are plain Django views; there
`sources.middleware.SourceUnavailableMiddleware` answers with a plain-text 503
and `Retry-After`. Everything stored by paperless (document details, content,
notes, thumbnails, archive PDFs) stays available while the source is offline.

## Page and file operations

Rotate, delete pages, edit PDF, remove password, merge, merge as versions and
split are rejected for indexed documents with HTTP 400 and the usual
validation error format (`{"documents": ["..."]}`), before anything is
queued. These operations would produce a changed file, which paperless can't
write back to the source. Other bulk operations (tags, metadata, permissions,
reprocess, zone OCR, delete) work as upstream. The check is in
`sources.operations`.

## Sanity checker

`document_sanity_checker` checks indexed documents without fetching anything
from a source (`sources.sanity`). Thumbnail, archive and content are checked
as upstream. Instead of the original file it reports, as warnings:

- no present location left (all deleted or unreachable),
- present only on inactive drives,
- a location whose SHA-256 differs from the document (the next sync turns it
  into a new version),
- a location whose trash state differs from its document's.

A document without stored original and without any location is reported as
upstream does ("Original of document does not exist.").

## Safety net

Paperless only reads source folders. In case an upstream update adds a new
write path, `sources.protection.ensure_not_in_source()` guards the upstream
helpers that create directories, move files (file mover, trash), delete
files (document cleanup, consumed input files) and remove empty directories:
a path inside a local source folder raises `ProtectedSourcePathError` (a
`PermissionError`) and is logged as an error. The system check
`sources.E002` reports source folders that overlap paperless' own
directories (data, media, consume, scratch, trash, temp).
`src/sources/tests/test_safety_net.py` runs all document operations of the
API against a local source and fails if any file there changes.

Recommended in addition: mount local source folders read-only into the
container (`:ro`). OneDrive/SharePoint sources have no write operations.
