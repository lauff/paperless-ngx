# Windows agent: setup guide

The Windows agent ([lauff/paperless-windows-agent](https://github.com/lauff/paperless-windows-agent)) makes folders on a Windows PC available to Paperless. The PC opens one outbound WebSocket over HTTPS to Paperless; no port is opened on the PC. Paperless indexes the files in place, exactly like a local folder or a OneDrive. What else it may do with them is selected per folder **on the PC** (step 4); without a choice it only reads.

Protocol and server internals: [WINDOWS_AGENT_PROTOCOL.md](WINDOWS_AGENT_PROTOCOL.md). Adapter summary: [ADAPTER.md](ADAPTER.md#windows-agent-windows_agent-srcsources_windows_agent).

## Requirements

- Paperless (this fork) reachable from the PC over **HTTPS**. The agent always validates the certificate; a self-signed CA can be pinned in the agent.
- Redis as channel layer (the default `PAPERLESS_REDIS` setup of paperless-ngx). The web process (Granian/ASGI) serves the WebSocket; Celery workers reach the agent through Redis.
- A reverse proxy that passes WebSocket upgrades for `/ws/sources/agent/` (see below).
- Windows 10 or 11 with the agent installed for the user whose folders are shared. The agent runs per user after sign-in, needs no admin rights and also sees that user's network drives.

## 1. Pair the PC

1. In Paperless, open **Sources** (admin only) and click **Add Windows PC** in the card **Windows PCs**. Paperless shows a pairing code such as `ABCD-EFGH`. It is valid for 10 minutes (`PAPERLESS_SOURCES_AGENT_PAIRING_CODE_MINUTES`) and can be used once.
2. On the PC, open the agent from its tray icon, enter the address of Paperless (the same `https://` address as in the browser) and the code, or paste the **pairing link** from the dialog.
3. The dialog in Paperless switches to "The PC is paired" as soon as the agent has used the code. The agent stores its device token protected by Windows (DPAPI, current user) and connects.

Pairing again with the same PC (e.g. after reinstalling the agent) keeps the device, its sources and their documents.

## 2. Choose and enable folders

1. In the agent, choose the folders Paperless may see. For each folder, select its **mode** (see step 4). Folders in OneDrive with "files on demand" are skipped by default, so the agent never triggers downloads; index OneDrive through the OneDrive adapter instead.
2. The folders appear in Paperless below the PC as _pending_. Click **Index** to turn a folder into a source: a dialog asks for the source name and the **include and exclude rules**, like adding a OneDrive folder (default rules preloaded, path test). Nothing is indexed before you confirm.
3. Path rules work as for every source ([PATH_RULES.md](PATH_RULES.md)): paths, glob patterns and extensions, relative or absolute, exclude wins. Windows paths can be pasted as absolute rules, e.g. `D:\Scans\Archive\**` or `\\nas\docs\Old\**`; they are translated to paths inside the folder (also in the path test before the folder is indexed). The **Rules** button of an indexed folder edits them later, with ignored files and the photo check, as on the source list.
   The rule preview lists the folder through the agent, which serves only indexed folders: before the first **Index** the dialog says that no preview is available yet.
4. The first sync lists the folder and consumes the documents (OCR, thumbnails and archive versions are stored by Paperless, never in the folder). After that the agent reports changes itself; Paperless syncs a few seconds later.

**Stop indexing** deactivates the folder's source; the source and its documents stay, and **Index** turns it on again. Removing the folder in the agent marks it as "no longer shared by the PC".

## 3. What happens when the PC is off

- The PC shows as **Offline**, its sources get the badge **Offline**. Nothing is deleted: syncs are skipped instead of failing, so no file is treated as removed.
- Search, OCR text, thumbnails and archive versions stay available. Downloading the **original** answers `503` with `Retry-After` until the PC is back.
- After the PC reconnects, the next sync continues where it stopped; changes made in between are picked up. Pending uploads are retried.
- While the agent is **paused** (tray menu), Paperless does not list or download; the state shows as **Paused**.

## 4. Modes: uploads, renaming, moving and deleting

The mode of a folder is selected in the agent. Paperless shows it but can't change it, and the agent checks it for every request.

| Mode                | Paperless may                                                                       |
| ------------------- | ----------------------------------------------------------------------------------- |
| Read Only (default) | read the files                                                                      |
| Upload Only         | also create new files                                                               |
| Move-Rename         | also rename and move files when the title or the storage path of a document changes |
| Move-Rename-Delete  | also delete the file when its document is deleted                                   |

- When and where files are moved is described in [FILE_OPERATIONS.md](FILE_OPERATIONS.md). The content of a file never changes, and no file is ever replaced (`name (PPL-1).pdf` on conflict).
- A file that is open in a program that locks it, or was changed since the last sync, is left alone and tried again later. The same applies while the PC is offline or the agent is paused.
- **After an update**, folders with "uploads allowed" get Upload Only, all others Read Only. Update server and agent in any order; Move-Rename and Move-Rename-Delete are available once both are updated.

Documents added in Paperless (web, mobile apps, scanner, mail) can be written back as a **new** file ([FILE_OPERATIONS.md](FILE_OPERATIONS.md)). The target is chosen by the storage path, whose storage location is the source. A Windows folder can be a target only if its mode is at least **Upload Only**. The agent creates the file once, never replaces an existing one and removes partial files on failure. While the PC is offline, the upload waits in the outbox.

### Deleting

With **Move-Rename-Delete**, deleting a document deletes its file on the PC, and restoring the document brings it back.

- Deleted files go to the **Recycle Bin** of Windows. Emptying the trash in Paperless leaves them there.
- Drives without a Recycle Bin, such as network drives, use the **trash folder**. There is one per PC, on any drive, and it is selected in the agent. Emptying the trash in Paperless deletes its files there for good.
- Without a trash folder, files on such drives are **deleted for good**. The agent says so when you select the mode, and Paperless when you delete a document.
- A file that is too large for the Recycle Bin goes to the trash folder; without one it stays, and the Sources page lists it.
- While the PC is offline or the agent is paused, the file is deleted later.

## 5. Remove a PC

- **Revoke** invalidates the device token at once and disconnects the agent. Its sources and documents stay; to use the PC again, pair it anew (the same PC gets its sources back).
- **Remove** deletes the PC together with its account and sources, like removing any other account, and disconnects it. Its documents stay unless you choose to delete those that exist only there as well (they go to the trash).

In both cases the files on the PC are not touched. The agent can also be uninstalled on the PC itself; Paperless then shows it as offline until it is revoked or removed here.

## Reverse proxy

The endpoint is `/ws/sources/agent/` on the normal Paperless host. The proxy has to

- pass the WebSocket upgrade (`Upgrade` and `Connection` headers),
- keep idle connections open for longer than three heartbeat intervals (heartbeat 30 s by default, so at least 90 s; 120 s or more is a good value),
- send `X-Forwarded-Proto: https`, and its address has to be listed in `PAPERLESS_TRUSTED_PROXIES`. Without both, the server treats the connection as unencrypted and closes it with `4400` ("TLS required").

The agent sends no `Origin` header; requests with one (browsers) are refused.

### nginx

```nginx
# in the http block
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

# in the server block that proxies Paperless
location /ws/sources/agent/ {
    proxy_pass         <target>;  # same proxy_pass target as for location /
    proxy_http_version 1.1;
    proxy_set_header   Upgrade $http_upgrade;
    proxy_set_header   Connection $connection_upgrade;
    proxy_set_header   Host $host;
    proxy_set_header   X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header   X-Forwarded-Proto $scheme;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
    proxy_buffering    off;
}
```

### Traefik

Traefik passes WebSocket upgrades and sets `X-Forwarded-Proto` by itself. Only the entry point's idle timeout matters (default 180 s, enough):

```yaml
# static configuration
entryPoints:
  websecure:
    address: ':443'
    transport:
      respondingTimeouts:
        idleTimeout: 300s
```

### Caddy

Caddy passes WebSocket upgrades and sets `X-Forwarded-Proto` by itself:

```caddyfile
paperless.example.com {
    reverse_proxy paperless:8000 {
        stream_timeout 0
        stream_close_delay 5m
    }
}
```

In all three cases, add the proxy's address (or its Docker network) to Paperless:

```env
PAPERLESS_TRUSTED_PROXIES=172.18.0.0/16
```

## Settings

| Setting                                           | Default | Meaning                                                                                       |
| ------------------------------------------------- | ------- | --------------------------------------------------------------------------------------------- |
| `PAPERLESS_SOURCES_AGENT_HEARTBEAT_INTERVAL`      | `30`    | Seconds between heartbeats (minimum 5). A PC counts as offline after three missed heartbeats. |
| `PAPERLESS_SOURCES_AGENT_REQUEST_TIMEOUT`         | `30`    | Seconds to wait for an answer to `list`, `changes` and `stat`.                                |
| `PAPERLESS_SOURCES_AGENT_STREAM_TIMEOUT`          | `60`    | Seconds a download or upload may stall.                                                       |
| `PAPERLESS_SOURCES_AGENT_PAIRING_CODE_MINUTES`    | `10`    | Lifetime of a pairing code.                                                                   |
| `PAPERLESS_SOURCES_AGENT_TOKEN_ROTATION_DAYS`     | `30`    | Age after which the device token is rotated on the next connect.                              |
| `PAPERLESS_SOURCES_AGENT_MAX_CONNECTS_PER_MINUTE` | `30`    | Connection attempts per IP and minute before `4429`.                                          |
| `PAPERLESS_SOURCES_AGENT_ALLOW_INSECURE`          | `false` | Accept unencrypted WebSockets. Development only.                                              |

## Troubleshooting

| Symptom in the agent               | Cause                                                                                                                    |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| "TLS required" (close code `4400`) | The proxy does not send `X-Forwarded-Proto: https`, or its address is missing in `PAPERLESS_TRUSTED_PROXIES`.            |
| Connection refused with HTTP 403   | The proxy drops the `Sec-WebSocket-Protocol` header, or adds an `Origin` header.                                         |
| "Not authorized" (`4401`)          | The PC was removed in Paperless, or its token is invalid. Pair again.                                                    |
| Reconnects every 60–90 s           | The proxy's idle timeout is too short.                                                                                   |
| "Too many attempts" (`4429`)       | More than `PAPERLESS_SOURCES_AGENT_MAX_CONNECTS_PER_MINUTE` connects from one IP (several PCs behind one NAT: raise it). |
| Pairing answers `429`              | Too many wrong codes from this IP; wait a minute.                                                                        |

For tests without a PC, `src/sources_windows_agent/testing/sim_agent.py` simulates an agent against a folder on the server.
