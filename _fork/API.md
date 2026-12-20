# Sources REST API

Additional endpoints of the fork under `/api/sources/`. They are purely additive: no upstream endpoint, serializer or OpenAPI component changes (checked by `src/sources/tests/test_api.py::TestOpenApi`). The full schema is in `/api/schema/view/`.

Permissions: managing accounts, drives, rules and ignored files requires an admin (`is_staff` or superuser). `status/` is readable by every authenticated user, `documents/{id}/` by users who may view the document.

No endpoint moves, renames or deletes files in a source. Deleting a drive or an account only removes paperless' own records.

## Endpoints

| Endpoint                          | Methods                  | Purpose                                                                                                                                                                                                                                                                             |
| --------------------------------- | ------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `status/`                         | GET                      | `enabled` flag plus one entry per drive: `health` (`ok`, `error`, `never`, `inactive`, `reauth_required`) and the sync state.                                                                                                                                                       |
| `adapters/`                       | GET                      | Installed source types with `display_name` and `capabilities` (`preview`, `interactive_auth`, `upload` …).                                                                                                                                                                          |
| `accounts/`                       | GET, POST, PATCH, DELETE | Accounts. Types with `interactive_auth` are created via `connect/`, others (e.g. `local`) directly. Credentials are never returned.                                                                                                                                                 |
| `accounts/connect/`               | POST                     | `{adapter_type, kind?, account?}` → `{authorize_url}`. Starts a browser sign-in; `account` re-authenticates an existing account.                                                                                                                                                    |
| `accounts/admin-consent/`         | POST                     | `{adapter_type, tenant}` → `{authorize_url}` for tenant-wide admin consent.                                                                                                                                                                                                         |
| `oauth/callback/`                 | GET                      | Redirect target of the sign-in (register it as redirect URI, see `PAPERLESS_URL`). Redirects to `/sources?connected=<id>`, `?admin_consent=ok` or `?connect_error=<message>`. The `state` is single-use, expires after 15 minutes and is bound to the user who started the sign-in. |
| `accounts/{id}/available-drives/` | GET                      | Drives and libraries that can be added (`?search=` for SharePoint sites).                                                                                                                                                                                                           |
| `accounts/{id}/folders/`          | GET                      | `?drive=<external_id>&path=/` → sub folders, to choose the root folder.                                                                                                                                                                                                             |
| `drives/`                         | GET, POST, PATCH, DELETE | Sources. `POST` takes optional `rules` (omit = default rules, `[]` = everything) and queues the first sync. `account`, `external_id` and `root_path` cannot be changed later. `?account=` filters.                                                                                  |
| `drives/default-rules/`           | GET                      | Rules a new source starts with.                                                                                                                                                                                                                                                     |
| `drives/preview/`                 | POST                     | Dry run for an unsaved source: `{account, external_id, root_path?, kind?, case_sensitive?, rules?, limit?}`.                                                                                                                                                                        |
| `drives/{id}/rules/`              | GET, PUT                 | Rules of a source; `PUT {rules: [...]}` replaces all of them and queues a sync.                                                                                                                                                                                                     |
| `drives/{id}/rules/preview/`      | POST                     | Dry run with the stored rules, or with `rules` from the body (not saved).                                                                                                                                                                                                           |
| `drives/{id}/sync/`               | POST                     | Queue a sync now (`409` with `code` `disabled` or `inactive`).                                                                                                                                                                                                                      |
| `rules/`                          | GET, POST, PATCH, DELETE | Single rules (`?drive=` filters). Every change queues a sync. `expression` is the input as typed, `normalized` the form used for matching.                                                                                                                                          |
| `rules/test/`                     | POST                     | `{drive \| account+external_id, path, rules?}` → would `path` be indexed, and which rule (index) decided.                                                                                                                                                                           |
| `ignored/`                        | GET, POST, DELETE        | Ignored files (paginated, `?drive=`, `?reason=`). `DELETE` re-includes the file and queues a sync.                                                                                                                                                                                  |
| `documents/indexed/`              | POST                     | Body `{"documents": [ids]}`; returns `indexed` (the given documents the user may view whose original lives only in a source) and `blocked_operations`. Used by the bulk editor.                                                                                                     |
| `documents/{document_id}/`        | GET                      | All locations of a document with `status`, `web_url` ("Open in OneDrive") and `preferred`; `duplicate` is true for more than one location; `indexed` (no stored original) and `blocked_operations` (bulk edit methods rejected, see #51).                                           |
| `agent/pairing-codes/`            | POST                     | Windows agent: new pairing code (admin) → `{id, code: "ABCD-EFGH", pair_url, expires}`. Valid 10 minutes, single use; the code is only in this answer and stored hashed.                                                                                                            |
| `agent/pairing-codes/{id}/`       | GET                      | `{used, device}`: whether the code was used and by which device (the UI waits for this).                                                                                                                                                                                            |
| `agent/pair/`                     | POST                     | Called by the agent, no session: `{code, device_id, device_name, agent_version}` → `201 {device_token, device, ws_url}`. Wrong codes: `400`; more than 5 failures per minute or 20 per hour from one IP: `429` with `Retry-After`.                                                  |
| `agent/devices/`                  | GET, PATCH               | Paired PCs with `status` (`online`, `offline`, `paused`, `update_required`, `revoked`), `last_seen`, agent version and `shares`. `PATCH` renames (`name`). Removing a PC with its drives: `DELETE accounts/{account}/`.                                                             |
| `agent/devices/{id}/revoke/`      | POST                     | Invalidate the device token and close the connection. Drives and documents stay; the PC must be paired again.                                                                                                                                                                       |
| `agent/shares/`                   | GET                      | Shared folders (`?device=`): `state` (`pending`, `enabled`, `disabled`), `uploads_allowed` (set on the PC, read-only), `present`, `drive`.                                                                                                                                          |
| `agent/shares/{id}/enable/`       | POST                     | `{name?, short_name?, rules?}` → the created (or reactivated) drive; queues a sync. Rules may use Windows paths of the folder (`D:\Documents\Scans\**`). `409 share_missing` if the PC no longer shares the folder.                                                                 |
| `agent/shares/{id}/disable/`      | POST                     | Stop indexing the folder; the drive and its documents stay.                                                                                                                                                                                                                         |

## Preview response

```json
{
  "total": 6,
  "included": 2,
  "excluded": 4,
  "not_included": 2,
  "truncated": false,
  "limit": 50000,
  "included_samples": ["/Scans/a.pdf"],
  "excluded_samples": [{ "path": "/Pictures/IMG_1.jpg", "rule": 1 }],
  "rule_counts": [2, 2]
}
```

`rule` and `rule_counts` refer to the position of a rule in the submitted (or stored) list; `rule: null` means no include rule matched. Invalid rules return `400` with one entry per rule: `{"rules": [{}, {"expression": ["…"]}]}`.

## Errors from sources

Adapter errors carry a `code`: `reauth_required` (409, the account is marked as such), `source_unavailable` (503), `preview_not_supported`, `connect_not_supported`, `unknown_adapter` (400).
