# Microsoft Graph test doubles

The OneDrive/SharePoint adapter is tested entirely without a Microsoft account. [`graph_mock.py`](graph_mock.py) is an in-memory fake of the Graph endpoints the adapter uses; [`conftest.py`](conftest.py) exposes it as pytest fixtures.

## Fixtures

| Fixture                  | Provides                                                                                                       |
| ------------------------ | -------------------------------------------------------------------------------------------------------------- |
| `graph`                  | Empty `GraphMock` (no accounts).                                                                               |
| `graph_account`          | A personal Microsoft account with an empty OneDrive (`FakeAccount`).                                           |
| `graph_business_account` | A work account with OneDrive for Business plus SharePoint site "HR" with libraries "Documents" and "Policies". |
| `graph_client`           | `httpx.Client` authenticated as `graph_account` (follows redirects), routed to the fake.                       |
| `graph_httpx`            | Routes **all** httpx traffic through the fake via pytest-httpx, for code that creates its own clients.         |
| `ms_account`             | Stored credentials (refresh token) of `graph_account` as a `MemoryAccount` (no DB).                            |
| `ms_business_account`    | The same for `graph_business_account`.                                                                         |
| `sleeps`                 | List to pass as `GraphClient(sleep=sleeps.append)`: collects retry waits instead of sleeping.                  |

An autouse fixture sets `PAPERLESS_SOURCES_ONEDRIVE_*` to match the fake's app registration, isolates `DATA_DIR`/`SOURCES_TMP_DIR` per test and lowers the retry budget.

Code under test can also get a transport directly: `httpx.Client(transport=graph.transport())`.

## Changing the fake drive

`FakeGraphDrive` is changed the way a user changes files in OneDrive; delta responses are generated from these operations:

```python
drive = graph_account.drive
item_id = drive.create("/Finance/2024/invoice.pdf", b"%PDF...")
drive.modify("/Finance/2024/invoice.pdf", b"%PDF v2")
drive.move("/Finance", "/Archive/Finance")  # only the folder appears in delta
drive.delete("/Archive/Finance/2024/invoice.pdf")
drive.files()  # {path: bytes} for assertions
drive.expire_tokens()  # next delta call with an old token: 410 resyncRequired
drive.page_size = 2  # force @odata.nextLink paging
```

`FakeGraphDrive(report_deleted_children=False)` reports only the folder itself when a folder is deleted.

## Covered endpoints and behavior

- **Token endpoint** `POST https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token`: `authorization_code` (`graph.issue_auth_code(account)`, single use) and `refresh_token` grants, refresh token rotation, `id_token` with `oid`/`tid`/`preferred_username`, `invalid_grant` after `graph.revoke(account)`, `invalid_client` for a wrong `client_id` (`graph.client_id`).
- **Bearer check** on every Graph call: 401 `InvalidAuthenticationToken`; `graph.expire_access_tokens()` forces a refresh.
- `/me`, `/me/drive`, `/me/drives`, `/me/followedSites` (`account.followed_sites`; 400 for personal accounts), `/drives/{id}`.
- **SharePoint**: `/sites?search=`, `/sites/{hostname}:/sites/{path}`, `/sites/{id}/drives` (document libraries are drives with their own delta).
- **Items**: `/drives/{id}/items/{item-id}`, `/root:/path`, `/items/{id}:/relative/path`, `/children`; `eTag`, `cTag`, `size`, `file.hashes.quickXorHash` (plus `sha1Hash` on personal / `sha256Hash` on business drives), `parentReference.path`, `@microsoft.graph.downloadUrl`; 404 `itemNotFound`.
- **Delta** `/root/delta` and folder-scoped `/items/{id}/delta`: full listing (parents before children), paging via `@odata.nextLink`, `@odata.deltaLink`, `token=latest`, `410 resyncRequired`, `deleted` facet. Like the real API, **delta responses carry no `parentReference.path`** and a renamed/moved folder is reported **without its descendants**, so the adapter must track items by ID.
- **Download**: `/content` answers `302` to a pre-authenticated URL; that URL rejects an `Authorization` header (httpx drops it on cross-origin redirects), supports `Range` (206/416) and becomes invalid when the file changes.
- **Upload**: `PUT .../{name}:/content` and `createUploadSession` + chunked `PUT` with `Content-Range` (202 with `nextExpectedRanges`, 201 at the end, 416 on wrong offsets, `GET` returns the session status, `DELETE` cancels); `@microsoft.graph.conflictBehavior` `rename` ("scan 1.pdf"), `fail` (409) and `replace`; missing folders on the path are created.
- **Subscriptions** `POST /subscriptions` (requires `https` notification URL), `GET`/`PATCH`/`DELETE /subscriptions/{id}`; stored in `graph.subscriptions`.
- **Failures**: `graph.inject(429, times=2, retry_after=3)`, `graph.inject(503, match=r"/delta$")`, or a predicate on the request.
- `graph.requests` records every request for assertions; `graph.hooks` (`hook(request, response) -> response`) can replace responses, e.g. to truncate downloads or break a connection mid-stream.

The fake is itself covered by [`test_graph_mock.py`](test_graph_mock.py).
