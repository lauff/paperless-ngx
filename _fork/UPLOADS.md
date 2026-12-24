# Uploads back to the sources

New documents that reach paperless as uploads (mobile app, web upload, API, scanner via consume folder, mail) can be written into a source, e.g. a OneDrive folder or a shared folder of a Windows PC. Afterwards they are indexed documents like every other file in that source. Code: `src/sources/outbox.py` and `src/sources/storage_paths.py`, tasks in `src/sources/tasks.py`, signal handlers in `src/sources/signals.py`.

Paperless creates a **new** file, never overwrites one (conflict behavior "rename", e.g. `scan (1).pdf`) and does not touch the file afterwards. Renaming, moving and deleting files in sources is planned in [#187](https://github.com/lauff/paperless-ngx/issues/187).

## Mode of a source

Each source has a mode that says what paperless may do with its files. New sources are read only.

| Mode                | API value            | Paperless may                                  |
| ------------------- | -------------------- | ---------------------------------------------- |
| Read Only (default) | `read_only`          | only read                                      |
| Upload Only         | `upload_only`        | also create new files                          |
| Move-Rename         | `move_rename`        | also move and rename files (not available yet) |
| Move-Rename-Delete  | `move_rename_delete` | also delete files (not available yet)          |

- Admins select it on the Sources page. Only the modes that the source type supports are offered; local folders are read only.
- **OneDrive/SharePoint:** any mode above Read Only needs write permissions ([GRAPH.md](GRAPH.md)). If the account was connected without them, the Sources page asks to sign in again; until then nothing is written.
- **Windows PC:** the mode is set per folder in the agent ("uploads allowed"), Paperless only shows it.

## Storage location of a storage path

Each storage path has a **storage location** (German UI: "Ablageort"), selected in the storage path dialog. The path itself contains only folders and the file name.

| Location                   | Effect                                                                                 |
| -------------------------- | -------------------------------------------------------------------------------------- |
| Current location (default) | New files stay in paperless' own storage, indexed files where they are, as in upstream |
| a source                   | New files are written into this source, into the folder given by the path              |
| Paperless                  | New files stay in paperless' own storage                                               |

- Example: path `Invoices/{{ correspondent }}/{{ created_year }}/{{ title }}` with the location "Business" puts `Invoice 42.pdf` into `/Invoices/ACME/2026/` of that source.
- A source can be selected by admins, its owner and users who may change it. Only they can afterwards change the path or the location of such a storage path, also through `/api/storage_paths/` (`403`): the path decides where files are written.
- `/api/storage_paths/` is otherwise unchanged. Storage paths created by an app have the location "Current location".
- If the source is removed from Paperless, the storage path keeps its path and is marked; its new files stay in paperless until another location is selected.

## Settings

| Setting                                 | Default       | Meaning                                                                                                                                         |
| --------------------------------------- | ------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `PAPERLESS_SOURCES_UPLOAD_DEFAULT_PATH` | empty         | Target for documents without a storage path: `<short name of the source>/<path>`, same syntax as a storage path. Empty: they stay in paperless. |
| `PAPERLESS_SOURCES_UPLOAD_CRON`         | `*/5 * * * *` | How often the outbox is checked (changes without a signal, e.g. bulk edits; retries after errors). `disable` turns the periodic run off.        |

### Update from versions with `PAPERLESS_SOURCES_UPLOAD_ENABLED`

`PAPERLESS_SOURCES_UPLOAD_ENABLED`, `PAPERLESS_SOURCES_ONEDRIVE_UPLOAD` and `PAPERLESS_SOURCES_UPLOAD_APPROVAL` no longer exist. The database migration reads them **once**, so leave them set during the update and remove them afterwards (a system check, `sources.W001`, reminds of them):

- `UPLOAD_ENABLED` off or missing: every source becomes Read Only.
- `UPLOAD_ENABLED` on: Windows folders with "uploads allowed" become Upload Only, OneDrive sources too if `ONEDRIVE_UPLOAD` was on as well. Everything else becomes Read Only.
- Storage paths that start with the short name of a source are converted if uploads were on: the source becomes the storage location, the short name is removed from the path. If uploads were off, the first folder may just have the same name, so nothing is changed. Both kinds are listed on the Sources page, where an admin confirms, converts or keeps them.

## Flow

1. **Consume as upstream.** The upload runs through the regular consumer: OCR, matching, workflows, AI tools. Its original is stored in `ORIGINALS_DIR` exactly as upstream does it. That stored file is the **outbox**: download, preview and every other feature work unchanged while the document waits. The `post_document` API and its response are unchanged.
2. **Outbox entry.** A `sources.OutboxItem` (status `waiting`) is created for the new document. Index-only documents, new versions of existing documents and everything consumed while `PAPERLESS_SOURCES_ENABLED` is off get none. Without a source as storage location the entry has no effect and is not shown; selecting one later still uploads the file.
3. **Target.** The storage location and the rendered path decide where the file goes ([above](#storage-location-of-a-storage-path)); the extension is appended like upstream does for stored originals. The target is invalid (status `failed`, with a readable error) if the source was removed, is inactive, is read only or lacks write permission, or if its path rules exclude the target (the sync would drop the file again right away). A failed entry is re-checked whenever the document changes.
4. **Inbox.** The upload waits while the document has an inbox tag, so it can be reviewed first. Removing the tag (by hand, by bulk edit or by a workflow) sends it. Without an inbox tag it is sent right after consumption. `POST /api/sources/documents/{id}/upload/` retries a failed entry.
5. **Upload.** The Celery task `sources.tasks.upload_document` records the target, marks the entry `uploading` and calls `SourceAdapter.upload(folder, name, file)` once. The mode of the source is checked again right before. Source errors (offline, throttled, signed out) put the entry back to `queued` with the error; the periodic run retries it. A refusal by the source (`UploadNotSupported`) marks it `failed`.
6. **Switch-over.** The document gets a `DocumentLocation` for the new file (with the document's SHA-256), `filename` is cleared and paperless' stored copy in `ORIGINALS_DIR` is deleted after the database change committed. From now on the original is read from the source (`sources.access`), file operations are blocked like for every indexed document, and changes to metadata or the storage path have no effect on the file. The entry stays as a record with status `done`.

```text
waiting ─no inbox tag> queued ──task──> uploading ──> done
   │  ^                                   │
   │  └──────── document changed ─────────┤ source error: back to queued
   └─ invalid target ──> failed           └ refused by the source: failed
```

## No second upload, no duplicate import

- **Sync sees the new file** (webhook right after the upload, or the next run): once the switch-over is done, the sync knows the file by its ID. Before that, the file is queued like any new one, but the backlog leaves it alone while an upload to that drive with the same file name and size is running (`outbox.expects`).
- **One upload at a time:** a lock per outbox entry; a second task for the same entry returns `busy`.
- **Crash between upload and switch-over:** the entry is still `uploading` with its target recorded, and with the ID of the new file as soon as the source has confirmed it. The next attempt syncs the target drive first. A file with the recorded ID is taken over wherever it is now. Without an ID, only a file with the document's content at the recorded target counts (also with a number added because of a name conflict); an identical file elsewhere is never mistaken for the upload (#188). If neither is there, the document is uploaded again.
- **Trash:** moving a waiting document to the trash also hides its outbox entry; restoring the document brings it back.

## REST API

- `GET /api/sources/documents/{id}/` has an `upload` object (`null` if the document stays in paperless): `status`, `target` (`/<short name>/<path>`: a live preview while waiting, the uploaded file afterwards), `drive`, `drive_name`, `error`, `attempts`, `uploaded_at`.
- `POST /api/sources/documents/{id}/upload/` retries a failed upload (requires the right to change the document). `409` with `code` `disabled` or `not_in_outbox`.

## For adapters

`Capabilities.modes` lists the modes an adapter supports (derived from `upload`); `external_mode` means that the mode is set outside Paperless. `SourceAdapter.can_upload()` says whether a drive accepts uploads: the capability and the mode of the drive (configuration only, no network call). `needs_sign_in()` is true if the mode needs permissions that the account does not have yet. `upload(folder, name, file)` gets a source path relative to the drive root and must create a new file with conflict behavior "rename". It raises `UploadNotSupported` when the source refuses uploads and `SourceUnavailable`/`Throttled`/`AuthExpired` for temporary problems; it must not leave a partial file behind.
