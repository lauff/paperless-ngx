# Uploads back to the sources

New documents that reach paperless as uploads (mobile app, web upload, API, scanner via consume folder, mail) can be written **once** into a source, e.g. a OneDrive folder or a Windows agent share that allows uploads. Afterwards they are indexed documents like every other file in that source. Code: `src/sources/outbox.py`, tasks in `src/sources/tasks.py`, signal handlers in `src/sources/signals.py`.

This is the only place where paperless writes into a source (confirmed by the owner, 2026-12-18): it creates a **new** file, never overwrites one (conflict behavior "rename", e.g. `scan (1).pdf`) and never touches the file again.

## Settings

| Setting                                 | Default       | Meaning                                                                                                                                                                        |
| --------------------------------------- | ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `PAPERLESS_SOURCES_UPLOAD_ENABLED`      | `false`       | Write new uploads into a source. Off: uploads stay in paperless' own storage as upstream. Needs `PAPERLESS_SOURCES_ENABLED`.                                                   |
| `PAPERLESS_SOURCES_UPLOAD_APPROVAL`     | `inbox`       | When an upload is released: `inbox` (no inbox tag left on the document), `immediate` (right after consumption) or `manual` (only via the API/UI). Unknown values mean `inbox`. |
| `PAPERLESS_SOURCES_UPLOAD_DEFAULT_PATH` | empty         | Target template for documents without a storage path (same syntax as a storage path). Empty: such documents wait until a storage path is set.                                  |
| `PAPERLESS_SOURCES_UPLOAD_CRON`         | `*/5 * * * *` | How often the outbox is checked (approvals without a signal, e.g. bulk edits; retries after errors). `disable` turns the periodic run off.                                     |

Uploads to OneDrive/SharePoint additionally need `PAPERLESS_SOURCES_ONEDRIVE_UPLOAD=true` (write permissions, see [GRAPH.md](GRAPH.md)). A Windows agent share must have "uploads allowed" switched on. Local folder sources never accept uploads.

## Flow

1. **Consume as upstream.** The upload runs through the regular consumer: OCR, matching, workflows, AI tools. Its original is stored in `ORIGINALS_DIR` exactly as upstream does it. That stored file is the **outbox**: download, preview and every other feature work unchanged while the document waits. The `post_document` API and its response are unchanged.
2. **Outbox entry.** A `sources.OutboxItem` (status `waiting`) is created for the new document. Index-only documents, new versions of existing documents and everything consumed while uploads are disabled get none. Documents that existed before uploads were enabled are never uploaded.
3. **Target.** The storage path decides where the file goes. Its rendered path is `<drive short name>/<folders>/<file name>`; the extension is appended like upstream does for stored originals. The Sources page shows the short name of every source, with a button to copy it. Example: `business/Invoices/{{ correspondent }}/{{ created_year }}/{{ title }}` puts `Invoice 42.pdf` into `/Invoices/ACME/2026/` of the source with the short name `business`. The target is invalid (status `failed`, with a readable error) if there is no storage path and no default path, the short name is unknown, the source is inactive or does not accept uploads, or the path rules of the source exclude the target (the sync would drop the file again right away). A failed entry is re-checked whenever the document changes.
4. **Approval.** By default an upload is approved when the document has no inbox tag left, so reviewing it in the inbox and removing the tag (by hand, by bulk edit or by a workflow "remove tag" action) sends it. `POST /api/sources/documents/{id}/upload/` approves explicitly (needed in `manual` mode) and retries a failed entry.
5. **Upload.** The Celery task `sources.tasks.upload_document` records the target, marks the entry `uploading` and calls `SourceAdapter.upload(folder, name, file)` once. Source errors (offline, throttled, signed out) put the entry back to `queued` with the error; the periodic run retries it. A refusal by the source (`UploadNotSupported`) marks it `failed`.
6. **Switch-over.** The document gets a `DocumentLocation` for the new file (with the document's SHA-256), `filename` is cleared and paperless' stored copy in `ORIGINALS_DIR` is deleted after the database change committed. From now on the original is read from the source (`sources.access`), file operations are blocked like for every indexed document, and changes to metadata or the storage path have no effect on the file. The entry stays as a record with status `done`.

```text
waiting ──approve──> queued ──task──> uploading ──> done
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

- `GET /api/sources/documents/{id}/` has an `upload` object (or `null`): `status`, `approval` (mode), `approved`, `target` (`/<short name>/<path>`: a live preview while waiting, the uploaded file afterwards), `drive`, `drive_name`, `error`, `attempts`, `uploaded_at`.
- `POST /api/sources/documents/{id}/upload/` approves or retries (requires the right to change the document). `409` with `code` `disabled` or `not_in_outbox`.

## For adapters

`SourceAdapter.can_upload()` says whether a drive accepts uploads at all (configuration only, no network call; default `capabilities.upload`). `upload(folder, name, file)` gets a source path relative to the drive root and must create a new file with conflict behavior "rename". It raises `UploadNotSupported` when the source refuses uploads and `SourceUnavailable`/`Throttled`/`AuthExpired` for temporary problems; it must not leave a partial file behind.
