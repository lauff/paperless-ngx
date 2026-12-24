# File operations: uploads, renaming and moving

paperless can carry changes of a document out on its file in a source, if the source allows it ([#187](https://github.com/lauff/paperless-ngx/issues/187)):

- **Upload:** a new document (mobile app, web upload, API, scanner via consume folder, mail) is written into a source, e.g. a OneDrive folder. Afterwards it is an indexed document like every other file there.
- **Rename and move:** changing the title or the storage path of an indexed document renames or moves its file within the source.

Moving files between sources and deleting them come in later steps of #187. Code: `src/sources/fileops.py` (queue), `targets.py` (where a file belongs), `merging.py` (identical files), `storage_paths.py` (storage locations).

What holds for every operation:

- **The content of a file never changes**, and no file is ever overwritten. If a name is taken, a number is added: `scan (PPL-1).pdf`. Adapters have to refuse a taken name; checking first is not enough.
- **Only a change of the document starts something.** Switching the mode, updating paperless, moving files by hand, or a document whose file does not match its storage path move nothing.
- **Every operation is recorded before it starts** and continues after a restart.

## Mode of a source

Each source has a mode that says what paperless may do with its files. New sources are read only.

| Mode                | API value            | Paperless may                                |
| ------------------- | -------------------- | -------------------------------------------- |
| Read Only (default) | `read_only`          | only read                                    |
| Upload Only         | `upload_only`        | also create new files                        |
| Move-Rename         | `move_rename`        | also rename and move files within the source |
| Move-Rename-Delete  | `move_rename_delete` | also delete files (not available yet)        |

- Admins select it on the Sources page. Only the modes that the source type supports are offered.
- **Local folders:** the folder must be mounted writable for more than Read Only ([DEPLOYMENT.md](DEPLOYMENT.md)); the Sources page warns if it is not.
- **OneDrive/SharePoint:** any mode above Read Only needs write permissions ([GRAPH.md](GRAPH.md)). If the account was connected without them, the Sources page asks to sign in again; until then nothing is written.
- **Windows PC:** the mode is selected per folder in the agent, Paperless only shows it. An agent that is not updated yet only knows "uploads allowed", i.e. Read Only or Upload Only.

## Storage location of a storage path

Each storage path has a **storage location** (German UI: "Ablageort"), selected in the storage path dialog. The path itself contains only folders and the file name.

| Location                   | Effect                                                                              |
| -------------------------- | ----------------------------------------------------------------------------------- |
| Current location (default) | New files stay in paperless' own storage; files in a source move within that source |
| a source                   | New files are written into this source, and files of this source move within it     |
| Paperless                  | New files stay in paperless' own storage                                            |

If the storage path belongs to another place than the file, the file stays where it is until moving between sources is available.

- Example: path `Invoices/{{ correspondent }}/{{ created_year }}/{{ title }}` with the location "Business" puts `Invoice 42.pdf` into `/Invoices/ACME/2026/` of that source.
- A source can be selected by admins, its owner and users who may change it. Only they can afterwards change the path or the location of such a storage path, also through `/api/storage_paths/` (`403`): the path decides where files are written.
- `/api/storage_paths/` is otherwise unchanged. Storage paths created by an app have the location "Current location".
- If the source is removed from Paperless, the storage path keeps its path and is marked; its new files stay in paperless until another location is selected.

## Where a file belongs

| Document                               | Target                                                                   |
| -------------------------------------- | ------------------------------------------------------------------------ |
| in a source, with a storage path       | folder and name of the rendered path                                     |
| in a source, without a storage path    | its folder stays; the file is named after the title                      |
| new upload, storage path with a source | folder and name of the rendered path in that source                      |
| new upload, without a storage path     | `PAPERLESS_SOURCES_UPLOAD_DEFAULT_PATH`, otherwise it stays in paperless |

- Everything the path uses counts: title, correspondent, tags, dates, custom fields, the path itself. With a path that does not use the title, a new title does not rename the file.
- The extension never changes. Characters that Windows, OneDrive or Linux do not accept become `-`, names are cut at 240 bytes.
- The last evaluated target is stored per document (`base_path`, `base_name`). A file moves when the target **differs from that**, not when it differs from its place. After the update, the first evaluation only records the current target of the documents that exist (in the background, about a minute of work every 5 minutes until all are done; a document that is edited before its turn keeps its file name once).
- Removing the storage path moves nothing.
- The target is invalid (status `failed`, with a readable error) if the source was removed or is inactive, lacks write permission, or if its path rules exclude the target: the sync would drop the file from the index right away. It is checked again until it is valid.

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

## Interruptions

The operation is `running` with the path it tries before the source is asked to do anything. After a crash, the next run looks first:

- **Move:** the file is still at the old place (start again), or at the recorded new place with the same content (only the index is updated).
- **Merge:** the own file is only deleted while the other one is still there, unchanged, and its document is not in the trash.
- **Upload:** a file whose ID was recorded is taken over wherever it is. Without an ID, the source is synced, and only a file with the document's content at the recorded target counts; an identical file elsewhere is never mistaken for the upload (#188).

**Sync while an operation is running:** moved files keep their ID, so the sync only updates the path. A new file that may be a running upload waits in the backlog (`fileops.expects`). A file that a listing missed because it was moved meanwhile is looked up before its document is trashed (`fileops.protects`).

**Trash:** the operation of a document in the trash waits, and continues after restoring it. One that has started is finished.

## REST API

- `GET /api/sources/documents/{id}/` has a `file_operation` object, `null` if there is nothing to say: `status`, `kind` (`upload`, `move`), `cause` (`change`, `indexing`), `target` (`/<short name>/<path>`), `drive`, `drive_name`, `error`, `attempts`, `finished_at`, `can_retry`.
- `POST /api/sources/documents/{id}/file-operation/retry/` tries again (requires the right to change the document). `204` if the file is where it belongs, `409` with `code` `disabled` or `no_file_operation`.
- `GET /api/sources/file-changes/`, `file-changes/summary/`, `POST file-changes/confirm/` and `file-changes/reject/` with `{"documents": [...]}` or `{"all": true}` (admins): large changes.

## For adapters

See [ADAPTER.md](ADAPTER.md#writing-operations).
