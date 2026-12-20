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

| Option | Assessment |
|---|---|
| Mount/Syncthing from the local machine | Not applicable, the source is OneDrive. |
| One-way sync OneDrive → vServer (e.g. abraunegg/onedrive) | Simplest solution, fork stays small. **Rejected** because no local copy is wanted. Remains the fallback. |
| `rclone mount` with VFS cache | Rejected: changes only via polling, and the cache effectively is a copy. |
| **Graph API directly in the fork** | **Chosen.** No copy, changes via delta query, stable item IDs. Costs more code in the fork. |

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
- Documents are identified by **drive ID + item ID**. The ID stays the same on move and rename, so no checksum matching is needed. Content changes are detected via `cTag`.
- **Webhooks** (change notifications) trigger the delta query immediately. Subscriptions expire after at most ~30 days and must be renewed ([Graph docs](https://learn.microsoft.com/graph/api/resources/subscription)); polling every few minutes as fallback.
- Filter before download: photos and videos are excluded via **excluded paths**. Scans also exist as JPG/PNG, so images in included folders are indexed normally. If a photo does end up there, it can be ignored; optionally a heuristic detects such photos automatically (camera EXIF data, no recognizable text after OCR) and skips them.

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

## Sources as plugins

OneDrive is the first but not the only conceivable source (agreed by the owner, 2026-12-18). The fork therefore separates a **central core** from **source adapters** from the start.

**Core (once in the fork):** integration with the consumer, original proxy for the REST API, outbox and upload approval, blocking of editing features, management of accounts and sync state.

**"Source" interface (per adapter):**

- `changes(cursor)`: changes since the last state (created, modified, moved, deleted), each with a stable ID, plus the new cursor.
- `fetch(item)`: provide the file temporarily (for OCR and download).
- `upload(target, file)`: optional, for uploads from paperless.
- `capabilities`: push notifications or polling only, stable IDs yes/no, upload yes/no.

**Registration:** like upstream parsers via signal or as a separate Django app (cf. consume plugins in `src/documents/plugins/base.py`). This keeps the distance to upstream small.

**Possible adapters:**

| Source | Changes | Stable IDs |
|---|---|---|
| OneDrive/SharePoint (Graph) | Delta + webhook | yes |
| Google Drive | Changes API + push | yes |
| Dropbox | Cursor + longpoll | yes |
| Local folder, SMB, NFS | inotify / polling | no (checksum) |
| WebDAV/Nextcloud, S3 | Polling via ETag | no (checksum) |

**First step:** the interface plus two adapters, OneDrive/SharePoint and local folder. The local adapter is used for testing and shows that the interface is not tailored to Graph.

## Changes in the fork

- Encapsulated Django apps: a core (e.g. `sources`) and one adapter per source (e.g. `sources_onedrive` with OAuth, delta sync as a Celery task, webhook endpoint, fetch, upload).
- Upstream accesses the original directly via `source_path` in about 15 places (files) (consumer, download view, bulk edit, sanity checker, export, workflows …). These accesses should go through **one** helper that returns a temporary copy for Graph documents.
- Features that modify the original (rotate/delete pages, merge/split) are blocked for OneDrive documents or only create new documents.
- Automatic renaming/moving (`FILENAME_FORMAT`, storage paths for existing documents) is disabled.

## Pros and cons compared to the sync variant

- **Pro:** no copy of the originals on the server, no extra storage, stable IDs on move/rename, uploads without an extra sync client.
- **Con:** considerably more fork code and maintenance, slower original download (detour via Microsoft), dependency on Graph limits and token renewal, webhooks need a publicly reachable HTTPS endpoint.

## Open points

- None. Next step: implementation per the epics.
