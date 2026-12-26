# Sources REST API

Additional endpoints of the fork under `/api/sources/`. They are purely additive. Upstream endpoints only gain optional query parameters and enum values ([Filter documents by source and path](#filter-documents-by-source-and-path)); nothing is removed or changed (checked by `src/sources/tests/test_api.py::TestOpenApi` and against the upstream release, see [Compatibility with upstream clients](#compatibility-with-upstream-clients)). The full schema is in `/api/schema/view/`.

Permissions: managing accounts, drives, rules and ignored files requires an admin (`is_staff` or superuser). The owner of an account or drive may also read it and change its permissions, see [Owner and permissions](#owner-and-permissions). `status/` and `filter-options/` are readable by every authenticated user, limited to what concerns them, `documents/{id}/` by users who may view the document.

Files in a source are changed only by changes of their documents, within the mode of the source ([FILE_OPERATIONS.md](FILE_OPERATIONS.md)). Deleting a drive or an account only removes paperless' own records, on request including the documents that exist only there ([Removing a source with its documents](#removing-a-source-with-its-documents)).

## Endpoints

| Endpoint                                                   | Methods                  | Purpose                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ---------------------------------------------------------- | ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `status/`                                                  | GET                      | `enabled` flag plus one entry per drive: `health` (`ok`, `error`, `never`, `inactive`, `reauth_required`, `offline`, `removing`) and the sync state. `backlog.held` is the number of files that wait for another source, `backlog.held_for` the names of those sources. `splitting` (admins only, otherwise `null`): progress of [splitting documents](INDEXING.md#splitting-existing-documents) that stood for several files.                                                                                                                                 |
| `filter-options/`                                          | GET                      | Drives for the document list's source filter: `id`, `name`, `short_name`, `kind`, `account_name` and `document_count` (documents the user may view with a location in the drive). Readable by every user with the `view_document` permission.                                                                                                                                                                                                                                                                                                                  |
| `adapters/`                                                | GET                      | Installed source types with `display_name` and `capabilities` (`preview`, `interactive_auth`, `upload`, `modes`, `external_mode`, `recycle_bin`, `trash_folder` …).                                                                                                                                                                                                                                                                                                                                                                                            |
| `accounts/`                                                | GET, POST, PATCH, DELETE | Accounts. Types with `interactive_auth` are created via `connect/`, others (e.g. `local`) directly. Credentials are never returned.                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `accounts/connect/`                                        | POST                     | `{adapter_type, kind?, account?}` → `{authorize_url}`. Starts a browser sign-in; `account` re-authenticates an existing account.                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `accounts/admin-consent/`                                  | POST                     | `{adapter_type, tenant}` → `{authorize_url}` for tenant-wide admin consent.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `oauth/callback/`                                          | GET                      | Redirect target of the sign-in (register it as redirect URI, see `PAPERLESS_URL`). Redirects to `/sources?connected=<id>`, `?admin_consent=ok` or `?connect_error=<message>`. The `state` is single-use, expires after 15 minutes and is bound to the user who started the sign-in.                                                                                                                                                                                                                                                                            |
| `accounts/{id}/available-drives/`                          | GET                      | Drives and libraries that can be added (`?search=` for SharePoint sites).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `accounts/{id}/folders/`                                   | GET                      | `?drive=<external_id>&path=/` → sub folders, to choose the root folder.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `drives/`                                                  | GET, POST, PATCH, DELETE | Sources. `POST` takes optional `rules` (omit = default rules, `[]` = everything) and queues the first sync. `account`, `external_id`, `root_path` and `short_name` cannot be changed later. `PATCH {name}` renames a source; see _Source names_ below. `PATCH {mode}` sets what Paperless may do with the files ([FILE_OPERATIONS.md](FILE_OPERATIONS.md#mode-of-a-source)); `mode_needs_sign_in` is true while the account lacks the permissions for it. `PATCH {trash_folder}` sets the folder for deleted files, `""` switches it off. `?account=` filters. |
| `accounts/{id}/permissions/`                               | GET, PATCH               | Owner, users and groups of an account, see [Owner and permissions](#owner-and-permissions).                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `drives/{id}/permissions/`                                 | GET, PATCH               | The same for a single source, which can also use those of its account (`inherit`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `drives/default-rules/`                                    | GET                      | Rules a new source starts with.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `drives/preview/`                                          | POST                     | Dry run for an unsaved source: `{account, external_id, root_path?, kind?, case_sensitive?, rules?, limit?}`.                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `drives/{id}/rules/`                                       | GET, PUT                 | Rules of a source; `PUT {rules: [...]}` replaces all of them and queues a sync.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `drives/{id}/rules/preview/`                               | POST                     | Dry run with the stored rules, or with `rules` from the body (not saved).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `drives/{id}/sync/`                                        | POST                     | Queue a sync now (`409` with `code` `disabled` or `inactive`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `drives/{id}/retry-failed/`                                | POST                     | Queue all failed files again → `{queued}`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `drives/{id}/problems/`                                    | GET                      | Files that could not be indexed (paginated, `?cause=`), see [Failed files](#failed-files).                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `drives/{id}/problems/summary/`                            | GET                      | Number of failed files per cause: `[{cause, count, ignorable}]`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `drives/{id}/problems/retry/`                              | POST                     | `{ids}` or `{cause}` → `{queued}`. Queue these failed files again with fresh attempts.                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `drives/{id}/problems/ignore/`                             | POST                     | `{ids}` or `{cause}` → `{ignored}`. Put these failed files on the ignore list (`ignored/`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `rules/`                                                   | GET, POST, PATCH, DELETE | Single rules (`?drive=` filters). Every change queues a sync. `expression` is the input as typed, `normalized` the form used for matching.                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `rules/test/`                                              | POST                     | `{drive \| account+external_id, path, rules?}` → would `path` be indexed, and which rule (index) decided.                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `ignored/`                                                 | GET, POST, DELETE        | Ignored files (paginated, `?drive=`, `?reason=`). `DELETE` re-includes the file and queues a sync.                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `documents/indexed/`                                       | POST                     | Body `{"documents": [ids]}`; returns `indexed` (the given documents the user may view whose original lives only in a source), `blocked_operations`, `deleted_with_file` and `deleted_for_good` (documents whose file is deleted together with them) `sources_delete_files` and `can_move_files`. Used by the bulk editor.                                                                                                                                                                                                                                      |
| `documents/{document_id}/`                                 | GET                      | Where the file of a document is: `locations` (at most one that exists) with `status`, `web_url` ("Open in OneDrive") and `preferred`; `indexed` (no stored original) and `blocked_operations` (bulk edit methods rejected, see #51), `file_operation`, `deleted_file` and `on_delete` ([FILE_OPERATIONS.md](FILE_OPERATIONS.md#rest-api)).                                                                                                                                                                                                                     |
| `documents/{document_id}/file-operation/retry/`            | POST                     | Try the upload, move or rename of a document's file again (`409` `disabled`/`no_file_operation`, `204` if nothing is left to do).                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `storage-moves/preview/`, `storage-moves/`                 | POST                     | "Move to storage path" for selected documents, see [FILE_OPERATIONS.md](FILE_OPERATIONS.md#move-to-storage-path).                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `filename-dates/preview/`, `filename-dates/`               | POST                     | "Date created from file name" for selected documents, see [Creation dates from file names](#creation-dates-from-file-names).                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `ignore-files/preview/`, `ignore-files/`                   | POST                     | "Ignore files" for selected documents, see [Ignoring files of documents](#ignoring-files-of-documents).                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `photos/search/`                                           | GET, POST, DELETE        | Search for photos among the indexed images: state, start, stop (admins), see [Finding photos](#finding-photos).                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `photos/`                                                  | GET, POST                | Suggested images, and what to do with them (admins), see [Finding photos](#finding-photos).                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `file-changes/`                                            | GET                      | Large changes of files waiting for a confirmation (admins, paginated): `document`, `title`, `kind`, `cause`, `status`, `old_drive_name`, `old_path`, `drive_name`, `new_path`, `identical_file`.                                                                                                                                                                                                                                                                                                                                                               |
| `file-changes/summary/`                                    | GET                      | `waiting`, `collected` (while indexing), `merges`, `limit`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `file-changes/confirm/`, `file-changes/reject/`            | POST                     | `{"documents": [ids]}` or `{"all": true}` → `{"count"}`, see [FILE_OPERATIONS.md](FILE_OPERATIONS.md#large-changes).                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `file-deletions/`, `file-deletions/summary/`               | GET                      | Files of deleted documents that wait for a confirmation or failed (admins, paginated, `?status=`): `document`, `title`, `drive`, `path`, `status`, `place`, `wanted`, `removes_to`, `error`.                                                                                                                                                                                                                                                                                                                                                                   |
| `file-deletions/confirm/`, `reject/`, `retry/`, `dismiss/` | POST                     | Like `file-changes/`, see [FILE_OPERATIONS.md](FILE_OPERATIONS.md#deleting).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `documents/{id}/deleted-file/retry/`                       | POST                     | Try again to bring back the file of a restored document.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `storage-paths/`                                           | GET                      | `storage_paths` with their storage location, and `drives` the user may select, see [Storage locations](#storage-locations).                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `storage-paths/order/`                                     | POST                     | Order of the storage path rules, `{"storage_paths": [ids]}`, see [Storage path rules](#storage-path-rules).                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `documents/{document_id}/storage-path/`                    | GET, POST                | Whether the storage path of a document is automatic or fixed, see [Storage path rules](#storage-path-rules).                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `storage-path-checks/preview/`, `storage-path-checks/`     | POST                     | Check the rules again for selected documents, see [Storage path rules](#storage-path-rules).                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `storage-paths/{id}/`                                      | GET, PATCH               | Storage location of one storage path; `PATCH {path?, location?, drive?, rule?}`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `agent/pairing-codes/`                                     | POST                     | Windows agent: new pairing code (admin) → `{id, code: "ABCD-EFGH", pair_url, expires}`. Valid 10 minutes, single use; the code is only in this answer and stored hashed.                                                                                                                                                                                                                                                                                                                                                                                       |
| `agent/pairing-codes/{id}/`                                | GET                      | `{used, device}`: whether the code was used and by which device (the UI waits for this).                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `agent/pair/`                                              | POST                     | Called by the agent, no session: `{code, device_id, device_name, agent_version}` → `201 {device_token, device, ws_url}`. Wrong codes: `400`; more than 5 failures per minute or 20 per hour from one IP: `429` with `Retry-After`.                                                                                                                                                                                                                                                                                                                             |
| `agent/devices/`                                           | GET, PATCH               | Paired PCs with `status` (`online`, `offline`, `paused`, `update_required`, `revoked`), `last_seen`, agent version, `trash_folder` (on the PC, read-only) and `shares`. `PATCH` renames (`name`). Removing a PC with its drives: `DELETE accounts/{account}/`.                                                                                                                                                                                                                                                                                                 |
| `agent/devices/{id}/revoke/`                               | POST                     | Invalidate the device token and close the connection. Drives and documents stay; the PC must be paired again.                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `agent/shares/`                                            | GET                      | Shared folders (`?device=`): `state` (`pending`, `enabled`, `disabled`), `mode` (selected on the PC, read-only), `uploads_allowed` (`true` unless Read Only), `recycle_bin` (`null`: not reported), `present`, `drive`.                                                                                                                                                                                                                                                                                                                                        |
| `agent/shares/{id}/enable/`                                | POST                     | `{name?, short_name?, rules?}` → the created (or reactivated) drive; queues a sync. A taken `name` is refused (`400`); without `name` a unique one is generated (`Folder (PC)`, `Folder (PC) (2)` …). Rules may use Windows paths of the folder (`D:\Documents\Scans\**`). `409 share_missing` if the PC no longer shares the folder. Re-enabling keeps the stored rules (`rules` is ignored then).                                                                                                                                                            |
| `agent/shares/{id}/disable/`                               | POST                     | Stop indexing the folder; the drive and its documents stay.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

## Failed files

`drives/{id}/problems/` lists the files that used up their attempts ([Backlog](INDEXING.md#backlog)): `id`, `path`, `cause`, `last_error` (original text), `attempts`, `finished_at` and `ignorable`.

`cause` is derived from `last_error` when it is read (`src/sources/problems.py`), so it needs no migration and covers old entries: `unsupported_type`, `password`, `service_unavailable` (Tika or Gotenberg), `damaged`, `conversion_failed`, `interrupted`, `source_error` (file could not be fetched), `processing_failed` or `other`. New values may be added.

`retry/` and `ignore/` take either `ids` (at most 500) or `cause`. `ignore/` skips files with `ignorable: false`: a failed new version of an indexed file, whose document would leave the index. It does not queue a sync, as nothing has to leave the index. `DELETE ignored/{id}/` re-includes a file.

## Storage locations

Where the files of a storage path go ([FILE_OPERATIONS.md](FILE_OPERATIONS.md#storage-location-of-a-storage-path)). The permissions are those of the storage path itself.

```json
{
  "id": 5,
  "name": "Invoices",
  "path": "Invoices/{{ title }}",
  "location": "source",
  "drive": 3,
  "drive_name": "Business",
  "source_removed": false,
  "review": "",
  "original_path": "",
  "suggested_drive": null,
  "suggested_path": ""
}
```

- `location` is `current`, `source` (with `drive`) or `paperless`. Send `path` and `location` together when both change, so that files are never stored by a mix of old and new.
- A `drive` can only be selected by admins, its owner and users who may change it (`400` otherwise). Changing the path or location of a storage path that points to somebody else's source is refused with `403`, also through `/api/storage_paths/{id}/`.
- `review` is `converted` or `candidate` for paths that started with a short name before the update. For candidates, admins get `suggested_drive` and `suggested_path`. Any `PATCH`, also an empty one, settles it.

## Storage path rules

When a storage path is assigned automatically ([STORAGE_PATHS.md](STORAGE_PATHS.md)). `storage-paths/` and `storage-paths/{id}/` contain the rule, and `unreachable` if a rule above it matches every document:

```json
{
  "rule": {
    "enabled": true,
    "position": 2,
    "assignment": "always",
    "filter": {
      "title": { "algorithm": 1, "text": "tax", "insensitive": true },
      "correspondents": { "match": "any", "ids": [4] },
      "tags": { "all": [7], "none": [9] },
      "created": { "from": "2024-01-01" },
      "custom_fields": "[3, \"exact\", \"house\"]"
    }
  },
  "unreachable": false
}
```

- `PATCH storage-paths/{id}/` with `rule` changes the parts that are sent; `filter` is replaced as a whole. It moves nothing.
- `assignment`: `always` or `learned`.
- `content`, `title`, `filename`: `algorithm` as `matching_algorithm` 1–5 of a storage path. `correspondents`, `document_types`, `owners`: `match` is `any`, `none` or `empty` (then without `ids`). `tags`: `any`, `all`, `none`. `custom_fields`: like `custom_field_query` on `/api/documents/`. Incomplete conditions are refused (`400`), because the filter would match more without them.
- `POST storage-paths/order/`: the given storage paths share the places they have now, so others stay where they are. Requires the right to change all of them.
- `GET documents/{id}/storage-path/`: `mode` (`automatic`, `fixed`), `storage_path`, `assigned_by` (kind of the rule, or empty), `waiting` (has an inbox tag), and what the rules decide on: `result`, `result_name`. `POST {"mode": "automatic"}` lets the rules decide and assigns at once, `{"mode": "fixed"}` keeps the current storage path.
- `POST storage-path-checks/preview/` takes a selection like upstream's bulk operations, at most 5000 documents, and `include_fixed` (set fixed ones back to automatic). It returns `changes` (`document`, `title`, `old_name`, `new_name`, `assigned_by`, `waiting`), `set_automatic` (IDs) and the numbers `fixed`, `unchanged` and `not_permitted`. `POST storage-path-checks/` does it in the background and returns `{"count"}`.

**`/api/storage_paths/`** is unchanged. `matching_algorithm`, `match` and `is_insensitive` are derived from the rule:

| Rule                                   | `matching_algorithm`      |
| -------------------------------------- | ------------------------- |
| switched off                           | 0                         |
| learned                                | 6                         |
| always, with a condition on `content`  | 1–5                       |
| always, without a condition on content | 0, there is no equivalent |

`match` is the text of the condition on the content. Only values that differ from the reported ones change the rule, so sending everything back changes nothing: `0` switches it off, `6` makes it learned and removes the condition on the content, `1`–`5` with a text make it "always" with this condition, without a text they switch it off. Other conditions and the position are never changed here.

A storage path sent to `/api/documents/` that differs from the current one fixes the document.

## Removing a source with its documents

`DELETE drives/{id}/` and `DELETE accounts/{id}/` keep all documents (`204`). With `?delete_documents=true` (#163) the documents whose file is in what is removed go to the trash as well:

- The answer is `202 {"status": "removing"}`; a background task does the work in batches. Until it is done, the drive is inactive with `health: "removing"`, accounts and Windows PCs have `removing: true`, and changing, enabling or pairing them is refused (`409`, `code: "removing"`). A repeated `DELETE` only continues the removal.
- Documents of which paperless stores the original or a version are kept.
- The user needs the delete permission for all documents that would be deleted, otherwise `403` and nothing is removed. A value other than `true`, `false`, `1` or `0` returns `400`.

`GET drives/{id}/removal/` and `GET accounts/{id}/removal/` return the numbers beforehand:

```json
{
  "documents_only_here": 128,
  "documents_stored": 1,
  "can_delete_documents": true,
  "storage_paths": ["Invoices"]
}
```

`storage_paths` are those whose storage location is removed.

How it works: [INDEXING.md](INDEXING.md#removing-a-source).

## Owner and permissions

`accounts/{id}/permissions/` and `drives/{id}/permissions/` hold what new documents of the source get (#179, rules in [INDEXING.md](INDEXING.md#owner-and-permissions)):

- `owner` and `permissions` (`{"view": {"users": [], "groups": []}, "change": {...}}`) in upstream's format. `PATCH` takes `owner` and `set_permissions`; what is not given stays.
- `inherit` (drives only): `true` uses the account's settings and drops the drive's own. With `inherit: false` the drive starts from the account's settings. Setting `owner` or `set_permissions` while inheriting is an error (`400`).
- `confirmed: false`: the account was connected before this feature. Nothing is passed on to documents until the permissions are saved once.
- `documents`, `documents_without_owner`: existing documents that `apply_to_documents: true` in the `PATCH` would affect. It runs in the background and requires the permission to change documents (`can_apply`).
- `can_change_owner`: only admins may change the owner (`403` otherwise).

`accounts/` and `drives/` also return `owner`, `owner_name` and `permissions_confirmed`, and drives `inherit_permissions`; for a drive these are the values that apply.

**Users without admin rights** see only the accounts they own and the drives of those accounts, plus single drives they own, in a reduced form without paths, external IDs or errors. They can `GET` lists, single entries and `permissions/`, and `PATCH` `permissions/`. Everything else answers `403`, sources of other users `404`. In `status/` they see only their own drives (`has_sources` tells whether the user has any), and in `filter-options/` only their own and those with documents they may view. View or change permission on a source gives access to its documents, not to the source.

## Filter documents by source and path

`GET /api/documents/` (and full-text search, saved views, "select all") accepts these optional parameters (#142, #169):

| Parameter                    | Matches documents                                                                                  |
| ---------------------------- | -------------------------------------------------------------------------------------------------- |
| `source_drive__id__in=1,2`   | with their file in any of these drives                                                             |
| `source_drive__id__all=1,2`  | in all of these drives; kept for old links, only useful with one drive (#188)                      |
| `source_drive__id__none=1,2` | without a location in these drives                                                                 |
| `is_indexed=true\|false`     | with at least one source location / without one (uploads that only live in paperless' own storage) |
| `source_path=text`           | with a location whose source path contains the text or matches it as a pattern                     |

`source_path` searches the path relative to the root of the source, including the file name (`/Finance/2024/invoice.pdf`), and ignores case. The configured root folder of a source is not part of the path.

- **Text** without `*` and `?`: the path contains it. `/Finance/` finds only the folder, `finance` also parts of folder and file names.
- **Pattern** with `*` (within a folder name), `**` (any number of folders) or `?` (one character): the whole path has to match, in the syntax of the [path rules](PATH_RULES.md#syntax). `mz*/` finds everything below folders that start with `mz`, `*.pdf` all PDFs. Invalid patterns and more than 10 wildcards are rejected with 400.
- With a leading `/`, both may start with the short name of the source, as in workflow path filters: `/my-onedrive/**/mz23/` finds everything below any folder `mz23` in the source `my-onedrive`.

Combined with `source_drive__id__in` or `source_drive__id__all`, the path must match in the selected drives.

Only live locations count; malformed ID lists are ignored like upstream's ID filters. Saved views store them as filter rules with the fork's rule types `1000` (all), `1001` (any), `1002` (none), `1003` (`is_indexed`) and `1004` (`source_path`), so they never collide with upstream's numbers. The saved-view serializer accepts them without a change to the upstream model (no migration in `documents`). Clients that do not know these rule types (mobile apps) see them in the `rule_type` enum and can ignore such rules.

The drive names for the filter come from `filter-options/`.

## Limit workflow triggers to sources

Triggers in `/api/workflows/` and `/api/workflow_triggers/` have two additional optional fields (#206), for the types 1 (_Consumption Started_), 2 (_Document Added_), 3 (_Document Updated_) and the [tag triggers](#tag-triggers). Behavior: [INDEXING.md](INDEXING.md#workflows).

| Field                  | Value                                                                                                                     |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `filter_source_drives` | List of drive IDs, `null` for any source. `[]` matches nothing: it is what remains when all selected sources were removed |
| `filter_source_path`   | Text or pattern as in `source_path` above, `null` for any path. Invalid patterns are rejected with 400                    |

Fields that are not sent keep their stored values, so clients that do not know them can save workflows. For other trigger types a filter, sent or stored, is rejected with 400; send `null` for both when changing the type.

## Tag triggers

Triggers in `/api/workflows/` and `/api/workflow_triggers/` accept two more types (#207): `1001` (_Tag Assigned_) and `1002` (_Tag Removed_). Behavior: [WORKFLOWS.md](WORKFLOWS.md#tag-assigned-and-tag-removed).

| Field          | Value                                                                                                                                           |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `trigger_tags` | List of tag IDs, one of them is enough. Required for the two types, otherwise `[]`. Tags for another type and unknown IDs are rejected with 400 |

If the field is not sent, the stored tags stay. `[]` for a tag trigger means that its tags were deleted: it does not start any more, but can still be saved, e.g. to disable the workflow.

## Creation dates from file names

`POST /api/sources/filename-dates/preview/` and `filename-dates/` take a selection like upstream's bulk operations (`{"documents": [...]}` or `{"all": true, "filters": {...}, "excluded_documents": [...]}`), at most 5000 documents. Both require the right to change documents, and work without `PAPERLESS_SOURCES_ENABLED`. Rules: [INDEXING.md](INDEXING.md#date-in-the-file-name).

- The preview returns `changes` (`document`, `title`, `file_name`, `old_date`, `new_date`, `changed_later`, `new_path`: where the file in a source goes because of the date, or `null`), the numbers `correct`, `without_date` and `not_permitted`, and `history_known`, `starts_workflows` and `limit` (`PAPERLESS_SOURCES_CONFIRM_FILE_CHANGES_ABOVE`).
- `filename-dates/` sets the dates and returns `{"count"}`. Dates with `changed_later` are skipped unless `"include_changed": true` is sent. Search index, files and workflows follow in the background.

## Ignoring files of documents

`POST /api/sources/ignore-files/preview/` and `ignore-files/` take a selection like upstream's bulk operations, at most 5000 documents. Both require the rights for deleting the documents, and work without `PAPERLESS_SOURCES_ENABLED`. No file is changed or deleted. Rules: [INDEXING.md](INDEXING.md#ignoring-files).

- The preview returns `documents` (IDs of those that go to the trash), the numbers of those left out (`not_in_source`, `busy`, `not_permitted`) and `trash_days`.
- `ignore-files/` returns `{"count"}`; the documents go to the trash in the background. `409` with the code `splitting` while documents with several files are being split after an update.
- `documents/indexed/` reports `can_ignore_files`: whether there are sources at all.

## Finding photos

Rules: [INDEXING.md](INDEXING.md#find-photos). All of it is limited to admins and to documents that the user may delete.

- `photos/search/` returns `running`, `checked`, `remaining`, `failed`, `waiting` (names of sources that can't be reached right now), `started_at`, `finished_at` and `found` with the number of images per group (`photo`, `text`, `other`). `POST` starts or continues the search (`409` with the code `disabled` without `PAPERLESS_SOURCES_ENABLED`), `DELETE` stops it; both return the new state.
- `GET photos/?group=photo` returns `count` and `results` with at most 5000 images: `document`, `title`, `drive_name`, `path`, `words`.
- `POST photos/` takes `{"ignore": [ids], "keep": [ids]}` and returns `{"ignored", "kept"}`. Only suggested documents count. `ignore` works like [`ignore-files/`](#ignoring-files-of-documents), including the `409` `splitting`; `keep` means that they are never suggested again.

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
  "rule_counts": [2, 2],
  "partial": false
}
```

`partial: true` means the first sync of the drive is still running and the preview covers only the files found so far (saved drives are previewed from the adapter's local mirror when it has one, without listing the source again).

`rule` and `rule_counts` refer to the position of a rule in the submitted (or stored) list; `rule: null` means no include rule matched. Invalid rules return `400` with one entry per rule: `{"rules": [{}, {"expression": ["…"]}]}`.

## Errors from sources

Adapter errors carry a `code`: `reauth_required` (409, the account is marked as such), `source_unavailable` (503), `throttled` (503 with `retry_after` in seconds: the source asked to slow down; the preview UI retries automatically), `preview_not_supported`, `connect_not_supported`, `unknown_adapter` (400).

## Compatibility with upstream clients

Mobile apps and AI tools such as paperless-ai and paperless-gpt talk to the upstream REST API. They must keep working, also with indexed documents (no stored original, the file is read from the source on demand).

### OpenAPI schema compared with upstream

`_fork/openapi/upstream.json` is the OpenAPI schema of the upstream release the fork is based on. `src/sources/tests/test_api_compat.py::TestSchemaAgainstUpstream` compares the fork's schema with it and fails on every change that could break a client:

- allowed: new paths, operations, response codes and components, new response fields, new optional request fields and query parameters, new enum values, changed descriptions;
- reported: removed or renamed paths, operations (`operationId`), parameters, fields, components and enum values; changed types, formats, `nullable` or `$ref`s; new required request fields, parameters or bodies; response fields that are no longer required.

The rules are in `src/sources/tests/openapi_compat.py`. The test runs in the backend job of CI like every fork test. After merging an upstream release, regenerate the baseline (step 5 in [UPSTREAM.md](UPSTREAM.md#process)):

```bash
uv run python _fork/tools/upstream_openapi.py vX.Y.Z
```

### AI tools

`TestPaperlessGpt` and `TestPaperlessAi` in the same file replay the requests these tools send against an indexed document and check that its source is left untouched: listing and filtering (tags, correspondents, content, full-text search, `fields=`), reading the document, metadata, thumbnail and file (`download/`, `?original=true`), creating tags, correspondents, document types and custom fields, `PATCH` of metadata and custom fields, `bulk_edit`, notes, task status, deleting into the trash and emptying it, and paperless-gpt's OCR result stored with `update_version/` (the new version is stored in paperless' media like any upstream document; the original in the source is not changed).

The request lists come from the clients' sources (paperless-gpt `paperless.go`, paperless-ai `src/server/paperless/client.ts` and `src/server/backend/paperless.ts`). Check them again when a client adds features.

### Manual check with a mobile app

Run through this list with a mobile app (e.g. Paperless Mobile or Swift Paperless) against a fork instance with at least one connected source, before a fork release that changes the API or document handling:

- [ ] Log in with user name and password, and with an API token.
- [ ] The document list shows indexed documents with thumbnails; scrolling loads further pages.
- [ ] Full-text search and filters (tag, correspondent, document type, date) find indexed documents.
- [ ] Open an indexed document: the preview shows the original file (PDF and an image scan).
- [ ] Download and share the original of an indexed document; the file is identical to the one in the source.
- [ ] Edit title, created date, tags, correspondent, document type and a custom field; the changes show in the web UI.
- [ ] Add a note.
- [ ] Delete an indexed document: it goes to the trash, the file in the source stays.
- [ ] Upload a new document from the app (camera scan); it is consumed and appears in the list.
- [ ] Inbox and saved views (dashboard) work.
- [ ] The file in the source is unchanged afterwards (same size, modification time and checksum).

## Source names

A source's `name` is its display name in the Sources page, document locations
and the source filter. Names are unique across all sources, compared
case-insensitively after trimming surrounding whitespace; they are stored
trimmed. `POST`/`PATCH drives/` with a taken or blank name returns `400` with
an error on `name` (`A source with this name already exists.`). Renaming to
the own name in another case is allowed. Migration `sources.0006` renamed
existing duplicates once (`Name (2)` …; the oldest source keeps its name).

`short_name` is not the display name: it is the first segment of the
`/<short name>/<path>` paths that workflow filters and storage-path upload
targets use, so it stays fixed when a source is renamed and cannot be changed
through the API (`400`). A taken `short_name` on create returns `400`.
