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

Skipped files are counted per run (`ignored`, `filtered`, `unsupported` in the sync status), not stored. An indexed file that becomes excluded or ignored is removed from the index (`excluded`), never from the source. After a rule change the next run must be a full listing: `sources.sync.request_full_resync(drive)`. A run in progress notices that at its next page, stops (status `restart`) and the task queues a new run.

The runner stores the cursor after every page, also inside a full listing. When a full listing is interrupted (throttling, crash), the next run continues at the last stored page; the external IDs seen so far are kept in `<DATA_DIR>/sources/resets/drive-<id>.seen`, so the final "remove what was not listed" step stays correct. If that file is lost, the resumed listing removes nothing and the next full listing catches up.

## Events

| Situation                                                       | Result                                                                                                                        | Counter                 |
| --------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- | ----------------------- |
| New file, size + hash (SHA-256 or source hash) known            | Attached to that document without download; a trashed document is restored                                                    | `attached`              |
| New file, unknown content                                       | Queued (see [Backlog](#backlog)); the consumer attaches it to an identical document by SHA-256 or creates a new one           | `queued`                |
| New image, drive has the photo heuristic on, looks like a photo | Queued; when the backlog downloads it, it is not consumed but put on the ignore list (reason "heuristic"), see below          | `queued`                |
| Known file, same content, new path or name                      | Location updated, no reprocessing                                                                                             | `moved` / `unchanged`   |
| Known file, new content matching another document               | Location moves to that document                                                                                               | `attached`              |
| Known file, new content, document has other files               | Splits off: new document that starts with the old document's metadata                                                         | `split`                 |
| Known file, new content, it is the document's only file         | New version of the document (upstream versioning), metadata kept                                                              | `modified`              |
| File deleted (or missing from a full listing)                   | Location marked deleted; the document goes to the trash when its last file is gone and paperless holds no original of its own | `deleted`               |
| File reappears                                                  | Location and document restored                                                                                                | `restored` / `attached` |
| Document was moved to the trash by a user                       | Left in the trash                                                                                                             | `trashed`               |

Content is compared by the strongest fingerprint both sides have: SHA-256, then the source hash (Graph `quickXorHash`, also computed for local files), then cTag, then size and modification time.

## Photo heuristic (optional)

Photos are meant to be kept out with path rules (e.g. exclude `Camera Roll/`). For photos that still sit in document folders, a drive can switch on the photo heuristic (`photo_heuristic`, off by default; in the UI under "Ignored files" of the source). Code: `src/sources/photos.py`.

- It checks only **new** images (`.jpg`, `.png`, `.tif`, `.heic`, …) after the duplicate match, on the copy the [backlog](#backlog) downloads, never on the file in the source. Files that are already indexed stay, also when the heuristic is switched on later; a copy of an indexed file is attached as usual.
- Image signals give a score: camera make/model, exposure data, GPS and a typical camera aspect ratio (4:3, 3:2, 16:9 with at least 2 megapixels) count for a photo; scanner or scan-app names, scan resolutions (150 dpi and more), grayscale/bilevel images and paper aspect ratios (A series, Letter, Legal) count against it.
- Only a photo suspect (score 2 or more, in practice: camera EXIF) gets a quick Tesseract pass on a grayscale copy of at most 2000 px. With at least `PAPERLESS_SOURCES_PHOTO_MIN_WORDS` words (default 15) it stays a document, so phone shots of receipts and letters are indexed. The pass uses `PAPERLESS_OCR_LANGUAGE` and stops after `PAPERLESS_SOURCES_PHOTO_OCR_TIMEOUT` seconds (default 60).
- When in doubt the file is indexed: unreadable images, missing Tesseract, OCR errors and timeouts never lead to an ignored file.
- A photo is put on the drive's ignore list with reason "heuristic" and is not downloaded again. Re-including it (`DELETE /api/sources/ignored/<id>/`, "Re-include" in the UI) records a `PhotoCheckExemption`, so the next sync indexes it and the heuristic never ignores it again.
- Switching the heuristic off does not re-include files it ignored; they stay in the ignore list until re-included.

## CMYK images

OCRmyPDF rejects CMYK images (usually JPEGs from print or design software). They are parsed from a temporary sRGB copy (`src/sources/cmyk.py`), which is also used for the archive PDF and the thumbnail. An embedded color profile is applied; without one the colors are approximated. The original is only read.

## Backlog

A sync run never downloads files. Files that have to be consumed (new files, new versions, split-off copies) are stored as `PendingItem` rows, and the feeder (`src/sources/backlog.py`) downloads and dispatches them a few at a time. This keeps the initial indexing of a large collection (#35) robust:

- **Limited concurrency.** At most `PAPERLESS_SOURCES_CONSUME_CONCURRENCY` backlog files are consumed at once. Unset, it follows `PAPERLESS_TASK_WORKERS`: one less than the number of Celery workers, at least 2 (so with upstream's default of 1 worker nothing changes; raise `PAPERLESS_TASK_WORKERS` to process more files in parallel). The backlog never floods the Celery queue, the temporary directory or the source's rate limits, and documents from the consume folder, mail or the API are not stuck behind it. Each finished consumption feeds the next file; the sync schedule also feeds (e.g. after a restart).
- **Resumable.** Rows live in the database, so a restart continues where it stopped. Every page of a listing is committed, so an interrupted initial listing keeps what it queued. A file reported again with the same content keeps its row (no second consumption); when a Celery worker starts, files left over from an interrupted run are queued again at once.
- **Restarts and lost workers.** A consumption records when it starts and on which Celery worker. On worker start, everything recorded for this worker or for workers that no longer answer a ping is queued again, as are files whose task had not started. A restart does not use up an attempt (up to 5 times per file, so a file that takes the container down is given up eventually). If such a task is still in the Celery queue, it notices that its row was queued again and ends without consuming anything. A process killed by `PAPERLESS_WORKER_TIMEOUT` or the OOM killer frees its slot at once and counts as a failed attempt. Safety net: a started consumption is fed again 5 minutes after the time limit, one that never started after 2 hours.
- **Task list.** Celery reports nothing when the whole worker is killed, so entries would stay "in progress" (#185). On worker start, `src/sources/interrupted_tasks.py` closes the entries of files queued again (revoked and acknowledged, the backlog retries them itself) and marks every other started entry that no running worker reports as revoked. The backlog token is the Celery task ID, which links a row to its entry.
- **Changes first.** Files from incremental syncs (just saved by a user) are fed before the backlog of a full listing.
- **Bounded retries.** A failed download or consumption is retried up to `PAPERLESS_SOURCES_MAX_ATTEMPTS` (default 3) times, then the file is marked failed with its last error. A new version of the file queues it again; `POST /api/sources/drives/{id}/retry-failed/` (or the admin action) queues all failed files of a drive again. The Sources page shows failed files by cause ("58 problems"), where single files or groups can be retried or put on the ignore list ([API](API.md#failed-files)). Ignoring one only removes its row; if a running sync queues it once more, the feeder drops it without downloading. A source that is offline, throttled or needs a new sign-in pauses its backlog without using up attempts.
- **Follows the source.** A queued file that is deleted, excluded or missing from a full listing leaves the queue.
- **Progress.** The drive endpoints (`/api/sources/drives/`, `/api/sources/status/`) report `backlog`: `pending`, `processing`, `failed`, `done_last_hour` and `eta_seconds` (from the last hour's rate). Without an estimate, `waiting` tells that other drives use all slots, and `stalled_seconds` how long no file was finished (only from one hour on). Finished rows are kept for 24 hours for this estimate.

Consumption completes a row when the consumer stores the file's location; any other end of the `consume_file` task counts as a failed attempt. Each row carries a token that changes whenever it is queued or claimed, so a late result of an outdated consumption never completes a newer change. Prioritizing by folder is not implemented.

## Deleting and renaming in paperless

- Metadata changes, `FILENAME_FORMAT` and storage paths never rename or move a file in a source: indexed documents have no stored original (`filename` is empty), so upstream's file mover skips them. The storage path stays as metadata.
- Moving a document to the trash can be undone; the sync leaves its files alone (`trashed`). Emptying the trash deletes archive, thumbnail and index entry, never the file in the source, and puts the files that were still present on the drive's ignore list (reason "Document deleted"), so the next sync does not index them again. `PAPERLESS_SOURCES_IGNORE_DELETED=false` turns this off.

## Removing a source

Removing a drive or an account deletes paperless' records about it (rules, backlog, ignore list, locations), never a file in the source. By default the documents stay; those without another location have no original any more.

With the option "also delete the documents" (`?delete_documents=true`, #163, `sources.removal`) the documents that exist only there go to the trash first:

- **Which documents.** Those with a location in the removed drives, no location in another source (a file already deleted there does not count) and no file stored by paperless, neither the original nor a version. A document that exists only in two drives removed together is deleted too.
- **In the background.** The request marks the drive (`removal_requested_at`) and deactivates it: nothing is synced, fed from the backlog or uploaded any more. The Celery task waits for a running sync, works in batches and queues itself again after 5 minutes. After a restart the next periodic sync run resumes it; with syncing switched off (`PAPERLESS_SOURCES_ENABLED=false`), removing the source again does.
- **Files being consumed.** The final delete locks the drive and checks again for new documents. A consumption that ends later fails, because the drive is gone, and leaves no document; it shows up as a failed task.
- **Restoring.** A document restored from the trash keeps its metadata, text and archive PDF, but has no original. Adding the source again reconnects unchanged files by their checksum, also with documents still in the trash (they are restored). Emptying the trash puts nothing on an ignore list then, because the drive no longer exists.

## Owner and permissions

Accounts have an owner and users and groups with view and edit permission; a drive uses those of its account or its own (`src/sources/ownership.py`, #179).

- **New documents** start with the owner and permissions of their source. A source without an owner gives documents without an owner, visible to everybody.
- **Workflows** run afterwards: an assigned owner replaces the source's, assigned permissions are added. "Removal" actions of a _Consumption started_ workflow only see values set by other workflows (upstream behavior). To remove the source's owner or permissions, use a _Document added_ workflow.
- **A further file in another source** (same content, one document): the document keeps its owner, or stays without one. The owner of the other source gets edit permission, its users and groups get what they have there. This happens once, when the file is attached, also for uploads stored in a source. Permissions are not withdrawn when the file disappears. Both sides then share tags, notes and custom fields and see the paths in both sources.
- **A changed copy** that is split off gets the owner and permissions of the source it lies in. A new version of a document keeps the document's.
- **Existing documents** change only on request ("Also apply to existing documents"): missing owners are set and permissions added, nothing is replaced or removed. Documents in the trash are not changed. Started by an owner without admin rights, it skips documents of other users.
- **Accounts connected before this feature** pass nothing on until their permissions are saved once, so new documents do not suddenly become private.

Consequences of an owner: users, mobile apps and AI tools see only the documents their account may view, so an API user without superuser rights needs permission on the source. Automatic matching uses only tags, correspondents, document types and storage paths the document's owner may view.

If an owner is deleted, the source stays without an owner; the Sources page shows that its new documents are visible to everybody.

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

## Export and import

`document_exporter` writes references for indexed documents instead of
their originals and exports the sources tables without credentials;
`document_importer` restores them. Details: [EXPORT.md](EXPORT.md).

## End-to-end test

`src/sources/tests/test_e2e.py` runs the whole lifecycle in one scenario with a local share (local adapter) and a OneDrive (Graph adapter against the in-memory Graph fake): first sync with photos and videos filtered, PDF and image scans consumed, an identical file in both sources grouped into one document, a single scan ignored, metadata edited and blocked operations rejected through the REST API, a document deleted and the trash emptied, files moved, modified and deleted in the sources, and a new upload written once into the OneDrive. After every step a ledger compares both sources with what the user (and the one upload) changed; a failure names each file that was created, removed or changed (checksum, size, modification time).
