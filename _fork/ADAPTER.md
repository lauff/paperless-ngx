# Writing a new source adapter

A source adapter connects one kind of storage (OneDrive/SharePoint, a local folder, Google Drive, WebDAV …) to the index-only core. The core never talks to a storage directly, only through the `SourceAdapter` interface in [`src/sources/adapters.py`](../src/sources/adapters.py). Design background: [ARCHITECTURE.md](ARCHITECTURE.md#sources-as-plugins).

## Ground rules

- **Never overwrite a file and never change its content.** Files are only created, moved and removed by the [writing operations](#writing-operations), and only if the mode of the source allows it. Reading must not leave a trace; the contract suite checks this.
- **Report files only**, never folders.
- **Source paths** are POSIX style, relative to the source root, with a leading `/` (`/Finance/2024/invoice.pdf`). Use `sources.adapters.normalize_path()`.
- Raise the shared errors from `sources.exceptions`: `SourceUnavailable`, `ItemNotFound`, `AuthExpired`, `Throttled(retry_after)`.

## Steps

1. Create a Django app `src/sources_<name>/` and add it to `INSTALLED_APPS` (marked `# FORK(sources)`).
2. Subclass `SourceAdapter`:

   ```python
   from sources.adapters import Capabilities, ChangeBatch, SourceAdapter, SourceItem


   class MyAdapter(SourceAdapter):
       type_key = "my"  # unique, stored on SourceAccount
       display_name = "My storage"
       capabilities = Capabilities(stable_ids=True, upload=False)

       def changes(self, cursor: str | None) -> ChangeBatch: ...
       def open_stream(self, item: SourceItem): ...
       def exists(self, item: SourceItem) -> bool: ...
   ```

3. Register it in the app's `AppConfig.ready()`:

   ```python
   from sources.registry import registry

   registry.register(MyAdapter)
   ```

## The methods

| Method                          | Contract                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `changes(cursor)`               | `None` → every file as `CREATED`, `reset=True`. Later → only changes since `cursor`. An invalid/expired cursor → full listing with `reset=True`, not an error. Set `has_more=True` to page; the core calls again with the new cursor and stores the cursor after every page, also inside a full listing. A page that continues a full listing started by an earlier run (from such a stored cursor) must set `resumed=True`; a page that starts a new listing leaves it `False`, otherwise the core would remove files of the earlier pages. `MOVED` events carry `old_path`. |
| `open_stream(item)`             | Binary stream of the content; caller closes it. `ItemNotFound` if gone.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `exists(item)`                  | Whether the file still exists.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `fetch(item)`                   | Context manager yielding a local path. The default copies `open_stream()` into `PAPERLESS_SOURCES_TMP_DIR` and deletes it on exit (also on errors). Adapters with local files may yield the real path; callers treat it as read-only.                                                                                                                                                                                                                                                                                                                                         |
| `native_to_source_path(native)` | Optional. Translate a native absolute path (file system path, web URL) into a source path for path rules; `None` if not a native form of this adapter, `ValueError` if outside the source.                                                                                                                                                                                                                                                                                                                                                                                    |

| `list_paths(limit)` | Optional (`capabilities.preview`). Source paths of all files for the path rule preview, before a drive is saved. Must be cheap and side-effect free: no hashing, no stored state, no cursor. Rules are applied by the caller. Default raises `PreviewNotSupported`. The preview sets `adapter.interactive = True`: raise `Throttled` instead of waiting long. Only one listing per drive runs at a time; a slow one (≥ 5 s) is reused for 10 minutes. |
| `known_paths(limit)` | Optional. `KnownPaths(paths, complete)` from state the adapter already keeps (no call to the source), or `None` (default). Used for the preview of saved drives instead of `list_paths`; `complete=False` while the first listing is still running (the preview says so). |
| `web_url(item)` | Optional. Link that opens the file in the source's web UI ("Open in OneDrive"), or `None` (default). Must be cheap. |

### Writing operations

Optional; declared with `Capabilities(upload=True, move=True, delete=True)`, from which the available modes (`Capabilities.modes`) follow. `external_mode` means that the mode is set outside Paperless. `recycle_bin` means that removed files go to a recycle bin of the source; without it a trash folder can be set (`drive.trash_folder`), which the adapter fills itself. They are called by the queue of file operations ([FILE_OPERATIONS.md](FILE_OPERATIONS.md)), one at a time per source, and only if the mode allows it.

| Method                                      | Contract                                                                                                                                                                                                                                                                                                                                                              |
| ------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `can_upload()`                              | Whether this drive accepts uploads: capability and mode (configuration only, no network call).                                                                                                                                                                                                                                                                        |
| `needs_sign_in()`                           | The mode needs permissions that the account does not have yet.                                                                                                                                                                                                                                                                                                        |
| `upload(folder, name, file)`                | Create a **new** file, including missing folders. `NameTaken` if the name exists in any spelling the storage considers equal. No partial file may stay behind. (Adapters with `renames_uploads` pick a free name themselves.)                                                                                                                                         |
| `move(item, folder, name)`                  | Rename and/or move within the source in one step, including missing folders; returns the item at its new place, with the same `external_id` if the source has stable IDs.                                                                                                                                                                                             |
| `move_directly(item, target, folder, name)` | Optional shortcut: like `move`, but into another source `target` in one step. `None` if that is not possible; the core copies then.                                                                                                                                                                                                                                   |
| `discard_upload(item)`                      | Remove a file that `upload` has just created, because a move was undone. Allowed in every mode that accepts files, only while the file is unchanged.                                                                                                                                                                                                                  |
| `delete(item, reason=…)`                    | Remove the file, into the recycle bin of the source if it has one, otherwise into the trash folder of the source if one is set. Returns a `RemovedFile` that says where it is. `reason` is `moved` (completes a move, no trash folder), `identical` (both need Move-Rename) or `document` (needs Move-Rename-Delete). Refuses rather than deleting for good silently. |
| `find_removed(item)`                        | Where a file is after a `delete` whose answer was lost.                                                                                                                                                                                                                                                                                                               |
| `restore(removed, folder, name)`            | Bring a removed file back; never replaces a file (`NameTaken`). `RestoreByHand` if only the user can do it, `ItemNotFound` if it is gone.                                                                                                                                                                                                                             |
| `purge(removed)`                            | Delete a file in the trash folder for good; never touches a recycle bin.                                                                                                                                                                                                                                                                                              |
| `stat(item)`                                | The current state of a file by its ID, wherever it is; `ItemNotFound` if gone.                                                                                                                                                                                                                                                                                        |
| `stat_path(path)`                           | The file at this path or `None`.                                                                                                                                                                                                                                                                                                                                      |
| `list_folder(folder)`                       | The files directly in this folder; empty if it does not exist.                                                                                                                                                                                                                                                                                                        |

`move` and `delete` compare the file with `item` (`etag`, or size and time) and raise `FileChanged` if it is not the same any more, `FileLocked` if it is open elsewhere, `NameTaken` if the target exists, `NotAtomic` if `move` would have to copy (the core does that, see [between sources](FILE_OPERATIONS.md#between-sources-and-into-paperless)), `OperationRefused` if trying again is pointless. **Refusing an existing target must be part of the operation itself** (e.g. `RENAME_NOREPLACE`, conflict behavior `fail`): a file that appears between a check and the operation must not be lost. Temporary problems are `SourceUnavailable`, `Throttled` and `AuthExpired` as everywhere.

Adapters whose accounts are connected through a browser sign-in (OAuth) set `capabilities.interactive_auth=True` and implement these **class methods** (they run before a drive exists; the data classes are in [`src/sources/connect.py`](../src/sources/connect.py)). The views own state, session and redirects; adapters stay stateless. Defaults raise `ConnectNotSupported`.

| Class method                                         | Contract                                                                                                                                                                  |
| ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `start_auth(*, redirect_uri, state, kind)`           | Returns `AuthStart(authorize_url, session_data)`. `session_data` (e.g. a PKCE verifier) is kept in the user's session until the callback.                                 |
| `finish_auth(*, redirect_uri, params, session_data)` | `params` is the callback's full query. Returns `AccountInfo(name, kind, tenant_id, username, credentials)`. Raises `AuthExpired` or `ValueError` with a readable message. |
| `admin_consent_url(*, redirect_uri, state, tenant)`  | Optional. URL where a tenant admin grants consent.                                                                                                                        |
| `list_available_drives(account, *, search=None)`     | `AvailableDrive(external_id, name, kind, web_url, site_name)` entries that can be added as sources.                                                                       |
| `list_folders(account, drive_external_id, path="/")` | `FolderEntry(name, path)` sub folders, for choosing the root folder.                                                                                                      |

`SourceItem.external_id` identifies a file within its drive. If the storage has stable IDs that survive moves (OneDrive item IDs), set `capabilities.stable_ids=True` and report moves as `MOVED` with the same ID. Without stable IDs, report a move either as `MOVED` or as `DELETED` + `CREATED`; the core matches by content hash.

Fill in `sha256` and `source_hash` (e.g. `quickXorHash`) when they are cheap to get: they are used to recognize files that were moved from another source without downloading them. `exists(item)` must tell a deleted file (`False`) from a source that can't be reached (raise `SourceUnavailable`): it decides whether a new file was moved or copied.

## Testing: the contract suite

Every adapter must pass [`src/sources/testing/contract.py`](../src/sources/testing/contract.py). Implement an `AdapterHarness` that changes the storage the way a user would and subclass `AdapterContract`:

```python
import pytest
from sources.testing.contract import AdapterContract, AdapterHarness


class MyHarness(AdapterHarness):
    def __init__(self, root):
        self.adapter = MyAdapter(...)

    def create(self, path, content): ...
    def modify(self, path, content): ...
    def move(self, old, new): ...
    def delete(self, path): ...
    def snapshot(self): ...  # comparable picture of the storage
    def settle(self): ...  # optional, e.g. wait for mtime granularity


class TestMyAdapterContract(AdapterContract):
    @pytest.fixture
    def harness(self, tmp_path):
        return MyHarness(tmp_path)
```

The suite covers: full first listing, incremental changes (create, modify, move, rename, delete), invalid cursors, paging, normalized paths, unicode names, identical bytes from `open_stream`/`fetch`, temp file cleanup (also on exceptions), `exists`, `ItemNotFound`, no changes to the storage by any read operation, and for adapters that can write: `upload` and `move` never overwriting, missing folders, unchanged content and ID after a move, changed, missing and locked files, and nothing written without the mode.

The in-memory reference implementation is `sources.testing.dummy.DummyAdapter`; its harness is in `src/sources/tests/test_dummy_contract.py`.

## Available adapters

### Local folder (`local`, `src/sources_local/`)

Indexes a local folder or mount. `SourceDrive.external_id` is the absolute mount path, `root_path` an optional subfolder.

- Lists the folder with `os.scandir`, never follows symbolic links (the scan cannot leave the folder), and yields the **real path** from `fetch()` (no copy).
- Keeps a snapshot of all files (ID, inode, size, mtime, SHA-256, QuickXorHash) below `<DATA_DIR>/sources/local/`, outside the folder; the cursor is the snapshot token. Unchanged files are not re-hashed.
- Stable IDs survive renames and moves (same inode), editor "safe saves" (same path, new inode) and copy-and-delete moves (same content). See the module docstring of `src/sources_local/adapter.py` for the matching order.
- Computes QuickXorHash (`src/sources/hashing.py`) so a file moved between a local folder and OneDrive is recognized.
- Native absolute paths in path rules (`/mnt/docs/Scans/**`) are translated to source paths.
- **Writing** (`writing.py`): uploads are written to `.paperless-<random>.tmp` in the target folder, flushed to disk and then renamed. Renaming and moving use `renameat2(RENAME_NOREPLACE)`; where the file system does not support it, a hard link plus removal of the old name, and as the last resort a placeholder that is created exclusively. The folder is checked against leaving the source through symbolic links. Leftover temporary files are removed after a day. Deleted files are renamed into the trash folder of the source (`drive.trash_folder`), or copied, checked and removed if it is on another file system.
- Reports a warning if the folder is writable although the mode is Read Only, or not writable although the mode needs it. For Read Only, mount it read-only, e.g. in `docker-compose.yml`:

  ```yaml
  volumes:
    - /srv/documents:/mnt/documents:ro
  ```

- Reacts to changes within seconds through a watcher, see below.

#### Immediate changes (watcher)

The periodic sync (`PAPERLESS_SOURCES_SYNC_CRON`, every 5 minutes by default) finds every change, but late. The watcher process `manage.py sources_local_watch` (Docker: s6 service `svc-sources-watcher`, started next to the consumer) watches all active local drives and queues a normal sync of a drive as soon as its changes have settled. It only watches; it never reads file contents and never writes to the folder. Indexing still happens in the sync task, so moves, renames and deletions are handled exactly as in the periodic sync. The periodic sync stays active as a fallback for anything the watcher misses (e.g. while it was not running).

- **Debounce:** a sync is queued after `PAPERLESS_SOURCES_LOCAL_DEBOUNCE` seconds (default 3) without new events and with unchanged size and modification time of the changed files, so a file that is still being copied or scanned is not indexed half-done. A drive that never settles (a file written continuously) is synced after 5 minutes anyway; a file that changes afterwards becomes a new version.
- **Running syncs:** while a sync of the drive is running, the drive stays pending and is queued right after the run, so changes made during a run are not lost.
- **Noise:** events for paths that an exclude rule of the drive matches (hidden files, Office lock files, photo folders …) and for existing files that no include rule matches (e.g. `*.tmp`) do not trigger a sync.
- **Events or polling:** local file systems use file system events (inotify). They do not work on network file systems, so folders on SMB/CIFS, NFS, sshfs, rclone, WebDAV and similar mounts (detected from `/proc/mounts`) are **polled** every `PAPERLESS_SOURCES_LOCAL_POLLING_INTERVAL` seconds (default 30) instead. If the event watch of a folder fails, e.g. because the inotify watch limit is reached, that folder is polled from then on (logged as a warning). Polling lists the whole folder tree on each poll; raise the interval for very large shares.
- **Docker Desktop** (macOS, Windows) and some other bind mounts do not pass host file events into the container. Set `PAPERLESS_SOURCES_LOCAL_POLLING=true` there to poll all local folders.
- **inotify limit:** each watched folder uses one inotify watch. For very large trees raise `fs.inotify.max_user_watches` on the host (`sysctl fs.inotify.max_user_watches=524288`), otherwise the folder falls back to polling.
- New, removed or deactivated drives are picked up within a minute.

| Variable                                   | Default | Meaning                                                         |
| ------------------------------------------ | ------- | --------------------------------------------------------------- |
| `PAPERLESS_SOURCES_LOCAL_WATCH`            | `true`  | Run the watcher. `false`: only the periodic sync finds changes. |
| `PAPERLESS_SOURCES_LOCAL_POLLING`          | `false` | Poll every local folder instead of using file system events.    |
| `PAPERLESS_SOURCES_LOCAL_POLLING_INTERVAL` | `30`    | Seconds between two polls of a polled folder (minimum 1).       |
| `PAPERLESS_SOURCES_LOCAL_DEBOUNCE`         | `3`     | Quiet seconds before a sync is queued.                          |

The watcher only runs when `PAPERLESS_SOURCES_ENABLED=true`; otherwise the service exits and stays down. Outside Docker, run `python3 manage.py sources_local_watch` as an additional long-running process next to `document_consumer`.

### OneDrive and SharePoint (`onedrive`, `src/sources_onedrive/`)

Personal OneDrive, OneDrive for Business and SharePoint document libraries through Microsoft Graph. Setup of the Entra app and all settings: [GRAPH.md](GRAPH.md). `SourceDrive.external_id` is the Graph drive ID, `root_path` an optional folder inside the drive, `web_url` the drive's web URL.

- **Accounts** are connected through the browser (`capabilities.interactive_auth`): authorization code flow with PKCE (`oauth.py`), refresh token encrypted in `SourceAccount.credentials`, rotated tokens stored immediately, `AuthExpired` when a grant is revoked. `list_available_drives` lists the own OneDrive, other drives and the libraries of followed SharePoint sites; with `search` it searches sites or resolves a pasted SharePoint URL (`discovery.py`).
- **Changes** come from the delta query (`/drives/{id}/root/delta`). Delta responses have no paths and report a moved folder without its children, so the adapter mirrors the folder tree (IDs, names, parents, hashes) in `<DATA_DIR>/sources/onedrive/<key>.sqlite3` (`store.py`). Moving or renaming a folder yields one `MOVED` event per contained file, with no download. A root folder is applied as a filter on the whole drive (folder-scoped delta only exists for personal drives); moves across its boundary become `CREATED`/`DELETED`.
- **Cursor** = JSON with the delta/next link, the drive ID and the tree's epoch and generation. HTTP 410, an unknown cursor, a lost state file, or a cursor the core did not persist after a crash (generation mismatch) all lead to a full listing with `reset=True`; the core matches the stable item IDs, so no duplicates are created.
- **Content** is streamed from the pre-authenticated download URL (`streams.py`) without the access token, in the chunks the server sends. Network drops are resumed with `Range` (up to 3 times), an expired download URL is renewed once, and a full download is checked against size and `quickXorHash` (`SourceUnavailable` on mismatch). `open_range(item, start, end)` serves HTTP range requests.
- **Hashes**: `source_hash` = `quickXorHash` (same algorithm as the local adapter, so files moved between sources are recognized), `sha256` on business drives, `sha1` of personal drives in `extra`.
- **Throttling**: the Graph client (`client.py`) retries 429/5xx with `Retry-After`/backoff and raises `Throttled` when the budget is used up. A 429 (or any `Retry-After`) pauses **every** caller of the account, across the web server and all workers (Django cache, i.e. Redis): until it has passed, no request is sent for that account; syncs wait (up to `MAX_RETRY_WAIT`), the rule preview fails at once with `throttled`. A full listing that is interrupted continues at the last stored page (`ChangeBatch.resumed`) instead of starting over.
- **Upload** (`uploads.py`, only if the mode of the source allows it and the granted scopes include write permissions): always conflict behavior `fail`, never `replace`; small files with one `PUT`, larger ones through an upload session in 320 KiB multiples. A failed chunk continues at the session's `nextExpectedRanges`; a session that cannot be completed is cancelled, so no partial file stays behind. Missing folders are created by Graph; nothing existing is touched.
- **Rename and move** (`moving.py`): one `PATCH` with the new name and parent, conflict behavior `fail` and `If-Match`, so neither a file with this name nor a change made meanwhile gets lost. Missing folders are created first. `DELETE` moves a file to the recycle bin; `POST /me/drive/items/{id}/restore` brings it back, which Graph offers only for personal accounts. Works within one drive only, also between two sources that are folders of the same drive.
- **Webhooks** (`webhooks.py`, optional with `PAPERLESS_SOURCES_ONEDRIVE_WEBHOOK_URL`): one Graph subscription per drive, created/renewed/recreated by the hourly task `sources_onedrive.tasks.renew_subscriptions`; the public endpoint `/api/sources/onedrive/webhook/` answers the validation handshake, checks the per-drive `clientState` (HMAC of the drive ID) and only queues a debounced `sync_drive`. Subscription ID and expiry are stored with the tree mirror.
- **Path rules** accept pasted web URLs of the library (file/folder URLs and `AllItems.aspx?id=` views); personal OneDrive URLs are not path based and are ignored.
- Rule preview: `known_paths` reads the stored tree of a saved drive (no Graph call; partial while the first listing runs). `list_paths` (unsaved drives) walks a fresh delta listing in memory without touching the stored tree. `web_url(item)` returns the item's `webUrl` (from the item, the tree, or built from the library URL).

### Windows agent (`windows_agent`, `src/sources_windows_agent/`)

Folders on Windows PCs, served by the [Windows agent](https://github.com/lauff/paperless-windows-agent) over an outbound WebSocket. Setup: [WINDOWS_AGENT.md](WINDOWS_AGENT.md); protocol and server internals: [WINDOWS_AGENT_PROTOCOL.md](WINDOWS_AGENT_PROTOCOL.md). One `SourceAccount` per paired PC (`AgentDevice`), one `SourceDrive` per enabled folder (`AgentShare`); `external_id` is the share ID chosen by the agent.

- **Accounts** are created by pairing (code → device token, `services.pair`), not by `capabilities.interactive_auth`. Folders reported by the agent are `pending` until an admin enables them (`services.enable_share`), which creates the drive with the default rules.
- **Requests** go through `bridge.py` (channel layer, one reply channel per request) to the `AgentConsumer` that holds the PC's connection. The consumer refuses requests for folders that are not enabled before they reach the agent.
- **Changes**: the agent keeps its own journal (NTFS file IDs, so renames and moves keep their ID); `changes()` pages through it, and through `list` for the first sync or after a journal reset (`reset=True`); a continued listing is marked `resumed`. `changes_available` from the agent queues a debounced `sync_drive`.
- **Content** is streamed with credit-based flow control (`AgentDownload`, chunks ≤ 256 KiB) and checked against size and SHA-256; a file that changes during the download is retried once. `source_hash` = `quickXorHash`, so files moved from or to other sources are recognized.
- **Offline**: `AgentOffline` (a `SourceOffline`, i.e. `SourceUnavailable`); the sync is skipped with status `offline`, no deletions are inferred, downloads answer `503`.
- **Upload**: `can_upload()` is true for enabled folders whose mode allows uploads, independent of the online state, so the queue retries while the PC is off. The mode follows the folder's setting on the PC (`uploads_allowed`, `capabilities.external_mode`). The agent creates the file once and never replaces anything.
- **Deleting**: `delete`, `find_removed`, `restore` and `purge` are requests to agents with the feature `delete` (`AgentDevice.features`). `AgentShare.recycle_bin` and `AgentDevice.trash_folder`, both reported by the agent, decide `removes_to`. Older agents only delete a file to complete a move.
- **Path rules** accept native Windows paths (`D:\Scans\**`, UNC paths), case-insensitive.
- Tests: `testing/sim_agent.py` (Python implementation of the agent side, fault injection) and `testing/harness.py` run the `AdapterContract` suite and the end-to-end test without a PC.
