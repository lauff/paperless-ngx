# Windows agent protocol (v1, draft)

The Windows agent makes files on a Windows PC available to the index-only fork. paperless runs on a server that cannot reach the PC, so the **agent opens the connection**: one long-lived WebSocket over HTTPS, outbound only. No ports are opened on the PC.

- Server side: source adapter `windows_agent` in `src/sources_windows_agent/` (epic [#95](https://github.com/lauff/paperless-ngx/issues/95)).
- Agent side: separate repository [lauff/paperless-windows-agent](https://github.com/lauff/paperless-windows-agent) (.NET 10, tray app).

This document is the contract between both sides. Changes to it need a matching change on both sides and, if incompatible, a new protocol version.

## Overview

```
 Windows PC                                   vServer (Docker)
 ┌─────────────────────────┐   WSS (443)    ┌──────────────────────────────────────────┐
 │ paperless agent         │ ─────────────▶ │ reverse proxy ─▶ paperless web (ASGI)     │
 │  - shared folders       │  outbound only │   AgentConsumer  /ws/sources/agent/       │
 │  - local index+journal  │                │        ▲  │ channel layer (Redis)          │
 │  - hashes (SHA-256,     │                │        │  ▼                                │
 │    QuickXorHash)        │                │   WindowsAgentAdapter (Celery worker,     │
 │  - uploads into shares  │                │   download proxy in web process)          │
 └─────────────────────────┘                └──────────────────────────────────────────┘
```

- The agent shares **folders** ("shares"). Each share enabled by an admin becomes one `SourceDrive` of the `windows_agent` account that represents the paired PC.
- The server asks, the agent answers: `list`, `changes`, `stat`, `list_folder`, `download`, `upload`, `move`, `delete`. The only unsolicited agent messages are `hello`, `changes_available`, `heartbeat` and share updates.
- What the server may do in a share is limited by its **mode**, which the user selects per folder on the PC ([Modes](#modes)). The agent checks it for every request, whatever the server asks for.
- The agent never changes the content of an existing file and never replaces one. There is no message type for that. Where a file goes is decided by the storage paths in Paperless ([FILE_OPERATIONS.md](FILE_OPERATIONS.md)).

## Transport

| Item           | Value                                                                                                                                                                 |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| URL            | `wss://<paperless-host>/ws/sources/agent/` (same origin as the REST API; `PAPERLESS_URL`)                                                                             |
| TLS            | Required. Unencrypted WebSocket connections are refused unless `PAPERLESS_SOURCES_AGENT_ALLOW_INSECURE=true` (development only). The agent never disables validation. |
| Subprotocol    | `paperless-agent.v1` (`Sec-WebSocket-Protocol`). Unknown subprotocol → handshake rejected.                                                                            |
| Authentication | `Authorization: Bearer <device token>` on the upgrade request. No cookies, no token in the URL. Requests with an `Origin` header (browsers) are rejected.             |
| Text frames    | JSON control messages (UTF-8), max. 1 MiB.                                                                                                                            |
| Binary frames  | Data chunks of a stream, max. 256 KiB payload ([Streams](#streams)).                                                                                                  |
| Keepalive      | WebSocket ping every 20 s from the agent; application `heartbeat` every 30 s ([Heartbeat](#heartbeat-and-presence)).                                                  |

Reverse proxies must pass the WebSocket upgrade for `/ws/` (upstream paperless already needs this for `/ws/status/`) and allow idle times of at least 120 s.

## Message envelope

Every text frame is one JSON object:

```json
{ "v": 1, "type": "download", "id": "5f0c…", "reply_to": null, "body": {} }
```

| Field      | Meaning                                                                    |
| ---------- | -------------------------------------------------------------------------- |
| `v`        | Protocol major version (`1`).                                              |
| `type`     | Message type, see below.                                                   |
| `id`       | UUID chosen by the sender, unique per connection.                          |
| `reply_to` | `id` of the request this message answers, else `null`.                     |
| `body`     | Type specific payload. Unknown fields are ignored (forward compatibility). |

Every request gets exactly one final answer: its result type or `error`. Streams add `stream_*` messages in between.

### Common objects

**Item** (a file in a share):

```json
{
  "file_id": "a3f2…:0000000000012ab4",
  "path": "/Finance/2024/invoice.pdf",
  "size": 183422,
  "modified": "2024-03-01T10:22:31.120Z",
  "created": "2024-03-01T10:22:30.004Z",
  "sha256": "9f86d0…",
  "quick_xor_hash": "AAAAAAAAAAAAAAAAAAAAAAAAAAA=",
  "attributes": ["readonly"]
}
```

- `file_id`: `<volume serial>:<NTFS 128-bit file ID>` in hex. Stable across renames and moves on the same volume → the adapter sets `capabilities.stable_ids=True`. On file systems without stable IDs (FAT, some network shares) the agent sends `null`; the server then uses `"path:" + path` and matches moves by hash.
- `path`: POSIX style relative to the share root with a leading `/`, normalized like `sources.adapters.normalize_path()`, NFC Unicode. Never contains `..`.
- `sha256`, `quick_xor_hash` (Base64, as in OneDrive): may be `null` while hashing is pending. The agent sends a `modified` change with the hashes once they are known.
- Timestamps: RFC 3339, UTC.

**Share**:

```json
{
  "share_id": "s-4b1e…",
  "name": "Documents",
  "native_root": "D:\\Documents",
  "file_system": "NTFS",
  "mode": "upload_only",
  "recycle_bin": true,
  "uploads_allowed": true
}
```

`recycle_bin`: files deleted on this drive go to the Windows Recycle Bin (missing: unknown, an older agent). `share_id` is chosen by the agent and stays stable for the lifetime of the share on that PC. `mode` is selected by the user per shared folder in the tray app. `uploads_allowed` is what servers without modes read; it is `true` for every mode except `read_only`. `native_root` is used only to translate native paths in path rules (`D:\Documents\Scans\**` → `/Scans/**`, see `native_to_source_path`).

### Modes

| `mode`               | Allows                                                                                                      |
| -------------------- | ----------------------------------------------------------------------------------------------------------- |
| `read_only`          | Reading. Default for new folders.                                                                           |
| `upload_only`        | Also `upload` and undoing an upload (`delete` with `undo_upload`).                                          |
| `move_rename`        | Also `move`, and `delete` for a file whose content was moved elsewhere (`moved`).                           |
| `move_rename_delete` | Also `delete` because its document was deleted (`document`), see [Deleting documents](#deleting-documents). |

Each mode includes the ones before. The server only displays the mode and stores it as the mode of the drive; it can't change it.

**Update of an existing installation.** Both sides can be updated in any order:

- **Old agent, new server:** a share without `mode` counts as `upload_only` if `uploads_allowed` is `true`, otherwise as `read_only`. The server never sends `list_folder`, `move` or `delete` to it, and accepts that it numbers taken names itself (`name (1).pdf`).
- **New agent, old server:** the server ignores `mode`, reads `uploads_allowed` and never asks for more than an upload.
- **New agent, new server, first contact:** a folder that was shared before the update has no mode yet. The agent leaves `mode` out and sends its old setting as `uploads_allowed`. It then takes over the lower of the old setting and the `mode` in the server's `welcome` or `shares_state` once, stores it and sends `shares_changed`. So a folder that accepted no uploads because they were switched off on the server stays read only.
- A `mode` the server does not know counts as not reported. Until [#194](https://github.com/lauff/paperless-ngx/issues/194) the server treats `move_rename_delete` like `move_rename`.

## Handshake

1. Agent connects with token and subprotocol.
2. Agent → `hello`:

   ```json
   {"type": "hello", "body": {
     "agent_version": "1.2.0", "protocol": [1], "device_id": "d-…",
     "os": "Windows 11 23H2", "hostname": "MARKUS-PC",
     "shares": [ <Share>, … ],
     "features": ["range", "upload", "hash_quick_xor", "move", "delete"],
     "trash_folder": "E:\\Paperless trash",
     "max_parallel_streams": 4}}
   ```

3. Server → `welcome`:

   ```json
   {
     "type": "welcome",
     "reply_to": "<hello id>",
     "body": {
       "protocol": 1,
       "server_version": "3.6.2-fork.1",
       "heartbeat_interval": 30,
       "shares": [
         {
           "share_id": "s-4b1e…",
           "state": "enabled",
           "drive_id": 12,
           "mode": "upload_only"
         },
         { "share_id": "s-77aa…", "state": "pending" }
       ],
       "hints": { "s-4b1e…": { "exclude": ["**/*.mp4", "/Photos/**"] } }
     }
   }
   ```

   - `state`: `enabled` (indexed), `pending` (new, an admin must enable it in the UI), `disabled`.
   - `mode`: the mode the server has stored for the drive; only for shares that have one. Used once after an update, see [Modes](#modes).
   - `hints` are optional: path rules the agent may use to skip hashing of excluded files. The server still applies its rules; hints are an optimization only.

4. If no common protocol version exists, the server closes with `4426`. The tray app then shows "update required".

The agent sends `shares_changed` with the full share list whenever the user adds, removes or renames a folder or changes its mode; the server answers with `welcome`-style `shares_state`. The server also sends `shares_state` on its own (without `reply_to`) when an admin enables or disables a share, so the agent starts or stops serving it without reconnecting.

## Heartbeat and presence

- Agent → `heartbeat` every `heartbeat_interval` seconds: `{"queued_changes": 0, "hashing_pending": 120, "paused": false}`. Server → `heartbeat_ack`.
- The server marks the device **offline** after 3 missed heartbeats (or on close) and **online** on `welcome`.
- `paused: true` (user paused the agent in the tray): the device counts as online, but the server sends no `list`, `changes`, `move` or `delete` requests, and the agent refuses them with `busy`; downloads are still answered.
- Only one connection per device. A new connection replaces the old one, which is closed with `4409`.

## Requests (server → agent)

### `list`

Full listing of a share, paged. Used for `changes(None)` and invalid cursors.

```json
{
  "type": "list",
  "body": { "share_id": "s-4b1e…", "page_token": null, "page_size": 1000 }
}
```

→ `list_result`: `{"items": [<Item>…], "page_token": "…"|null, "cursor": "…"}`. `cursor` is set on the last page (`page_token: null`) and marks the state at the **start** of the listing, so changes during listing are not lost.

### `changes`

```json
{
  "type": "changes",
  "body": { "share_id": "s-4b1e…", "cursor": "j:48211", "limit": 1000 }
}
```

→ `changes_result`: `{"changes": [<Change>…], "cursor": "j:48390", "has_more": false, "reset": false}`

Change: `{"kind": "created"|"modified"|"moved"|"deleted", "item": <Item>, "old_path": "/old/path.pdf"}` (`old_path` only for `moved`; for `deleted` only `file_id` and `path` are required).

- The cursor is opaque to the server (the agent uses `j:<index epoch>.<journal sequence>`).
- If the agent cannot serve a cursor (journal truncated, index rebuilt, share re-added) it answers `{"reset": true}` with no changes; the adapter then runs a `list`, matching the `changes(cursor)` contract in [ADAPTER.md](ADAPTER.md).
- Folder events are never reported; a renamed folder produces `moved` for every file below it.

### `stat`

`{"share_id", "path", "file_id"}` → `stat_result`: `{"exists": true, "item": <Item>}`. Used for `exists()`, to check before a download and to read the state before a `move`. Without `file_id` it describes whatever file is at `path`.

### `list_folder`

The files directly in one folder, read from disk instead of the index, so the server sees names that were taken a moment ago.

```json
{
  "type": "list_folder",
  "body": {
    "share_id": "s-4b1e…",
    "folder": "/2024",
    "page_token": null,
    "page_size": 1000
  }
}
```

→ `list_folder_result`: `{"items": [<Item>…], "page_token": "…"|null}`. A folder that does not exist is empty. If the root of the share itself is not reachable (e.g. a network drive), the agent answers `busy`; the same applies to `stat`, `download`, `move` and `delete`, so an unplugged drive never looks like deleted files.

### `download`

```json
{
  "type": "download",
  "body": {
    "share_id": "s-4b1e…",
    "path": "/Finance/2024/invoice.pdf",
    "file_id": "a3f2…",
    "range": { "start": 0, "end": null }
  }
}
```

→ `stream_start` `{"size": 183422, "sha256": "…"|null, "modified": "…"}`, binary chunks, `stream_end` `{"bytes": 183422, "sha256": "…"}`.

- The agent checks that `file_id` still matches `path`; otherwise `error not_found`.
- If the file changes while it is read (size/mtime differ at the end), the agent sends `error changed` instead of `stream_end`; the server discards the data.
- `range` is honored if the agent announced the `range` feature; `sha256` in `stream_end` then covers only the range. `range.end` is **inclusive**; `null` means "to the end of the file".
- `stream_start.size` is always the full file size, also for a range.

### `upload`

Creates a new file in a share whose mode is at least `upload_only`.

```json
{
  "type": "upload",
  "body": {
    "share_id": "s-4b1e…",
    "folder": "/2024",
    "name": "Scan 2024-12-20.pdf",
    "size": 52311,
    "sha256": "…",
    "conflict": "fail"
  }
}
```

1. Agent checks: the share is known and enabled (else `share_unknown`), its mode allows uploads (else `upload_not_allowed`), `folder` (relative to the share root) and `name` resolve inside the share (else `outside_share`), free space is sufficient (else `no_space`). Missing subfolders of `folder` are created.
2. Agent → `upload_ready` `{"stream_id": "<upload id>"}`; the server sends binary chunks (credit from the agent, see below) and `stream_end`.
3. Agent writes to a hidden temp file `.paperless-upload-<id>.tmp` (created with `CreateNew`) in the target folder, verifies size and SHA-256, then renames it to the final name **without ever replacing a file**. If the name is taken, `conflict: "fail"` answers with `name_taken` (before any data is sent if possible), and the server picks another name; without it the agent uses `name (PPL-1).pdf`, `name (PPL-2).pdf` …. The temp file, and folders created for this upload, are deleted on any failure. Temp files never appear in `list`/`changes`.
4. Agent → `upload_result` `{"path": "/2024/Scan 2024-12-20.pdf", "item": <Item>}`; `path` is relative to the share root. The file then shows up in the share's journal as `created`, so the next sync links it to the uploaded document.

The server ends the upload data with `stream_end` `{"bytes", "sha256"}`, identified by `reply_to` = the `upload` request id (or by a `stream_id` field in the body). The agent grants credit with `stream_credit` as it writes; data beyond the granted credit, a gap in `seq`, more bytes than `size` or 2 minutes without data abort the upload with `error invalid_request`.

### `move`

Renames a file or moves it to another folder, in one atomic step that keeps its `file_id`. Needs `move_rename`.

```json
{
  "type": "move",
  "body": {
    "share_id": "s-4b1e…",
    "path": "/Inbox/scan.pdf",
    "file_id": "a3f2…",
    "size": 183422,
    "modified": "2024-03-01T10:22:31.120Z",
    "target_share_id": "s-77aa…",
    "folder": "/Contracts/2024",
    "name": "Rental agreement.pdf"
  }
}
```

→ `move_result`: `{"path": "/Contracts/2024/Rental agreement.pdf", "item": <Item>}`.

- `target_share_id` is optional; without it the file stays in its share. Another share has to be enabled and needs at least `upload_only`.
- `size` and `modified` are required and describe the file as the server knows it (`modified` is compared in microseconds). If the file at `path` has another ID or is gone, the answer is `not_found`; if it differs in size or time, `changed`. Nothing happens in either case.
- Missing folders are created, and removed again if the move fails.
- The agent never replaces a file (`name_taken`; changing only the case of a name works) and never copies: if the target is on another volume, it answers `other_volume` and the server uses `download`, `upload`, a check of the content, and `delete`.
- `locked`: the file is open in another program that does not allow it, the server tries again later. `refused`: the name or folder can't be used (e.g. a reserved Windows name), trying again does not help.
- Once started, the operation is finished even if the connection is lost. The server then looks at both places before it tries again.
- The journal reports the change as `moved`; between two shares as `deleted` and `created`.

### `delete`

Removes a file: `{"share_id", "path", "file_id", "size", "modified", "reason"}` → `delete_result`: `{"location": "recycle_bin"|"deleted"}`. The checks and errors are those of `move`.

| `reason`      | Needs                | Meaning                                                                                                                                                                                  |
| ------------- | -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `moved`       | `move_rename`        | The server has verified that the same content exists elsewhere. The file goes to the Windows Recycle Bin; on drives without one it is deleted (`deleted`).                               |
| `undo_upload` | `upload_only`        | Takes back an upload that is not used after all. Only for a file that this agent created and that is unchanged since, otherwise `refused` or `changed`. Deleted without the Recycle Bin. |
| `identical`   | `move_rename`        | A move ended in a folder that already had a file with this content. Like `document`, but if neither Recycle Bin nor trash folder takes the file, it is deleted.                          |
| `document`    | `move_rename_delete` | The document was deleted in Paperless, see below.                                                                                                                                        |

### Deleting documents

An agent that supports this section and the reason `identical` announces the feature `delete`; the server sends nothing of it to other agents.

- A file goes to the Windows Recycle Bin if its drive has one (`"recycle_bin": true`).
- For drives without one (network drives, some removable drives) the user can switch on the **Paperless trash folder**. There is **one per agent**, not one per share: the user selects a folder on the PC, and the agent reports it next to `shares` in `hello` and `shares_changed` as `"trash_folder": "E:\\Paperless trash"` (`null` if switched off).
- Without a trash folder, files on drives without a Recycle Bin are deleted for good (`deleted`). The agent says so when the user selects the mode.
- If the drive has a Recycle Bin but Windows would not keep the file (e.g. too large), the file goes to the trash folder; without one the agent answers `refused` and the file stays.
- A file on the volume of the trash folder is moved there in one step. From another volume it is copied under a temporary name, read back and compared, renamed, and only then deleted at its old place. Taken names get `(PPL-n)`.
- In the trash folder every share has its own folder `.paperless-trash <name> (<id>)`, with the folders of the share below. A folder whose name starts with `.paperless-trash` is never indexed, listed or accepted as a target, wherever it is.
- `delete_result` for a file in the trash folder: `{"location": "trash_folder", "trash_path": "/.paperless-trash Documents (4b1e…)/Inbox/scan.pdf", "file_id", "size", "modified"}`. For the other locations `trash_path` is `null` and the last three are missing. They describe the file in the trash folder; after a copy it has a new `file_id`. The server stores them for `restore` and `purge`. After the user selected another trash folder, files in the former one are still found by the same `trash_path`.

**`find_deleted`** `{"share_id", "path", "file_id", "size", "modified"}`, with the values the file had in the share, → `find_deleted_result`: the body of `delete_result`, with `"location": null` if the file is neither in the Recycle Bin nor in the trash folder. For the time after a lost answer; copying a large file can take longer than the server waits. It is answered after a running operation has finished.

**`restore`** `{"share_id", "trash_path", "file_id", "size", "modified", "folder", "name"}` → `restore_result` `{"path", "item"}`. Puts a file back into the share it came from. Without `trash_path` it is taken from the Recycle Bin, where it is found by its `file_id`; on file systems without stable IDs only the user can restore it there. Needs `move_rename`. Folder, name and errors are those of `move`; `not_found` if the file is not there any more.

**`purge`** `{"share_id", "trash_path", "file_id", "size", "modified"}` → `purge_result` `{}`. Deletes a file of this share from the trash folder for good, when the trash in Paperless is emptied. Needs `move_rename`. `not_found` if it is gone already. The agent never touches anything else in the trash folder and never empties the Windows Recycle Bin.

All three answer `busy` while the agent is paused or a drive is not available.

### `configure`

Server → agent: updated `hints` or `heartbeat_interval`. → `configure_ack`.

### Token rotation and revocation

- Server → `rotate_token` `{"token": "<new>", "old_valid_until": "<now + 10 min>"}`. The agent stores the new token (DPAPI, current user), answers `rotate_ack`, and uses the new token from the next connection on. The server deletes the old token hash after the ack or at `old_valid_until`. The server stores the new token hash before it sends `rotate_token`. If the server rejects the new token while `old_valid_until` has not passed, the agent retries once with the old token.
- Server → `revoked` and close `4401` when an admin removes the device. The agent deletes its token and shows "pairing required".

## Notifications (agent → server)

- `changes_available` `{"share_id": "…"}`: sent at most every 2 s per share (debounced) when the journal grew. The server triggers `sync_drive` for the drive (with the usual lock), so changes show up without polling. Adapter capability `push_notifications=True`.
- `shares_changed`: see [Handshake](#handshake).

## Streams

- A stream is identified by the `id` of the request (`download`) or the `stream_id` (`upload`).
- Binary frame layout: `stream id` (16 bytes, UUID) · `seq` (uint32, big endian, from 0) · payload (≤ 256 KiB).
- **Flow control (credit):** the receiver grants bytes with `stream_credit` `{"stream_id", "bytes"}`; the sender never has more unacknowledged bytes in flight than granted. Initial credit: 1 MiB, granted implicitly with the request (`download`) or `upload_ready` (`upload`). This keeps memory bounded on both sides, also for files > 1 GB.
- `stream_cancel` `{"stream_id"}` from either side aborts a stream; the agent closes the file handle immediately.
- At most `max_parallel_streams` (from `hello`) streams per connection; further requests get `error busy` with `retry_after`.

## Errors

`error` `{"code", "message", "retry_after": null}`, `reply_to` = request id.

| Code                 | Meaning                                                                          | Server mapping                                                              |
| -------------------- | -------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| `not_found`          | Path/ID gone or not matching                                                     | `ItemNotFound` → 404 in the download proxy (#44)                            |
| `changed`            | File changed while reading, or differs from the one described in `move`/`delete` | retry once, then 503; `FileChanged`                                         |
| `access_denied`      | Windows denied access                                                            | `SourceUnavailable`, shown per file; `OperationRefused` for `move`/`delete` |
| `outside_share`      | Path resolves outside the share or target                                        | protocol violation, logged                                                  |
| `share_unknown`      | Share removed or disabled on the agent                                           | drive status "share missing"                                                |
| `busy`               | Too many streams, agent paused, folder not reachable                             | `Throttled(retry_after)`                                                    |
| `name_taken`         | Another file has the name                                                        | `NameTaken`, the server picks another name                                  |
| `locked`             | Open in another program                                                          | `FileLocked`, tried again later                                             |
| `mode_not_allowed`   | The mode does not allow the change                                               | `OperationRefused`                                                          |
| `other_volume`       | Not possible in one step                                                         | `NotAtomic`, the server copies the file                                     |
| `refused`            | Name or folder can't be used, or the file must stay                              | `OperationRefused`                                                          |
| `no_space`           | Upload target full                                                               | upload retried later                                                        |
| `upload_not_allowed` | Uploads not allowed for this share                                               | upload waits in the queue                                                   |
| `hash_mismatch`      | Upload data did not match `sha256`                                               | retry upload                                                                |
| `invalid_request`    | Malformed or unknown message                                                     | bug, logged                                                                 |

Close codes: `4400` protocol error, `4401` unauthorized or revoked, `4409` replaced by a newer connection, `4426` unsupported protocol version, `4429` too many connection attempts, `1001` server shutdown.

The agent reconnects with exponential backoff (1 s … 5 min, with jitter); after `4401` it does not reconnect until it is paired again.

## Pairing (HTTPS, not WebSocket)

1. An admin creates a pairing code in the sources page of the paperless UI: 8 characters (Crockford Base32, shown as `ABCD-EFGH`), valid 10 minutes, single use. The UI also shows the combined form `https://paperless.example.com/#pair=ABCD-EFGH` for copy and paste.
2. The agent sends `POST /api/sources/agent/pair/` (no session, rate limited):

   ```json
   {
     "code": "ABCDEFGH",
     "device_id": "d-…",
     "device_name": "MARKUS-PC",
     "agent_version": "1.2.0"
   }
   ```

3. Response `201`: `{"device_token": "<256 bit, base64url>", "device": 7, "ws_url": "wss://…/ws/sources/agent/"}`. The server stores only a SHA-256 hash of the token and creates the `SourceAccount` (type `windows_agent`) owned by the admin who created the code.
4. The agent stores the token with DPAPI (current user scope) and connects. New shares appear as `pending` until the admin enables them.

Wrong codes count towards a rate limit (5 per minute per IP, 20 per code-hour); after that the endpoint answers `429`.

## Server-side design notes

- **Consumer:** `AgentConsumer` (Channels, async) in the web process, routed in `websocket_urlpatterns` (one marked line in `src/paperless/urls.py`). It authenticates the token, keeps the connection and forwards messages.
- **Registry:** device → channel name, online state and last heartbeat in Redis (key prefix of the channel layer, TTL refreshed by heartbeats), mirrored to the database for the UI.
- **RPC across processes:** the adapter runs in Celery workers (sync, OCR) and in the web process (download proxy). It sends requests to the consumer's channel via the channel layer and receives answers and stream chunks on its own reply channel (`channel_layer.new_channel()`). Credit-based flow control keeps the channel layer's capacity (2000 messages, 15 s expiry) safe. Timeouts: 30 s for plain requests, 60 s idle for streams.
- **Offline:** if the device is offline, `changes()` raises `SourceUnavailable` (the sync run is skipped, not marked as failed, and no deletions are inferred), `open_stream()`/`fetch()` raise `SourceUnavailable` → 503 with `Retry-After` in the download proxy. Index, OCR text, thumbnails and archive versions stay available. After reconnect the next sync continues from the stored cursor.

### Server implementation (`src/sources_windows_agent/`)

- Handshake refusals: a request with an `Origin` header or without the subprotocol is refused during the upgrade (HTTP 403). Everything else is answered after the upgrade with a close code, so the agent can tell the reasons apart: invalid, revoked or missing token → `4401`; more than `PAPERLESS_SOURCES_AGENT_MAX_CONNECTS_PER_MINUTE` attempts from one IP → `4429`; unencrypted connection → `4400` (reason `TLS required`).
- TLS behind a reverse proxy: the connection counts as encrypted if the proxy sends `X-Forwarded-Proto: https` **and** its address is listed in `PAPERLESS_TRUSTED_PROXIES` (IPs or networks). `PAPERLESS_SOURCES_AGENT_ALLOW_INSECURE=true` disables the check for development.
- Presence: Django cache (Redis), entry per device with the consumer's channel name and a TTL of three heartbeat intervals. `AgentDevice.online`/`last_seen` mirror it for the UI.
- Bridge (`bridge.py`): one background event loop per process; every request gets its own reply channel. Requests for shares that are not enabled (or whose mode does not allow the request) are refused by the consumer with `share_unknown`, `upload_not_allowed` or `mode_not_allowed` before they reach the agent. While the agent is paused, `list`, `changes`, `move` and `delete` get `busy` (60 s).
- Token rotation: when the token is older than `PAPERLESS_SOURCES_AGENT_TOKEN_ROTATION_DAYS`, the server sends `rotate_token` right after `welcome`. If the agent reconnects with its old token before acknowledging, it gets another new token and the old one stays valid for another 10 minutes.
- Simulated agent: `sources_windows_agent/testing/sim_agent.py` implements the agent side in Python (also usable from the command line) and is the reference for conformance tests.

## Security summary

- Outbound only, TLS required, token in a header, no browser access to the endpoint.
- Device tokens: 256 bit random, stored hashed, rotated (default every 30 days), revocable per device in the UI.
- The agent only serves files inside enabled shares: it resolves every path against the share root, refuses `..`, does not follow reparse points (symlinks, junctions) out of the share and opens files read-only (`FileAccess.Read`, sharing `ReadWrite | Delete`, so it never blocks the user's programs).
- Cloud placeholders (e.g. OneDrive "files on demand") are skipped by default so the agent never triggers downloads; OneDrive is indexed via the Graph adapter anyway.
- Files are created, moved or removed only as far as the mode allows that the user selected on the PC. Existing files are never opened for writing and never replaced, and only a file that is still the one the server knows is moved or removed.
- Limits: JSON 1 MiB, chunk 256 KiB, parallel streams per agent, pairing rate limit, connection attempt rate limit (`4429`).
- Logs on both sides contain paths but never tokens or file contents.

## Issues

- Server side: epic [#95](https://github.com/lauff/paperless-ngx/issues/95) (milestone **M5 Windows agent**, issues #81–#94).
- Agent side: epic [lauff/paperless-windows-agent#18](https://github.com/lauff/paperless-windows-agent/issues/18) (milestones v0.1 Preview and v1.0).
