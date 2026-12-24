# Architecture: index-only fork with OneDrive via Microsoft Graph

Status: 2026-12-18, basis for discussion (nothing built yet). Implementation plan: GitHub epics #5–#15.

## Context

- Documents live in **several OneDrive accounts** (personal and business) and in **SharePoint libraries**, about **1 TB** in total. They continue to be managed manually there.
- paperless-ngx (this fork) runs as **Docker on a vServer**. The vServer can be scaled as needed.
- **No local copy of the originals** on the vServer: the fork reads documents directly online via the **Microsoft Graph API** (owner's decision, 2026-12-18).
- Only **documents** are indexed, no photos and no videos.
- Uploads (app, scan, API) go **back to OneDrive**. paperless rules (storage path) decide where exactly.

In general: for OCR the server has to read the file. Full text, thumbnails and, where needed, archive PDFs are therefore always stored on the server, regardless of how the originals are read.

## Compared options

| Option                                                    | Assessment                                                                                               |
| --------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| Mount/Syncthing from the local machine                    | Not applicable, the source is OneDrive.                                                                  |
| One-way sync OneDrive → vServer (e.g. abraunegg/onedrive) | Simplest solution, fork stays small. **Rejected** because no local copy is wanted. Remains the fallback. |
| `rclone mount` with VFS cache                             | Rejected: changes only via polling, and the cache effectively is a copy.                                 |
| **Graph API directly in the fork**                        | **Chosen.** No copy, changes via delta query, stable item IDs. Costs more code in the fork.              |

## Target design

```
OneDrive / SharePoint (account 1..n)
   ▲   │  delta query + webhook (changes)
   │   │  download on demand (OCR, original download)
   │   ▼
   │  paperless (fork)
   │    ├─ Graph source: accounts, tokens, delta sync, fetch, upload
   │    └─ DB, index, thumbnails, archive (scans only) in separate volumes
   │
   └── upload (outbox) after classification and approval
```

### 1. Connection and accounts

- One app registration in Entra ID for "accounts in any organizational directory and personal Microsoft accounts", so personal and business accounts use the same app.
- Delegated permissions `Files.Read.All` and `Sites.Read.All` (for SharePoint libraries), the `ReadWrite` variants for uploads, plus `offline_access`.
- SharePoint libraries are drives of their own and are handled like a OneDrive: own delta query, own webhook. Which libraries are indexed is selected per account. One refresh token per account, encrypted in the DB.
- Business tenants: the owner can grant admin consent for the app.

### 2. Detecting changes

- One **delta query** per drive: the first run returns everything, later runs only changes (created, modified, moved, renamed, deleted).
- Files (locations) are identified by **drive ID + item ID**. The ID stays the same on move and rename, so no checksum matching is needed for that. Content changes are detected via `cTag`. Content hashes are used to recognize files that were moved between sources (see [One file, one document](#one-file-one-document)) and as identity fallback for sources without stable IDs.
- **Webhooks** (change notifications) trigger the delta query immediately. Subscriptions expire after at most ~30 days and must be renewed ([Graph docs](https://learn.microsoft.com/graph/api/resources/subscription)); polling every few minutes as fallback.
- Filter before download, using the source's include/exclude rules (see [Path rules](#path-rules-include-and-exclude), issue #64): photos and videos are excluded via **excluded paths**. Scans also exist as JPG/PNG, so images in included folders are indexed normally. If a photo does end up there, it can be ignored; optionally a heuristic detects such photos automatically (camera EXIF data, no recognizable text after OCR) and skips them.

### 3. Indexing

- New or changed documents are downloaded into a **temporary directory**, sent through the regular consumer pipeline (OCR, thumbnail, classification) and deleted afterwards.
- Archive PDFs only for scans without a text layer (OCR mode `skip_noarchive`).
- Initial indexing: 1 TB is transferred once (not stored). Graph throttles heavy use (HTTP 429), hence a queue with retries and limited concurrency.

### 4. Original download via the REST API

- `/api/documents/<id>/download/` and `/preview/` stay the same. The fork fetches the original via Graph on demand and **streams** it through (proxy). Redirecting to the pre-signed Graph download URL would be faster but riskier with apps and AI tools.
- Thumbnails and archive PDFs are still served locally.

### 5. Uploads back to OneDrive

- An upload goes through classification as upstream (matching, workflows, AI tools).
- The **storage path** determines the target, with the account as first path segment, e.g. `business/Invoices/{{ correspondent }}/{{ created_year }}`.
- The file stays in a local **outbox** until the document is approved (inbox tag removed). Then it is uploaded via Graph with conflict behavior "rename" (never overwrite); afterwards the document is switched to the new item ID and the outbox file is deleted.
- **Exception to the core rule (confirmed by the owner, 2026-12-18):** paperless creates a **new** file here once, after approval and in the folder given by the storage path. From then on it is user-managed and never moved, renamed or deleted.
- Implemented as described in [UPLOADS.md](UPLOADS.md): the outbox is paperless' own stored original in `ORIGINALS_DIR` (no consumer change), approval by default when the inbox tag is removed.

## Sources as plugins

OneDrive is the first but not the only conceivable source (agreed by the owner, 2026-12-18). The fork therefore separates a **central core** from **source adapters** from the start.

**Core (once in the fork):** integration with the consumer, original proxy for the REST API, outbox and upload approval, blocking of editing features, management of accounts and sync state.

**"Source" interface (per adapter):** implemented as `SourceAdapter` in `src/sources/adapters.py`; guide and contract tests: [ADAPTER.md](ADAPTER.md).

- `changes(cursor)`: changes since the last state (created, modified, moved, deleted), each with a stable ID, plus the new cursor.
- `fetch(item)`: provide the file temporarily (for OCR and download).
- `upload(target, file)`: optional, for uploads from paperless.
- `capabilities`: push notifications or polling only, stable IDs yes/no, upload yes/no.

**Registration:** like upstream parsers via signal or as a separate Django app (cf. consume plugins in `src/documents/plugins/base.py`). This keeps the distance to upstream small.

**Possible adapters:**

| Source                                                    | Changes                  | Stable IDs         |
| --------------------------------------------------------- | ------------------------ | ------------------ |
| OneDrive/SharePoint (Graph)                               | Delta + webhook          | yes                |
| Google Drive                                              | Changes API + push       | yes                |
| Dropbox                                                   | Cursor + longpoll        | yes                |
| Local folder, SMB, NFS                                    | inotify / polling        | no (checksum)      |
| Windows PC (agent, [protocol](WINDOWS_AGENT_PROTOCOL.md)) | FileSystemWatcher + push | yes (NTFS file ID) |
| WebDAV/Nextcloud, S3                                      | Polling via ETag         | no (checksum)      |

**First step:** the interface plus two adapters, OneDrive/SharePoint and local folder. The local adapter is used for testing and shows that the interface is not tailored to Graph.

## Path rules (include and exclude)

When a file source is added (a OneDrive, a SharePoint library, a local folder …), the user specifies which paths are **included** and which are **excluded**. Rules can be edited later; changes apply retroactively.

**Rule format:** one glob expression per rule, gitignore-like (full reference: [PATH_RULES.md](PATH_RULES.md)):

- Paths, folders, file patterns and extensions in one syntax: `Finance/**`, `**/Camera Roll/**`, `*.pdf`, `Scans/*.{jpg,png}`, `**/~$*`.
- `*` matches within one path segment, `**` across segments, `?` one character, `{a,b}` alternatives, `[abc]` character classes.
- A trailing `/` matches folders only (`Archive/` excludes the folder and everything below it).
- Matching is case-insensitive by default (OneDrive and SharePoint are case-insensitive); configurable per source.

**Relative and absolute expressions:**

| Form                      | Example                                                                                                                              | Meaning                                                                                                                     |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------- |
| Absolute (leading `/`)    | `/Documents/Finance/**`                                                                                                              | Anchored at the **root of the source** (the drive, library or selected root folder).                                        |
| Absolute, native path     | `/mnt/onedrive-export/Documents/**` (local), `https://contoso.sharepoint.com/sites/HR/Shared Documents/Policies/**` (SharePoint URL) | Accepted when it lies inside the source; normalized to the source-root form on save. Paths outside the source are rejected. |
| Relative (no leading `/`) | `Scans/**`, `*.pdf`, `Camera Roll/`                                                                                                  | Matches at **any depth** below the source root.                                                                             |

**Evaluation:**

1. A file is a candidate if it matches at least one include rule. If a source has no include rules, everything is included.
2. A candidate is dropped if it matches any exclude rule. **Exclude always wins**, independent of order.
3. Then the file type filter (MIME types supported by the parsers) and the list of individually ignored files apply.
4. Rules are evaluated **before** download, on the path and name from the source's metadata.

**Defaults:** new sources get a suggested rule set that the user can change: include document types (`*.pdf`, `*.{jpg,jpeg,png,tif,tiff}`, office formats), exclude typical photo and video locations (`Camera Roll/`, `Pictures/`, `Bilder/`, `Videos/`, `**/*.{mp4,mov,heic,raw}`) and temp/system files (`**/~$*`, `**/.*`).

**Preview:** while adding or editing a source, a dry run shows how many files (and example paths) would be included and excluded, and a test field answers "would this path be indexed?".

## One file, one document

Decision (owner, 2026-12-24, #188): **every file in a source is a document of its own.** Files with the same content are separate documents, as with upstream's default handling of duplicates: the tab "Duplicates" of a document and the filter in the document list show them, because both compare checksums. This replaces the decision of 2026-12-20 (one document with several locations), which caused too many special cases once files can be renamed, moved and deleted by paperless (#187).

**Model:** an indexed document has exactly one `DocumentLocation` that exists (drive, external ID, path, ETag/cTag, hashes, status). Tags, text, archive PDF and thumbnail belong to that file only.

**Moved by hand:** a file that a user moves keeps its document. Within a source the adapter tells (stable IDs, inodes). Between sources, a move looks like a new file plus a deleted one; what tells it from a copy is whether the old file still exists. See [Moved files](INDEXING.md#moved-files).

| Event                        | Effect                                                       |
| ---------------------------- | ------------------------------------------------------------ |
| Created                      | New document, or the document of a file that was moved here  |
| Moved/renamed                | Update the location's path                                   |
| Content modified             | New version of its own document, whatever the new content is |
| Deleted / excluded by a rule | The document goes to the trash                               |

**Documents from before #188** that stood for several files are split once in the background, see [Splitting existing documents](INDEXING.md#splitting-existing-documents).

**REST API:** unchanged. `/api/sources/documents/{id}/` tells where the file of a document is.

**Uploads** keep upstream's duplicate handling (`PAPERLESS_CONSUMER_DELETE_DUPLICATES`); the setting has no effect on files from sources.

## Changes in the fork

- Encapsulated Django apps: a core (e.g. `sources`) and one adapter per source (e.g. `sources_onedrive` with OAuth, delta sync as a Celery task, webhook endpoint, fetch, upload).
- Upstream rejects duplicate checksums in the consumer (`pre_check_duplicate`); for files from sources this check is skipped.
- Upstream accesses the original directly via `source_path` in about 15 places (files) (consumer, download view, bulk edit, sanity checker, export, workflows …). These accesses should go through **one** helper that returns a temporary copy for Graph documents.
- Features that modify the original (rotate/delete pages, merge/split) are blocked for OneDrive documents or only create new documents.
- Automatic renaming/moving (`FILENAME_FORMAT`, storage paths for existing documents) is disabled.

## Pros and cons compared to the sync variant

- **Pro:** no copy of the originals on the server, no extra storage, stable IDs on move/rename, uploads without an extra sync client.
- **Con:** considerably more fork code and maintenance, slower original download (detour via Microsoft), dependency on Graph limits and token renewal, webhooks need a publicly reachable HTTPS endpoint.

## Open points

- None. Next step: implementation per the epics.
