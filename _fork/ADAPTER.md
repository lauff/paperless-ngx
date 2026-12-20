# Writing a new source adapter

A source adapter connects one kind of storage (OneDrive/SharePoint, a local folder, Google Drive, WebDAV …) to the index-only core. The core never talks to a storage directly, only through the `SourceAdapter` interface in [`src/sources/adapters.py`](../src/sources/adapters.py). Design background: [ARCHITECTURE.md](ARCHITECTURE.md#sources-as-plugins).

## Ground rules

- **Never change existing files.** The only write method is `upload()`, which creates a _new_ file and never overwrites one (conflict behavior "rename"). An adapter must not have methods such as `delete`, `move`, `rename` or `write`; the contract suite checks this.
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

| Method                          | Contract                                                                                                                                                                                                                                                               |
| ------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `changes(cursor)`               | `None` → every file as `CREATED`, `reset=True`. Later → only changes since `cursor`. An invalid/expired cursor → full listing with `reset=True`, not an error. Set `has_more=True` to page; the core calls again with the new cursor. `MOVED` events carry `old_path`. |
| `open_stream(item)`             | Binary stream of the content; caller closes it. `ItemNotFound` if gone.                                                                                                                                                                                                |
| `exists(item)`                  | Whether the file still exists.                                                                                                                                                                                                                                         |
| `fetch(item)`                   | Context manager yielding a local path. The default copies `open_stream()` into `PAPERLESS_SOURCES_TMP_DIR` and deletes it on exit (also on errors). Adapters with local files may yield the real path; callers treat it as read-only.                                  |
| `upload(folder, name, file)`    | Optional (`capabilities.upload`). Create a **new** file; on name conflicts pick another name.                                                                                                                                                                          |
| `can_upload()`                  | Optional. Whether this drive accepts uploads right now (configuration only, no network call); default `capabilities.upload`. Used by the outbox, see [UPLOADS.md](UPLOADS.md).                                                                                         |
| `native_to_source_path(native)` | Optional. Translate a native absolute path (file system path, web URL) into a source path for path rules; `None` if not a native form of this adapter, `ValueError` if outside the source.                                                                             |

| `list_paths(limit)` | Optional (`capabilities.preview`). Source paths of all files for the path rule preview, before a drive is saved. Must be cheap and side-effect free: no hashing, no stored state, no cursor. Rules are applied by the caller. Default raises `PreviewNotSupported`. |
| `web_url(item)` | Optional. Link that opens the file in the source's web UI ("Open in OneDrive"), or `None` (default). Must be cheap. |

Adapters whose accounts are connected through a browser sign-in (OAuth) set `capabilities.interactive_auth=True` and implement these **class methods** (they run before a drive exists; the data classes are in [`src/sources/connect.py`](../src/sources/connect.py)). The views own state, session and redirects; adapters stay stateless. Defaults raise `ConnectNotSupported`.

| Class method                                         | Contract                                                                                                                                                                  |
| ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `start_auth(*, redirect_uri, state, kind)`           | Returns `AuthStart(authorize_url, session_data)`. `session_data` (e.g. a PKCE verifier) is kept in the user's session until the callback.                                 |
| `finish_auth(*, redirect_uri, params, session_data)` | `params` is the callback's full query. Returns `AccountInfo(name, kind, tenant_id, username, credentials)`. Raises `AuthExpired` or `ValueError` with a readable message. |
| `admin_consent_url(*, redirect_uri, state, tenant)`  | Optional. URL where a tenant admin grants consent.                                                                                                                        |
| `list_available_drives(account, *, search=None)`     | `AvailableDrive(external_id, name, kind, web_url, site_name)` entries that can be added as sources.                                                                       |
| `list_folders(account, drive_external_id, path="/")` | `FolderEntry(name, path)` sub folders, for choosing the root folder.                                                                                                      |

`SourceItem.external_id` identifies a file within its drive. If the storage has stable IDs that survive moves (OneDrive item IDs), set `capabilities.stable_ids=True` and report moves as `MOVED` with the same ID. Without stable IDs, report a move either as `MOVED` or as `DELETED` + `CREATED`; the core matches by content hash.

Fill in `sha256` and `source_hash` (e.g. `quickXorHash`) when they are cheap to get: they are used to group duplicates without downloading.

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

The suite covers: full first listing, incremental changes (create, modify, move, rename, delete), invalid cursors, paging, normalized paths, unicode names, identical bytes from `open_stream`/`fetch`, temp file cleanup (also on exceptions), `exists`, `ItemNotFound`, no changes to the storage by any read operation, no destructive methods, and `upload` never overwriting.

The in-memory reference implementation is `sources.testing.dummy.DummyAdapter`; its harness is in `src/sources/tests/test_dummy_contract.py`.

## Available adapters

### Local folder (`local`, `src/sources_local/`)

Indexes a local folder or mount, read-only. `SourceDrive.external_id` is the absolute mount path, `root_path` an optional subfolder.

- Lists the folder with `os.scandir`, never follows symbolic links (the scan cannot leave the folder), and yields the **real path** from `fetch()` (no copy).
- Keeps a snapshot of all files (ID, inode, size, mtime, SHA-256, QuickXorHash) below `<DATA_DIR>/sources/local/`, outside the folder; the cursor is the snapshot token. Unchanged files are not re-hashed.
- Stable IDs survive renames and moves (same inode), editor "safe saves" (same path, new inode) and copy-and-delete moves (same content). See the module docstring of `src/sources_local/adapter.py` for the matching order.
- Computes QuickXorHash (`src/sources/hashing.py`) so local copies group with OneDrive copies of the same content.
- Native absolute paths in path rules (`/mnt/docs/Scans/**`) are translated to source paths.
- Reports a warning if the folder is writable. Mount it read-only, e.g. in `docker-compose.yml`:

  ```yaml
  volumes:
    - /srv/documents:/mnt/documents:ro
  ```

### OneDrive and SharePoint (`onedrive`, `src/sources_onedrive/`)

Personal OneDrive, OneDrive for Business and SharePoint document libraries through Microsoft Graph. Setup of the Entra app and all settings: [GRAPH.md](GRAPH.md). `SourceDrive.external_id` is the Graph drive ID, `root_path` an optional folder inside the drive, `web_url` the drive's web URL.

- **Accounts** are connected through the browser (`capabilities.interactive_auth`): authorization code flow with PKCE (`oauth.py`), refresh token encrypted in `SourceAccount.credentials`, rotated tokens stored immediately, `AuthExpired` when a grant is revoked. `list_available_drives` lists the own OneDrive, other drives and the libraries of followed SharePoint sites; with `search` it searches sites or resolves a pasted SharePoint URL (`discovery.py`).
- **Changes** come from the delta query (`/drives/{id}/root/delta`). Delta responses have no paths and report a moved folder without its children, so the adapter mirrors the folder tree (IDs, names, parents, hashes) in `<DATA_DIR>/sources/onedrive/<key>.sqlite3` (`store.py`). Moving or renaming a folder yields one `MOVED` event per contained file, with no download. A root folder is applied as a filter on the whole drive (folder-scoped delta only exists for personal drives); moves across its boundary become `CREATED`/`DELETED`.
- **Cursor** = JSON with the delta/next link, the drive ID and the tree's epoch and generation. HTTP 410, an unknown cursor, a lost state file, or a cursor the core did not persist after a crash (generation mismatch) all lead to a full listing with `reset=True`; the core matches the stable item IDs, so no duplicates are created.
- **Content** is streamed from the pre-authenticated download URL (`streams.py`) without the access token, in the chunks the server sends. Network drops are resumed with `Range` (up to 3 times), an expired download URL is renewed once, and a full download is checked against size and `quickXorHash` (`SourceUnavailable` on mismatch). `open_range(item, start, end)` serves HTTP range requests.
- **Hashes**: `source_hash` = `quickXorHash` (same algorithm as the local adapter, so copies group across sources), `sha256` on business drives, `sha1` of personal drives in `extra`.
- **Throttling**: the Graph client (`client.py`) retries 429/5xx with `Retry-After`/backoff and raises `Throttled` when the budget is used up.
- **Upload** (`uploads.py`, only with `PAPERLESS_SOURCES_ONEDRIVE_UPLOAD=true`): always conflict behavior `rename`, never `replace`; small files with one `PUT`, larger ones through an upload session in 320 KiB multiples. A failed chunk continues at the session's `nextExpectedRanges`; a session that cannot be completed is cancelled, so no partial file stays behind. Missing folders are created by Graph; nothing existing is touched.
- **Webhooks** (`webhooks.py`, optional with `PAPERLESS_SOURCES_ONEDRIVE_WEBHOOK_URL`): one Graph subscription per drive, created/renewed/recreated by the hourly task `sources_onedrive.tasks.renew_subscriptions`; the public endpoint `/api/sources/onedrive/webhook/` answers the validation handshake, checks the per-drive `clientState` (HMAC of the drive ID) and only queues a debounced `sync_drive`. Subscription ID and expiry are stored with the tree mirror.
- **Path rules** accept pasted web URLs of the library (file/folder URLs and `AllItems.aspx?id=` views); personal OneDrive URLs are not path based and are ignored.
- `list_paths` (rule preview) walks a fresh delta listing in memory without touching the stored tree. `web_url(item)` returns the item's `webUrl` (from the item, the tree, or built from the library URL).
