# Microsoft Graph: Entra app registration

The OneDrive/SharePoint adapter (`src/sources_onedrive/`) reads files through Microsoft Graph with **delegated** permissions: it acts as the signed-in user and sees exactly what that user can see. One app registration serves personal Microsoft accounts, work/school accounts and SharePoint libraries.

## 1. Register the app

1. Open the [Microsoft Entra admin center](https://entra.microsoft.com) → **Identity → Applications → App registrations → New registration**.
   - Any Microsoft account can create a registration; for work accounts you can also do it in your own tenant.
2. **Name**: e.g. `paperless-ngx`.
3. **Supported account types**: _Accounts in any organizational directory (Any Microsoft Entra ID tenant - Multitenant) and personal Microsoft accounts (e.g. Skype, Xbox)_.
   - Only work accounts of one organization? Choose _single tenant_ and set `PAPERLESS_SOURCES_ONEDRIVE_TENANT` to that tenant (see below). Personal accounts then cannot sign in.
4. **Redirect URI**: platform **Web**, value `https://<your-paperless-host>/api/sources/oauth/callback/`. paperless builds it from `PAPERLESS_URL` (set it when paperless runs behind a reverse proxy), otherwise from the request.
   - Must match exactly (scheme, host, trailing slash). Personal accounts require `https://` except for `http://localhost`.
5. **Register**, then note the **Application (client) ID** from the overview page.

## 2. Client secret

**Certificates & secrets → Client secrets → New client secret**. Copy the **value** (not the secret ID) right away; it is shown only once. Secrets expire (max. 24 months): put a reminder in your calendar, add the new secret before the old one expires, then update `PAPERLESS_SOURCES_ONEDRIVE_CLIENT_SECRET`. Existing sign-ins keep working.

Certificate credentials are not supported yet.

## 3. API permissions

**API permissions → Add a permission → Microsoft Graph → Delegated permissions**:

| Permission                                   | Why                                                              |
| -------------------------------------------- | ---------------------------------------------------------------- |
| `User.Read`, `openid`, `profile`             | Account name, tenant and account kind at sign-in                 |
| `offline_access`                             | Refresh token, so syncing keeps running without signing in again |
| `Files.Read.All`                             | Read the user's OneDrive and files shared with them              |
| `Sites.Read.All`                             | Find SharePoint sites and read their document libraries          |
| `Files.ReadWrite.All`, `Sites.ReadWrite.All` | Only for sources whose mode is not Read Only                     |

paperless requests the read-only set as long as every source of the account is Read Only. When a source gets another mode ([FILE_OPERATIONS.md](FILE_OPERATIONS.md#mode-of-a-source)), the Sources page asks to sign in to the account again; the mode takes effect after that. Admin consent includes the write permissions as soon as any OneDrive source has another mode. Even with write permissions, files are only created, renamed and moved as the mode allows ([FILE_OPERATIONS.md](FILE_OPERATIONS.md)): existing files are never overwritten (conflict behavior `fail`), and a file that was changed meanwhile is left alone (`If-Match`).

## 4. Admin consent (work accounts)

Many organizations block user consent for `*.All` permissions. A tenant admin grants them once for the whole organization:

- in the app registration (if it lives in that tenant): **API permissions → Grant admin consent for <tenant>**, or
- from paperless: the sources page offers "Admin consent" for a tenant; it opens `https://login.microsoftonline.com/<tenant>/v2.0/adminconsent?...` and comes back to the same redirect URI.

Afterwards every user of that tenant can connect their account without a consent prompt.

## 5. Configure paperless

| Variable                                     | Default  | Meaning                                                                                                |
| -------------------------------------------- | -------- | ------------------------------------------------------------------------------------------------------ |
| `PAPERLESS_SOURCES_ONEDRIVE_CLIENT_ID`       | –        | Application (client) ID. Without it the OneDrive adapter cannot connect accounts.                      |
| `PAPERLESS_SOURCES_ONEDRIVE_CLIENT_SECRET`   | –        | Client secret value                                                                                    |
| `PAPERLESS_SOURCES_ONEDRIVE_TENANT`          | `common` | `common` (personal + work), `organizations`, `consumers`, or a tenant ID/domain for single-tenant apps |
| `PAPERLESS_SOURCES_ONEDRIVE_MAX_RETRIES`     | `5`      | Attempts per Graph request on 429/5xx/network errors                                                   |
| `PAPERLESS_SOURCES_ONEDRIVE_MAX_RETRY_WAIT`  | `120`    | Longest `Retry-After` (seconds) a worker waits; longer waits end the sync run and it is retried later  |
| `PAPERLESS_SOURCES_ONEDRIVE_MAX_CONCURRENCY` | `4`      | Parallel Graph calls per account and worker process                                                    |
| `PAPERLESS_SOURCES_ONEDRIVE_WEBHOOK_URL`     | –        | Public `https` URL of `/api/sources/onedrive/webhook/`; empty = polling only (step 6)                  |
| `PAPERLESS_SOURCES_ONEDRIVE_TIMEOUT`         | `60`     | HTTP timeout in seconds                                                                                |

Throttling: Microsoft Graph limits requests per account. When it answers `429`, every caller of that account (syncs, webhooks, the rule preview) pauses for the requested time; the pause is shared through the cache (Redis), so the web server and all workers respect it. The first sync of a large drive can take a long time and may be throttled several times; it continues where it stopped. Starting more syncs or reloading the preview meanwhile does not make it faster.

Refresh tokens are stored encrypted in `SourceAccount` (key `PAPERLESS_SOURCES_SECRET_KEY`, fallback `PAPERLESS_SECRET_KEY`). Losing or changing that key means every account has to sign in again.

## 6. Webhooks (optional)

Without webhooks, paperless finds changes by polling every few minutes (`PAPERLESS_SOURCES_SYNC_CRON`). With webhooks, Graph notifies paperless right after a change and the drive is synced within seconds; polling stays active as a fallback.

1. paperless must be reachable from the internet via `https` (valid certificate) at `/api/sources/onedrive/webhook/`. The endpoint needs no login; notifications are verified with a per-drive `clientState` derived from `PAPERLESS_SOURCES_SECRET_KEY`.
2. Set `PAPERLESS_SOURCES_ONEDRIVE_WEBHOOK_URL=https://<your-paperless-host>/api/sources/onedrive/webhook/`.
3. An hourly task creates one subscription per active drive, renews it three days before it expires (Graph allows ~29 days) and recreates it if Graph dropped it. Subscriptions of inactive drives or accounts that need to sign in again are cancelled. Cancelling a subscription only stops notifications; it never touches files.

A notification only queues the sync of the drive (debounced to one sync per 5 seconds); nothing is processed in the request itself.

## Personal vs. work accounts

|                        | Personal (outlook.com, live.com …)            | Work/school (Entra ID)                                                  |
| ---------------------- | --------------------------------------------- | ----------------------------------------------------------------------- |
| Login endpoint         | `consumers` (via `common`)                    | `organizations` or the tenant (via `common`)                            |
| Tenant ID (`tid`)      | always `9188040d-6c67-4c5b-b112-36a304b66dad` | the organization's tenant ID                                            |
| Consent                | the user consents                             | user consent if allowed by the tenant, otherwise admin consent (step 4) |
| Drives                 | one OneDrive                                  | OneDrive for Business plus SharePoint document libraries                |
| File hashes            | `quickXorHash`, `sha1Hash`                    | `quickXorHash`, often `sha256Hash`                                      |
| Refresh token lifetime | 90 days sliding; revoked on password change   | 90 days sliding; tenant policies (Conditional Access) may shorten it    |

paperless reads the account kind and tenant from the ID token at sign-in. If a refresh token is revoked or expires, the account shows "Sign-in required" and syncing of its drives pauses until the user connects it again; documents and locations are kept.

## How the sign-in works

1. The UI calls `POST /api/sources/accounts/connect/` with `adapter_type=onedrive` and an optional kind (`personal`/`business`), and redirects the browser to the returned Microsoft URL (authorization code flow with PKCE).
2. Microsoft redirects back to `/api/sources/oauth/callback/`. paperless exchanges the code for tokens, creates the `SourceAccount` (or renews the credentials of an existing one with the same tenant and user name) and redirects to the sources page.
3. Access tokens are refreshed automatically shortly before they expire and once on HTTP 401; the rotated refresh token is stored right away.

The OAuth code is in `src/sources_onedrive/oauth.py` (no MSAL, plain `httpx`, so upstream's dependencies stay untouched), the Graph client with retries and throttling in `src/sources_onedrive/client.py`.
