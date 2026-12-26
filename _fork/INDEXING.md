# How files from sources are indexed

This describes what the sync does with the changes an adapter reports. Code: `src/sources/sync.py` (runner), `src/sources/indexer.py` (event handling), `src/sources/consumer.py` (index-only consumption), `src/sources/moves.py` (files moved by hand).

## Principles

- paperless only **reads** a source. A file is copied into `PAPERLESS_SOURCES_TMP_DIR/borrowed/` and the regular consumer processes that copy. No copy is kept under `media/originals/`; archive, thumbnail and search index are stored as usual.
- Every file in a source is a document of its own with one `DocumentLocation`, also if another file has the same content (#188).
- Everything is idempotent: a page of events may be processed again after an aborted run.

## Filter before download

A file is only downloaded if

1. it is not on the drive's ignore list (by external ID, survives moves),
2. the drive's include/exclude rules include it (see [PATH_RULES.md](PATH_RULES.md)), and
3. an installed parser supports its file extension.

Skipped files are counted per run (`ignored`, `filtered`, `unsupported` in the sync status), not stored. An indexed file that becomes excluded or ignored is removed from the index (`excluded`), never from the source. After a rule change the next run must be a full listing: `sources.sync.request_full_resync(drive)`. A run in progress notices that at its next page, stops (status `restart`) and the task queues a new run.

The runner stores the cursor after every page, also inside a full listing. When a full listing is interrupted (throttling, crash), the next run continues at the last stored page; the external IDs seen so far are kept in `<DATA_DIR>/sources/resets/drive-<id>.seen`, so the final "remove what was not listed" step stays correct. If that file is lost, the resumed listing removes nothing and the next full listing catches up.

## Events

| Situation                                                         | Result                                                                                                                                 | Counter               |
| ----------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- | --------------------- |
| New file                                                          | Queued (see [Backlog](#backlog)). The backlog finds out whether it was [moved here](#moved-files); otherwise it becomes a new document | `queued`              |
| New image, drive has the photo heuristic on, looks like a photo   | Queued; when the backlog downloads it, it is not consumed but put on the ignore list (reason "heuristic"), see below                   | `queued`              |
| Known file, same content, new path or name                        | Location updated, no reprocessing                                                                                                      | `moved` / `unchanged` |
| Same path and content, new ID (e.g. the folder was mounted again) | Location updated, no reprocessing                                                                                                      | `unchanged`           |
| Known file, new content                                           | New version of its document (upstream versioning), metadata kept, also if the new content equals that of another document              | `modified`            |
| File deleted (or missing from a full listing)                     | The document goes to the trash; if the file was copied shortly before, the document [follows the copy](#moved-files)                   | `deleted` / `moved`   |
| File reappears                                                    | Location and document restored                                                                                                         | `restored`            |
| Document was moved to the trash by a user                         | Left in the trash; with [Move-Rename-Delete](FILE_OPERATIONS.md#deleting) the file is deleted                                          | `trashed`             |

Content is compared by the strongest fingerprint both sides have: SHA-256, then the source hash (Graph `quickXorHash`, also computed for local files), then cTag, then size and modification time.

## Moved files

A document follows its file when a user moves it. Within a source the adapter recognizes this. Between sources, and in sources without stable IDs, the sync sees a new file and a deleted one, in any order. The content alone can't tell a move from a copy, so `src/sources/moves.py` checks whether the **old file still exists**:

1. **Known to be gone:** the new file takes over its document, also from the trash.
2. **Still listed:** its source is asked. Gone means moved, present means copied.
3. **The old source can't be reached:** the new file is put on hold until that source was synced, at most 24 hours (`held` and `held_for` in the backlog, shown on the Sources page). Then it becomes a new document.
4. **It disappears after the copy was indexed** (a program that copies first and deletes at the end): the old document takes over the copy, and the document created for the copy is deleted for good. Only within 24 hours, and only if nothing was changed on the new document since it was indexed.

The check runs with the source's hash before the download and again with the SHA-256 after it.

- One file takes over exactly one document. Among several, the same source and path is preferred, then the same file name, then the file that disappeared last.
- A document that a user moved to the trash is only taken over if the file reappears in the same source. If Paperless deleted the file with it, only this file itself counts (its ID or its old path).
- A document of which paperless stores the original is never taken over.
- Documents of a removed source are reconnected by their checksum when the source is added again.
- In another source the document keeps its owner and also gets the permissions of the new source (see [Owner and permissions](#owner-and-permissions)).

## Splitting existing documents

Until #188, files with the same content shared one document. After the update, `src/sources/splitting.py` gives every copy its own document, once and in the background:

- **The original document** (ID, links, older versions, history, share links, archive serial number) stays with the file stored by paperless, if there is one, otherwise with the copy that was used for downloads (the source with the highest priority). Every other copy that still exists gets a new document. Locations of deleted files are dropped.
- **The new document** gets the title, correspondent, document type, storage path, dates, tags, custom fields (document links with their counterpart), notes, barcodes, text, archive PDF and thumbnail of the original. Nothing is downloaded or recognized again. Owner and permissions are those of the copy's source, or those of the original document if the source has none.
- **No events:** no workflow, matching or notification runs, and no file in a source is touched. Documents in the trash are split too and stay there.
- **Resumable:** each copy is split in its own transaction, and what is left is read from the database. Syncs, the backlog, uploads and removals wait until it is done; the Sources page shows the progress, and the result for 30 days.
- A document that can't be split is skipped and logged. A full disk stops the split; the next periodic run tries again.
- Exports from before the update can still be imported; their documents are split afterwards.

It can't be undone, so make a [backup](DEPLOYMENT.md) before the update.

## Ignoring files

An ignored file is not indexed, although the path rules include it. The ignore list of a source is under "Rules → Ignored files" on the Sources page. It works by ID, so a file stays ignored when it is renamed or moved within its source.

- **A single file:** "Ignore" next to its path in the document detail (admins). The document leaves the index with the next sync, which is a full listing.
- **Many files:** "Actions → Ignore files" in the document list, for any selection including "All" with filters, at most 5000 documents at once ([#216](https://github.com/lauff/paperless-ngx/issues/216), `src/sources/ignoring.py`). A dialog first says how many files are ignored and how many documents are left out. The documents leave the index right away, without a listing of the source.

**The files stay as they are**, in every [mode of the source](FILE_OPERATIONS.md#mode-of-a-source), also with Move-Rename-Delete and also when the trash is emptied later. That is the difference to deleting the documents, which deletes the files too in that mode.

**The documents** go to the Paperless trash with their tags, fields and notes. To bring them back:

| When                                                  | How                                                                                     | Result                                                      |
| ----------------------------------------------------- | --------------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| In the trash (`PAPERLESS_EMPTY_TRASH_DELAY`, 30 days) | Restore the document from the trash, or "Re-include" the file in the list of its source | The document with everything, and its file is indexed again |
| After the trash was emptied                           | "Re-include" the file                                                                   | A new document; tags, fields and notes are lost             |

- **Left out** are documents whose original is stored in Paperless, whose file is being moved or read as a new version at that moment, and those the user may not delete.
- **Rights:** the same as for deleting the documents (right to change and delete documents; own documents or those without an owner). Re-including on the Sources page requires an admin, restoring from the trash does not.
- An identical copy of an ignored file is a file of its own and is indexed, unless the photo heuristic recognizes it.
- A re-included image is never ignored by the photo heuristic.

## Photo heuristic (optional)

Photos are meant to be kept out with path rules (e.g. exclude `Camera Roll/`). For photos that still sit in document folders, a drive can switch on the photo heuristic (`photo_heuristic`, off by default; in the UI under "Ignored files" of the source). Code: `src/sources/photos.py`.

- It checks only **new** images (`.jpg`, `.png`, `.tif`, `.heic`, …) after the check for [moved files](#moved-files), on the copy the [backlog](#backlog) downloads, never on the file in the source. Files that are already indexed stay, also when the heuristic is switched on later; [Find photos](#find-photos) looks for them.
- Image signals give a score: camera make/model, exposure data, GPS and a typical camera aspect ratio (4:3, 3:2, 16:9 with at least 2 megapixels) count for a photo; scanner or scan-app names, scan resolutions (150 dpi and more), grayscale/bilevel images and paper aspect ratios (A series, Letter, Legal) count against it.
- Only a photo suspect (score 2 or more, in practice: camera EXIF) gets a quick Tesseract pass on a grayscale copy of at most 2000 px. With at least `PAPERLESS_SOURCES_PHOTO_MIN_WORDS` words (default 15) it stays a document, so phone shots of receipts and letters are indexed. The pass uses `PAPERLESS_OCR_LANGUAGE` and stops after `PAPERLESS_SOURCES_PHOTO_OCR_TIMEOUT` seconds (default 60).
- When in doubt the file is indexed: unreadable images, missing Tesseract, OCR errors and timeouts never lead to an ignored file.
- A photo is put on the drive's ignore list with reason "heuristic" and is not downloaded again. Re-including it (`DELETE /api/sources/ignored/<id>/`, "Re-include" in the UI) or restoring its document from the trash records a `PhotoCheckExemption`, so the next sync indexes it and the heuristic never ignores it again.
- Switching the heuristic off does not re-include files it ignored; they stay in the ignore list until re-included.

## Find photos

"Find photos" on the sources page looks for photos among the images that are **already indexed** ([#217](https://github.com/lauff/paperless-ngx/issues/217), `src/sources/photo_search.py`). It works for all active sources and does not depend on the photo heuristic being switched on. The search only suggests; nothing is ignored until an admin confirms it.

| Group                     | Images                                                                                                                   | Selected at first |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------ | ----------------- |
| Photos without text       | Photo suspects (same score as in the heuristic) with fewer than `PAPERLESS_SOURCES_PHOTO_MIN_WORDS` words                | all               |
| Photos with text          | Photo suspects with more words, e.g. receipts and letters taken with a phone                                             | none              |
| Other images without text | No camera data, nothing that speaks for a scan and hardly any text, e.g. from a messenger; also drawings and handwriting | none              |

- **Text:** the words come from the text that Paperless already recognized (of the newest version), so nothing goes through OCR again.
- **Download:** the camera data is at the start of a file, so usually only the first 256 KB are read, more only if that is not enough. GIF and BMP files have no camera data and are not read. The result is stored, and a later search reads only new and changed images.
- **Background:** the search runs in short slices and goes on after a restart. "Stop" pauses it, "Start search" continues it. A source that can't be reached or limits the requests is tried again after a few minutes, the others go on meanwhile. Images that can't be read are counted and not suggested.
- **Ignoring** the selected images does the same as [Ignore files](#ignoring-files): the files stay unchanged in every mode of the source, and the documents go to the trash. The reason in the ignore list is "heuristic".
- **Do not suggest again:** the images that are not selected can be marked as no photos (a `PhotoCheckExemption`, so the heuristic leaves them alone as well). This is on by default where all images were selected. Images that were re-included or restored from the trash are not suggested either.
- Admins only; an admin who is not a superuser sees only documents they may delete. Up to 5000 images of a group are listed at once.

## CMYK images

OCRmyPDF rejects CMYK images (usually JPEGs from print or design software). They are parsed from a temporary sRGB copy (`src/sources/cmyk.py`), which is also used for the archive PDF and the thumbnail. An embedded color profile is applied; without one the colors are approximated. The original is only read.

## Date in the file name

If the name of a file starts with a date as `YYYYMMDD`, this is the creation date of its document: `20261226_Invoice.pdf` gets 2026-12-26 ([#212](https://github.com/lauff/paperless-ngx/issues/212), `src/sources/filename_dates.py`).

- It applies to every new document: files of sources, uploads, the consumption folder and attachments of e-mails.
- It comes before everything paperless finds in the file, also before the metadata of Office files and e-mails. Only a date that an app sends with the upload (`created`) comes first.
- The 8 digits must be at the very start and must not be followed by another digit, so `20261226123456.pdf` does not count. The date must exist, lie after 1900 and not in the future, and not be one of `PAPERLESS_IGNORE_DATES`. Otherwise the date is found as in upstream.
- The date suggestions of a document include it.
- `PAPERLESS_SOURCES_DATE_FROM_FILENAME=false` switches it off (default `true`). It does not depend on `PAPERLESS_SOURCES_ENABLED`.
- Names with separators (`2026-12-26_Invoice.pdf`) are left to upstream's `PAPERLESS_FILENAME_DATE_ORDER`.
- Renaming a file later does not change the date, and neither does a new version of it.

### Correcting existing documents

Existing documents keep their date until "Actions → Date created from file name" is used in the document list. A dialog first shows the documents whose date differs, with the old and the new one; nothing is written until it is confirmed.

- **File name:** for a file in a source its current name, for other documents the name at the upload. If the storage path itself writes the creation date into the file name, that would only confirm the current date, so the name at the time of indexing counts.
- **Dates changed later** (by hand, or by a program through the API) are left alone. A checkbox includes them. Paperless knows them from the history of the document; with `PAPERLESS_AUDIT_LOG_ENABLED=false` it can't tell, and the dialog says so.
- **Files:** if the storage path of a document uses the date, its file is renamed or moved like after any other change, within the [mode of the source](FILE_OPERATIONS.md#mode-of-a-source). The dialog shows the new places, and whether an admin has to confirm them as a [large change](FILE_OPERATIONS.md#large-changes). Files that paperless stores itself follow their storage path as in upstream; the dialog does not list them.
- **Workflows** for "Document Updated" are started for the changed documents.
- Only documents that the user may change are corrected, at most 5000 at once. The change is recorded in the history.

## Backlog

A sync run never downloads files. Files that have to be consumed (new files, new versions) are stored as `PendingItem` rows, and the feeder (`src/sources/backlog.py`) downloads and dispatches them a few at a time. This keeps the initial indexing of a large collection (#35) robust:

- **Limited concurrency.** At most `PAPERLESS_SOURCES_CONSUME_CONCURRENCY` backlog files are consumed at once. Unset, it follows `PAPERLESS_TASK_WORKERS`: one less than the number of Celery workers, at least 2 (so with upstream's default of 1 worker nothing changes; raise `PAPERLESS_TASK_WORKERS` to process more files in parallel). The backlog never floods the Celery queue, the temporary directory or the source's rate limits, and documents from the consume folder, mail or the API are not stuck behind it. Each finished consumption feeds the next file; the sync schedule also feeds (e.g. after a restart).
- **Resumable.** Rows live in the database, so a restart continues where it stopped. Every page of a listing is committed, so an interrupted initial listing keeps what it queued. A file reported again with the same content keeps its row (no second consumption); when a Celery worker starts, files left over from an interrupted run are queued again at once.
- **Restarts and lost workers.** A consumption records when it starts and on which Celery worker. On worker start, everything recorded for this worker or for workers that no longer answer a ping is queued again, as are files whose task had not started. A restart does not use up an attempt (up to 5 times per file, so a file that takes the container down is given up eventually). If such a task is still in the Celery queue, it notices that its row was queued again and ends without consuming anything. A process killed by `PAPERLESS_WORKER_TIMEOUT` or the OOM killer frees its slot at once and counts as a failed attempt. Safety net: a started consumption is fed again 5 minutes after the time limit, one that never started after 2 hours.
- **Task list.** Celery reports nothing when the whole worker is killed, so entries would stay "in progress" (#185). On worker start, `src/sources/interrupted_tasks.py` closes the entries of files queued again (revoked and acknowledged, the backlog retries them itself) and marks every other started entry that no running worker reports as revoked. The backlog token is the Celery task ID, which links a row to its entry.
- **Changes first.** Files from incremental syncs (just saved by a user) are fed before the backlog of a full listing.
- **Bounded retries.** A failed download or consumption is retried up to `PAPERLESS_SOURCES_MAX_ATTEMPTS` (default 3) times, then the file is marked failed with its last error. A new version of the file queues it again; `POST /api/sources/drives/{id}/retry-failed/` (or the admin action) queues all failed files of a drive again. The Sources page shows failed files by cause ("58 problems"), where single files or groups can be retried or put on the ignore list ([API](API.md#failed-files)). Ignoring one only removes its row; if a running sync queues it once more, the feeder drops it without downloading. A source that is offline, throttled or needs a new sign-in pauses its backlog without using up attempts.
- **On hold.** A new file that may have been moved from a source that can't be reached waits without using up attempts or a slot, see [Moved files](#moved-files).
- **Follows the source.** A queued file that is deleted, excluded or missing from a full listing leaves the queue.
- **Progress.** The drive endpoints (`/api/sources/drives/`, `/api/sources/status/`) report `backlog`: `pending`, `processing`, `failed`, `done_last_hour` and `eta_seconds` (from the last hour's rate). Without an estimate, `waiting` tells that other drives use all slots, and `stalled_seconds` how long no file was finished (only from one hour on). Finished rows are kept for 24 hours for this estimate.

Consumption completes a row when the consumer stores the file's location; any other end of the `consume_file` task counts as a failed attempt. Each row carries a token that changes whenever it is queued or claimed, so a late result of an outdated consumption never completes a newer change. Prioritizing by folder is not implemented.

## Deleting and renaming in paperless

- A new title or storage path renames or moves the file in its source if the mode of the source allows it ([FILE_OPERATIONS.md](FILE_OPERATIONS.md)); otherwise only the document changes. `FILENAME_FORMAT` has no effect: indexed documents have no stored original (`filename` is empty), so upstream's file mover skips them.
- Moving a document to the trash can be undone; the sync leaves its files alone (`trashed`). Emptying the trash deletes archive, thumbnail and index entry, never a file in the source (except from the Paperless trash folder, see [FILE_OPERATIONS.md](FILE_OPERATIONS.md#deleting)), and puts the files that were still present on the drive's ignore list (reason "Document deleted"), so the next sync does not index them again. `PAPERLESS_SOURCES_IGNORE_DELETED=false` turns this off.

## Removing a source

Removing a drive or an account deletes paperless' records about it (rules, backlog, ignore list, locations), never a file in the source. By default the documents stay, but have no original any more.

With the option "also delete the documents" (`?delete_documents=true`, #163, `sources.removal`) the documents go to the trash first:

- **Which documents.** Those with a file in the removed drives, unless paperless stores a file of the document itself (the original or a version).
- **In the background.** The request marks the drive (`removal_requested_at`) and deactivates it: nothing is synced, fed from the backlog or uploaded any more. The Celery task waits for a running sync, works in batches and queues itself again after 5 minutes. After a restart the next periodic sync run resumes it; with syncing switched off (`PAPERLESS_SOURCES_ENABLED=false`), removing the source again does.
- **Files being consumed.** The final delete locks the drive and checks again for new documents. A consumption that ends later fails, because the drive is gone, and leaves no document; it shows up as a failed task.
- **Restoring.** A document restored from the trash keeps its metadata, text and archive PDF, but has no original. Adding the source again reconnects unchanged files by their checksum, also with documents still in the trash (they are restored). Emptying the trash puts nothing on an ignore list then, because the drive no longer exists.

## Owner and permissions

Accounts have an owner and users and groups with view and edit permission; a drive uses those of its account or its own (`src/sources/ownership.py`, #179).

- **New documents** start with the owner and permissions of their source. A source without an owner gives documents without an owner, visible to everybody.
- **Workflows** run afterwards: an assigned owner replaces the source's, assigned permissions are added. "Removal" actions of a _Consumption started_ workflow only see values set by other workflows (upstream behavior). To remove the source's owner or permissions, use a _Document added_ workflow.
- **The same file in two sources** is two documents, each with the owner and permissions of its source (#188).
- **A file moved to another source** keeps its document and its owner. The owner of the new source additionally gets edit permission, its users and groups get what they have there. Permissions are not withdrawn later.
- **A new version** of a document keeps the document's.
- **Existing documents** change only on request ("Also apply to existing documents"): missing owners are set and permissions added, nothing is replaced or removed. Documents in the trash are not changed. Started by an owner without admin rights, it skips documents of other users.
- **Accounts connected before this feature** pass nothing on until their permissions are saved once, so new documents do not suddenly become private.

Consequences of an owner: users, mobile apps and AI tools see only the documents their account may view, so an API user without superuser rights needs permission on the source. Automatic matching uses only tags, correspondents, document types and storage paths the document's owner may view.

If an owner is deleted, the source stays without an owner; the Sources page shows that its new documents are visible to everybody.

## Workflows

Indexed files run through workflows like files from the consume folder (source "Consume folder"). Workflow path filters see `/<drive short name>/<path in the drive>`, e.g. `/nas/Taxes/2026/notice.pdf`, so a filter `*/Taxes/*` works for every drive. Barcode splitting and double-sided collation are skipped for indexed files.

**Source and source path** (#206): the triggers _Consumption Started_, _Document Added_, _Document Updated_ and the fork's [tag triggers](WORKFLOWS.md) can be limited to sources ("Filter indexed sources") and to a path in them ("Filter source path"). The path has the syntax of the document list's source path filter (see [API.md](API.md#filter-documents-by-source-and-path)): text means "contains", `*`, `**` and `?` make it a pattern for the whole path. Both combine with all other filters of the trigger and have to fit the same file.

| Trigger                | File that is checked                                                                         |
| ---------------------- | -------------------------------------------------------------------------------------------- |
| Consumption Started    | The indexed file being consumed, also a new version of a file                                |
| Document Added         | The file the document was indexed from                                                       |
| Document Updated       | The current location; moving or renaming a file by hand in its source is no update by itself |
| Tag Assigned / Removed | The current location                                                                         |

- **Documents that are not in a source never match** such a trigger. This includes uploads that go to a source later: when _Consumption Started_ and _Document Added_ run, they are not there yet.
- **Removed sources:** if all selected sources are removed, the trigger matches nothing, instead of everything, until somebody selects another source or removes the restriction.
- "Filter sources" of _Consumption Started_ is upstream's filter for the way a file came in. Indexed files count as "Consume folder" there, so that entry must stay selected.
- _Scheduled_ and _Manual_ triggers do not have these filters.

Stored in `WorkflowTriggerSourceFilter`, code in `src/sources/workflows.py`.

## Reading originals

Indexed documents have no stored original. Every upstream feature that reads
one goes through `sources.access`:

| Feature                                                                                   | How                                                                                                                                                                                                                           |
| ----------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Download, preview, share links                                                            | Streamed from the source (`open_original`), no temp file; `Content-Length` from the adapter. Archive PDFs and thumbnails are still served from `MEDIA_ROOT`.                                                                  |
| Metadata                                                                                  | Original fetched once and cached like upstream; `original_size` is the size reported by the last sync, nothing is fetched for it.                                                                                             |
| Reprocess, thumbnail regeneration, zone OCR, bulk download, email, workflow email/webhook | A _lease_ (`local_original`): a private copy below `PAPERLESS_SOURCES_TMP_DIR/leases`, shared by all calls for the same document in the same task or request and removed when it ends (or after 6 hours, e.g. after a crash). |

The file in the source is the newest version of the document. The original of
an older version no longer exists; its archive PDF stays available.

### When the source can't be reached

If the file can't be read, a subclass of `OriginalUnavailable` is raised.
Which one depends on the reason:

| Case                                                                    | Exception                      | API answer                                                               |
| ----------------------------------------------------------------------- | ------------------------------ | ------------------------------------------------------------------------ |
| The file is gone (`ItemNotFound`, missing file)                         | `OriginalMissing`              | 404, as upstream for a missing original (it is a `FileNotFoundError`)    |
| It is only temporarily unreadable (offline, throttled, expired sign-in) | `SourceTemporarilyUnavailable` | 503 `{"detail": "..."}` with code `source_unavailable` and `Retry-After` |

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

Files in sources are only changed by the queue of file operations through
the adapters ([FILE_OPERATIONS.md](FILE_OPERATIONS.md)), never by upstream code. In case an upstream update adds a new
write path, `sources.protection.ensure_not_in_source()` guards the upstream
helpers that create directories, move files (file mover, trash), delete
files (document cleanup, consumed input files) and remove empty directories:
a path inside a local source folder raises `ProtectedSourcePathError` (a
`PermissionError`) and is logged as an error. The system check
`sources.E002` reports source folders that overlap paperless' own
directories (data, media, consume, scratch, trash, temp).
`src/sources/tests/test_safety_net.py` runs all document operations of the
API against a read-only local source and fails if any file there changes.

Recommended in addition: mount local source folders whose mode is Read Only
read-only into the container (`:ro`).

## Export and import

`document_exporter` writes references for indexed documents instead of
their originals and exports the sources tables without credentials;
`document_importer` restores them. Details: [EXPORT.md](EXPORT.md).

## End-to-end test

`src/sources/tests/test_e2e.py` runs the whole lifecycle in one scenario with a local share (local adapter) and a OneDrive (Graph adapter against the in-memory Graph fake): first sync with photos and videos filtered, PDF and image scans consumed, an identical file in both sources grouped into one document, a single scan ignored, metadata edited and blocked operations rejected through the REST API, a document deleted and the trash emptied, files moved, modified and deleted in the sources, a new upload written once into the OneDrive, and files renamed and moved in both sources once their mode allows it. After every step a ledger compares both sources with what the user and these operations changed; a failure names each file that was created, removed or changed (checksum, size, modification time).
