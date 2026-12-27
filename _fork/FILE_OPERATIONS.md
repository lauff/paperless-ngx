# File operations: uploads, renaming, moving and deleting

paperless can carry changes of a document out on its file in a source, if the source allows it ([#187](https://github.com/lauff/paperless-ngx/issues/187)):

- **Upload:** a new document (mobile app, web upload, API, scanner via consume folder, mail) is written into a source, e.g. a OneDrive folder. Afterwards it is an indexed document like every other file there.
- **Rename and move:** changing the title or the storage path of an indexed document renames or moves its file, also into another source or into paperless' own storage.
- **Delete and restore:** deleting an indexed document deletes its file, into the recycle bin of the source where it has one; restoring the document brings it back.

Code: `src/sources/fileops.py` (queue), `targets.py` (where a file belongs), `transfers.py` (between sources and into paperless), `merging.py` (identical files), `deletion.py` and `on_purpose.py` (deleting), `storage_paths.py` (storage locations).

What holds for every operation:

- **The content of a file never changes**, and no file is ever overwritten. If a name is taken, a number is added: `scan (PPL-1).pdf`. Adapters have to refuse a taken name; checking first is not enough.
- **Only a change of the document starts something.** Switching the mode, updating paperless, moving files by hand, or a document whose file does not match its storage path move nothing.
- **Every operation is recorded before it starts** and continues after a restart.

## Mode of a source

Each source has a mode that says what paperless may do with its files. New sources are read only.

| Mode                | API value            | Paperless may                              |
| ------------------- | -------------------- | ------------------------------------------ |
| Read Only (default) | `read_only`          | only read                                  |
| Upload Only         | `upload_only`        | also create new files                      |
| Move-Rename         | `move_rename`        | also rename files and move them, also away |
| Move-Rename-Delete  | `move_rename_delete` | also delete files with their documents     |

Moving a file into another source needs Move-Rename on the old and at least Upload Only on the new one; moving it into paperless needs Move-Rename on the old one. Removing the old file is part of the move. Nothing is moved or copied out of a source with a lower mode.

- Admins select it on the Sources page. Only the modes that the source type supports are offered.
- **Local folders:** the folder must be mounted writable for more than Read Only ([DEPLOYMENT.md](DEPLOYMENT.md)); the Sources page warns if it is not.
- **OneDrive/SharePoint:** any mode above Read Only needs write permissions ([GRAPH.md](GRAPH.md)). If the account was connected without them, the Sources page asks to sign in again; until then nothing is written.
- **Windows PC:** the mode is selected per folder in the agent, Paperless only shows it. An agent that is not updated yet only knows "uploads allowed", i.e. Read Only or Upload Only.

## Storage location of a storage path

Each storage path has a **storage location** (German UI: "Ablageort"), selected in the storage path dialog. The path itself contains only folders and the file name.

| Location                   | Effect                                                                              |
| -------------------------- | ----------------------------------------------------------------------------------- |
| Current location (default) | New files stay in paperless' own storage; files in a source move within that source |
| a source                   | The files go into this source, wherever they are now                                |
| Paperless                  | The files go into paperless' own storage, wherever they are now                     |

Changing the storage location of a storage path is a change of all its documents.

Which documents get a storage path automatically is described in [STORAGE_PATHS.md](STORAGE_PATHS.md).

- Example: path `Invoices/{{ correspondent }}/{{ created_year }}/{{ title }}` with the location "Business" puts `Invoice 42.pdf` into `/Invoices/ACME/2026/` of that source.
- A source can be selected by admins, its owner and users who may change it. Only they can afterwards change the path or the location of such a storage path, also through `/api/storage_paths/` (`403`): the path decides where files are written.
- `/api/storage_paths/` is otherwise unchanged. Storage paths created by an app have the location "Current location".
- If the source is removed from Paperless, the storage path keeps its path and is marked; its new files stay in paperless until another location is selected.

## Where a file belongs

| Document                               | Target                                                                   |
| -------------------------------------- | ------------------------------------------------------------------------ |
| in a source, with a storage path       | folder and name of the rendered path                                     |
| in a source, without a storage path    | its folder stays; the file is named after the title                      |
| stored by paperless, location a source | folder and name of the rendered path in that source                      |
| in a source, location Paperless        | what upstream makes of the storage path (`name_01.pdf` if it is taken)   |
| new upload, without a storage path     | `PAPERLESS_SOURCES_UPLOAD_DEFAULT_PATH`, otherwise it stays in paperless |

- Everything the path uses counts: title, correspondent, tags, dates, custom fields, the path itself. With a path that does not use the title, a new title does not rename the file.
- The extension never changes. Characters that Windows, OneDrive or Linux do not accept become `-`, names are cut at 240 bytes.
- The last evaluated target is stored per document (`base_path`, `base_name`). A file moves when the target **differs from that**, not when it differs from its place. After the update, the first evaluation only records the current target of the documents that exist (in the background, about a minute of work every 5 minutes until all are done; a document that is edited before its turn keeps its file name once). Documents that paperless stores and that had a storage path with a source before the update stay for the same reason.
- Documents with several versions can't be moved into or out of paperless' own storage (`refused`): a source has only one file per document. Between sources they move with their current file.
- Removing the storage path moves nothing.
- The target is invalid (status `failed`, with a readable error) if the source was removed or is inactive, lacks write permission, or if its path rules exclude the target: the sync would drop the file from the index right away. It is checked again until it is valid.

## Move to storage path

Documents that were indexed before their source got a move mode stay where they are, because their target does not change. "Actions → Move to storage path" in the document list sorts them on request (`src/sources/sorting.py`):

- The dialog first shows what would happen: old and new paths, files that would be merged with an identical one, and every file that stays, with the reason (no storage path, mode of the source, path rules, no permission to change the document). Nothing is written until it is confirmed; then exactly the listed documents are moved.
- The preview uses paperless' index and does not ask the sources. If something changes in between, or a name is taken, the usual rules apply: numbers are added, changed files are synced first.
- Afterwards these are ordinary operations: documents with an inbox tag wait, and [large changes](#large-changes) need a confirmation.
- At most 5000 documents at once. The entry is only there if a source allows moving, or a storage path leads into a source.

Correcting [creation dates from file names](INDEXING.md#correcting-existing-documents) also moves files: those whose storage path uses the date.

## Settings

| Setting                                        | Default       | Meaning                                                                                                                                       |
| ---------------------------------------------- | ------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| `PAPERLESS_SOURCES_CONFIRM_FILE_CHANGES_ABOVE` | `50`          | If one change affects more files than this, an admin has to confirm it on the Sources page. `0`: never ask.                                   |
| `PAPERLESS_SOURCES_UPLOAD_DEFAULT_PATH`        | empty         | Target for uploads without a storage path: `<short name of the source>/<path>`, same syntax as a storage path. Empty: they stay in paperless. |
| `PAPERLESS_SOURCES_UPLOAD_CRON`                | `*/5 * * * *` | How often waiting operations are looked at again (retries, restarts, changes without a signal). `disable` turns the periodic run off.         |

### Update from versions with `PAPERLESS_SOURCES_UPLOAD_ENABLED`

`PAPERLESS_SOURCES_UPLOAD_ENABLED`, `PAPERLESS_SOURCES_ONEDRIVE_UPLOAD` and `PAPERLESS_SOURCES_UPLOAD_APPROVAL` no longer exist. The database migration reads them **once**, so leave them set during the update and remove them afterwards (a system check, `sources.W001`, reminds of them):

- `UPLOAD_ENABLED` off or missing: every source becomes Read Only.
- `UPLOAD_ENABLED` on: Windows folders with "uploads allowed" become Upload Only, OneDrive sources too if `ONEDRIVE_UPLOAD` was on as well. Everything else becomes Read Only.
- Storage paths that start with the short name of a source are converted if uploads were on: the source becomes the storage location, the short name is removed from the path. If uploads were off, the first folder may just have the same name, so nothing is changed. Both kinds are listed on the Sources page, where an admin confirms, converts or keeps them.

## Flow

One row per document (`sources.FileOperation`) holds the last evaluated target and the current operation.

```text
idle ──target changed──> waiting ──no inbox tag──> collected ──> queued ──> running ──> done
                            │                          │  ^         ^          │
                            │                          v  │confirm  └──────────┘
                            │                       confirm          obstacle: later again
                            └─> failed (target invalid, or refused by the source)
                            └─> refused (mode: only the document changed)
```

1. **Evaluate.** Upstream's file mover (`documents/file_moves.py`) sees every change that can affect a file name. Its first line calls `fileops.document_changed`. If the source's mode does not allow the operation, the change stays in paperless, the document says so (`refused`), and it counts as evaluated: allowing it later moves nothing. "Try again" on the document does.
2. **Inbox.** A document with an inbox tag waits, so it can be reviewed first. Several changes meanwhile lead to one operation.
3. **Dispatch.** A few seconds after the last change, what was collected is counted ([large changes](#large-changes)) and queued.
4. **Run.** One Celery task per source (`run_file_operations`) works through the queue, one file at a time, protected by a file lock. Target, inbox tag and mode are evaluated again right before each operation.

Uploads run through the regular consumer first (OCR, matching, workflows, AI tools). Until the upload, the original is paperless' own stored file in `ORIGINALS_DIR`, exactly as in upstream. Afterwards the document gets a `DocumentLocation`, `filename` is cleared and the stored file is deleted, once the database change is committed.

### Obstacles

| Obstacle                                   | What happens                                                                       |
| ------------------------------------------ | ---------------------------------------------------------------------------------- |
| source offline, throttled, signed out      | everything for this source waits and continues after its next successful sync      |
| old source of a file offline               | only this file waits, others for the same target go on                             |
| file open in another program               | again after 1, 2, 4 … 60 minutes                                                   |
| file changed since the last sync           | the source is synced first; an outdated state never moves a file                   |
| file moved by hand                         | the new place is taken over; without a storage path the file is then renamed there |
| source refuses (permissions, invalid name) | `failed`; only another target or "Try again" starts it again                       |

### Large changes

If one change affects more files than `PAPERLESS_SOURCES_CONFIRM_FILE_CHANGES_ABOVE`, all of them wait (`confirm`) until an admin confirms or rejects them on the Sources page, together or one by one. After rejecting, the files stay where they are until their target changes again; the change in paperless is kept.

- Changes within 10 minutes count as one, so a large change cannot pass in small groups. Confirmed files are not counted again.
- **While indexing:** if matching or a workflow assigns a storage path to a new file, the move is only collected as long as the source still has files in its backlog. Then all of them are counted per source, together with those of the last 24 hours. An admin can decide earlier.

### Identical files

If paperless moves a file into a folder that already has a file with the same content (compared byte by byte via SHA-256), **only the file in the folder is kept** and the documents are merged:

- The document of the remaining file keeps its values and gets what it lacks: tags, notes, custom fields, correspondent, document type, ASN. Document links that point to the other document point to it. No workflows run.
- The other document goes to the trash, without a connection to a file.
- Both files are kept if the documents have different owners or permissions, if the moved one has older versions, if the document of the other file is in the trash, or if that file is not indexed because of the rules.
- If the other file is not indexed yet, the move waits.
- Copies that somebody put into the same folder by hand are left alone.

In paperless' own storage this only happens when a file comes from a source; how upstream sorts the documents that are already there does not change.

## Between sources and into paperless

Within a source a move is one atomic step. Two folders of the same OneDrive or of the same local file system can do that as well (`SourceAdapter.move_directly`). Everything else takes these steps, also a move to another file system within a local source:

1. **Copy** to a temporary file at the target, check it, and only then give it its name.
2. **Verify** that the new file has the same content (hash reported by the source, or read again).
3. **Switch over** in one transaction: the document uses the new file, the old one is recorded as still to be removed (`old_file`).
4. **Remove** the old file, into the recycle bin of the source if it has one. Only if it is unchanged and the new one is there.

- If the old file was changed in the meantime, it is kept: the document returns to it, the copy is removed if nobody changed it, and the move starts again with the new content once that is synced.
- If the old file can't be removed (mode lowered, no permission), the document returns to it too, and the operation is `failed`. If it is only open, or its source offline, the removal is tried again; the document uses the new file meanwhile.
- If the source changes the content while saving, the original stays and the operation is `failed`. SharePoint is [reported](https://learn.microsoft.com/en-us/answers/questions/513739/sharepoint-modifying-internal-file-structure-of-wo) to do this with Office files.
- The document keeps its ID and everything assigned to it, gets the permissions of the new source like any file there, and the file keeps its modification date where the source allows it.
- A document that moved into paperless is a normal document of upstream: its storage paths, rotating, splitting, deleting.
- If two sources show the same folder (e.g. a folder and one of its subfolders), a file is not moved onto itself; the operation fails with a message.

**What does not move along:** the version history, sharing links and permissions of the file in OneDrive/SharePoint.

## Deleting

With **Move-Rename-Delete**, the file is deleted right away when its document goes to paperless' trash. In all other modes it stays, as described in [INDEXING.md](INDEXING.md).

- **Only on purpose:** in the UI, through the API, by bulk edit or by a workflow. [Ignoring files](INDEXING.md#ignoring-files), path rules, removing a source, a missing file and merging identical files are something else and never delete a file this way. Documents that were already in the trash when the mode was switched on keep their files.
- **Only the indexed file:** if it was changed since, it stays, and the Sources page lists it with the reason. Copies elsewhere are documents of their own.
- If the source is offline or the file is open, the document is in the trash at once and the file is deleted later. Restoring the document before that cancels it; emptying the trash does not.
- More than `PAPERLESS_SOURCES_CONFIRM_FILE_CHANGES_ABOVE` files at once wait for a confirmation on the Sources page, like other [large changes](#large-changes). Rejecting keeps the files; the documents stay in the trash.

### Where deleted files go

| Source              | Place                                                                                                                         |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| OneDrive/SharePoint | Microsoft's recycle bin                                                                                                       |
| Local folder        | the Paperless trash folder if it is switched on, otherwise deleted for good                                                   |
| Windows PC          | the Recycle Bin of Windows; on drives without one the trash folder of the PC if it is switched on, otherwise deleted for good |

The **Paperless trash folder** is a folder in the source, by default `/.paperless-trash`. It is switched on when Move-Rename-Delete is selected; path and switch are next to the mode on the Sources page. It is never indexed, whatever the path rules say, and can't be the target of a storage path. A folder with indexed files can't be selected. After changing it, files in the old folder are still found and still not indexed. An identical file that is removed in a move (see above) goes there too, also with Move-Rename.

A Windows PC has one trash folder for all its folders, which is selected in the agent ([WINDOWS_AGENT.md](WINDOWS_AGENT.md#deleting)).

### Restoring and emptying the trash

| Where the file is                                | Restoring the document                                                              | Emptying the trash           |
| ------------------------------------------------ | ----------------------------------------------------------------------------------- | ---------------------------- |
| Paperless trash folder                           | moved back to its old place, on a name conflict as `name (PPL-1).pdf`               | the file is deleted for good |
| recycle bin of a personal OneDrive               | restored through Graph                                                              | stays in the recycle bin     |
| Recycle Bin of a Windows PC                      | restored by the agent; only by hand on file systems without file IDs                | stays in the Recycle Bin     |
| recycle bin of OneDrive for Business, SharePoint | only by hand, Graph can't do it; the document says so                               | stays in the recycle bin     |
| deleted for good                                 | the document comes back without its file: metadata, text and the archive PDF remain | –                            |

- A file that the user restores in the source is connected to its document again by the next sync, which also takes the document out of the trash. If the document was deleted permanently, the file is indexed as a new one.
- A document that was merged with an identical one gets its own file back, or a new copy of the remaining one. If neither is possible it stays in the trash.

One row per file (`sources.DeletedFile`) holds where it is and what its document asks for (`wanted`: `deleted`, `restored`, `purged`), so any order of deleting, restoring and emptying ends in the right state. It is stored before the source is asked, and it has no foreign key to the document, because emptying the trash must not cancel a deletion that waits.

## Interruptions

The operation is `running` with the path it tries before the source is asked to do anything. After a crash, the next run looks first:

- **Move:** the file is still at the old place (start again), or at the recorded new place with the same content (only the index is updated).
- **Merge:** the own file is only deleted while the other one is still there, unchanged, and its document is not in the trash.
- **Between sources:** before the switch the document still has its old file. A copy at the recorded path with the same content is used, otherwise the move starts again. After the switch only the removal is left (`transfers.recover`). If the new file is gone by then, the document returns to the old one. An unfinished copy in paperless' own storage is removed.
- **Deleting:** if the file is not at its place, the trash folder is searched for it (`SourceAdapter.find_removed`). A source with a recycle bin can only answer that it is gone from its place. **Restoring:** the path is recorded before each attempt; a file with the same content there is the restored one.
- **Source removed in the meantime:** the document stays with, or returns to, the file whose source still exists.
- **Upload:** a file whose ID was recorded is taken over wherever it is, if its content is still the same. Without an ID, the source is synced, and only a file with the document's content at the recorded target counts; an identical file elsewhere is never mistaken for the upload (#188).

**Sync while an operation is running:** moved files keep their ID, so the sync only updates the path. A new file that may be a running upload, or an old file that still has to be removed, waits in the backlog (`fileops.expects`). A file that a listing missed because it was moved meanwhile is looked up before its document is trashed (`fileops.protects`).

**Trash:** the operation of a document in the trash waits, and continues after restoring it. One that has started is finished.

## REST API

- `GET /api/sources/documents/{id}/` has a `file_operation` object, `null` if there is nothing to say: `status`, `kind` (`upload`, `move`, `transfer` into another source, `store` in paperless), `cause` (`change`, `indexing`), `target` (`/<short name>/<path>`, for `store` the path in paperless' own storage), `drive`, `drive_name`, `error`, `attempts`, `finished_at`, `can_retry`.
- `POST /api/sources/documents/{id}/file-operation/retry/` tries again (requires the right to change the document). `204` if the file is where it belongs, `409` with `code` `disabled` or `no_file_operation`.
- `GET /api/sources/file-changes/`, `file-changes/summary/`, `POST file-changes/confirm/` and `file-changes/reject/` with `{"documents": [...]}` or `{"all": true}` (admins): large changes.
- `POST /api/sources/storage-moves/preview/` and `storage-moves/` with a selection like upstream's bulk operations (`{"documents": [...]}` or `{"all": true, "filters": {...}, "excluded_documents": [...]}`): what "Move to storage path" would do (`moves`, `refused`, `in_place`, `needs_confirmation`), and doing it (`count`, `needs_confirmation`). Requires the right to change the documents; others are listed as `refused`.
- `deleted_file` in the document's answer: after restoring a document, its file if it is not back (`status`, `place`, `path`, `error`, `can_retry`), otherwise `null`. `POST …/deleted-file/retry/` tries again. `on_delete` says what deleting the document does with its file: `keep`, `recycle_bin`, `trash_folder` or `gone`.
- `file-deletions/` works like `file-changes/` (admins): files of deleted documents that wait for a confirmation or failed, `?status=confirm` or `failed`; `confirm/`, `reject/`, and for failed ones `retry/` and `dismiss/` (the file stays).

## For adapters

See [ADAPTER.md](ADAPTER.md#writing-operations).
