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
