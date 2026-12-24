# Deployment on a server (Docker)

How to run the fork on a (virtual) server with Docker Compose. The example files are in [`_fork/deploy/`](deploy/):

| File                                              | Purpose                                                                |
| ------------------------------------------------- | ---------------------------------------------------------------------- |
| [`docker-compose.yml`](deploy/docker-compose.yml) | paperless, PostgreSQL, Valkey (Redis)                                  |
| [`env.example`](deploy/env.example)               | → `.env`: image tag, database password, host name, local source folder |
| [`fork.env.example`](deploy/fork.env.example)     | → `fork.env`: paperless settings and secrets, sources, OneDrive app    |

The general upstream documentation (users, OCR, mail, backups with the document exporter) applies unchanged: [docs.paperless-ngx.com](https://docs.paperless-ngx.com/setup/).

## What is stored where

In index-only mode the originals stay where they are; paperless only keeps derived data. Every kind of data has its own volume, so they can be placed, sized and backed up separately:

| Volume / mount          | Path in the container                    | Contents                                                                                   | Backup                        |
| ----------------------- | ---------------------------------------- | ------------------------------------------------------------------------------------------ | ----------------------------- |
| `pgdata`                | (database container)                     | Documents, metadata, tags, sources, sync state, encrypted OneDrive refresh tokens          | **yes**                       |
| `data`                  | `/usr/src/paperless/data`                | Settings state, local-source snapshots (`sources/local/`), logs                            | **yes**                       |
| `index`                 | `/usr/src/paperless/data/index`          | Full-text index                                                                            | no (`document_index reindex`) |
| `media`                 | `/usr/src/paperless/media`               | Archive PDFs (OCR result), thumbnails, documents uploaded to paperless (not from a source) | **yes**                       |
| `scratch`               | `/tmp/paperless`                         | Temporary copies of originals during OCR and downloads (`PAPERLESS_SOURCES_TMP_DIR`)       | no                            |
| `./consume`, `./export` | `/usr/src/paperless/consume`, `…/export` | Upstream consume folder and document exporter target                                       | as upstream                   |
| local sources (bind)    | `/sources/…`                             | Your folders. Mounted **read-only** (`:ro`), unless Paperless may write there              | your own backup               |
| `fork.env`              | –                                        | `PAPERLESS_SECRET_KEY`, `PAPERLESS_SOURCES_SECRET_KEY`, OneDrive client secret             | **yes, kept private**         |

Size `media` for roughly the size of your documents again (archive PDFs) plus thumbnails; `scratch` needs room for the largest few files being processed at the same time. Documents uploaded to paperless (app, scanner, web) whose target is a source wait in `media` as ordinary originals until they are written into the source; then the copy in `media` is removed.

Without `PAPERLESS_SOURCES_SECRET_KEY` the refresh tokens are encrypted with `PAPERLESS_SECRET_KEY`. Losing the key means every OneDrive account has to sign in again; nothing else is lost.

## 1. Prepare the server

- Docker Engine with the Compose plugin.
- A reverse proxy with HTTPS in front of paperless (not part of this example, e.g. the Traefik or nginx already running on the server) and a DNS name for it. HTTPS is needed for the Microsoft sign-in redirect and for OneDrive webhooks; webhooks additionally need the name to be reachable from the internet. Without that, OneDrive finds changes by polling only.
- The local folders to index, readable by the user given as `USERMAP_UID`/`USERMAP_GID` (default 1000).

## 2. Choose the image

The fork publishes `ghcr.io/lauff/paperless-ngx`:

| Tag              | Built by                                                                                   |
| ---------------- | ------------------------------------------------------------------------------------------ |
| `vX.Y.Z-fork.N`  | a fork release tag (see [UPSTREAM.md](UPSTREAM.md#making-a-fork-release)); recommended     |
| `latest`         | the newest fork release                                                                    |
| any (e.g. `dev`) | manual run of the workflow "Fork Docker image" (Actions → Run workflow) on a branch or tag |
| `sha-<short>`    | every build, for pinning                                                                   |

Set the tag as `PAPERLESS_TAG` in `.env`. The workflow builds `linux/amd64` by default; pick `linux/arm64` for ARM servers. If the package is private, run `docker login ghcr.io` with a personal access token that has `read:packages` (or make the package public in its GitHub settings).

Building on the server instead: `docker build -t ghcr.io/lauff/paperless-ngx:local .` in a checkout of the fork, then `PAPERLESS_TAG=local`.

## 3. Configure

```bash
mkdir -p /opt/paperless && cd /opt/paperless
# copy the files from _fork/deploy/ here, then:
cp env.example .env
cp fork.env.example fork.env
chmod 600 .env fork.env
openssl rand -base64 48   # once for PAPERLESS_SECRET_KEY, once for PAPERLESS_SOURCES_SECRET_KEY
```

- `.env`: `POSTGRES_PASSWORD`, `LOCAL_SOURCE_DIR`, `PAPERLESS_TAG`.
- `fork.env`: both secret keys, `PAPERLESS_URL` = the public HTTPS URL, e.g. `https://paperless.example.org`, time zone, OCR languages, `USERMAP_UID`/`USERMAP_GID`.
- Uploads into the sources, renaming and moving need no setting here: set the mode of the source on the Sources page and, for uploads, select it as storage location of a storage path. Local folders must be mounted writable for this, see below. When updating from a version with `PAPERLESS_SOURCES_UPLOAD_ENABLED`, keep that variable until the update is done. Details in [FILE_OPERATIONS.md](FILE_OPERATIONS.md).
- More local folders: add one read-only bind mount per folder under `webserver.volumes`, e.g. `- /mnt/nas/scans:/sources/scans:ro`. The path inside the container (`/sources/scans`) is what you enter as folder when adding the source in Paperless.
- **Local folders Paperless may change** (mode Upload Only or Move-Rename): mount them without `:ro` (`LOCAL_SOURCE_ACCESS=rw` in `.env` for the first one). The user of the container (`USERMAP_UID`/`USERMAP_GID`) needs write access to the folder. Files keep their owner and times when they are moved; new files belong to that user. Until the folder is writable, the Sources page shows a warning and operations are not possible. Moving works best within one file system: mount the folder as a whole instead of its subfolders one by one.
- OneDrive and SharePoint: register the Entra app as described in [GRAPH.md](GRAPH.md) (redirect URI `<PAPERLESS_URL>/api/sources/oauth/callback/`) and fill in `PAPERLESS_SOURCES_ONEDRIVE_*`. Keep `PAPERLESS_SOURCES_ONEDRIVE_WEBHOOK_URL` only if the server is reachable from the internet.

## 4. Start

```bash
docker compose up -d
docker compose exec webserver python3 manage.py createsuperuser
docker compose logs -f webserver        # first start runs the migrations
```

### Reverse proxy

HTTPS is terminated by your own reverse proxy (e.g. Traefik). It must:

- route the public HTTPS URL to the paperless container on port **8000**: either `127.0.0.1:8000` on the host (published by the example) or the container directly over a shared Docker network (then the `ports` entry can be removed);
- pass **WebSocket** upgrades through (paperless uses them under `/ws/` for status updates);
- allow large request bodies (uploads) and long timeouts for downloads.

#### Traefik

Attach the web server to Traefik's Docker network and add labels to the `webserver` service, for example (network `traefik`, entry point `websecure`, certificate resolver `lets-encrypt`; use the names of your Traefik setup):

```yaml
  webserver:
    networks:
      - default
      - traefik
    labels:
      - traefik.enable=true # needed when Traefik runs with exposedByDefault=false
      - traefik.docker.network=traefik
      - traefik.http.routers.paperless.rule=Host(`paperless.example.org`)
      - traefik.http.routers.paperless.entrypoints=websecure
      - traefik.http.routers.paperless.tls=true
      - traefik.http.routers.paperless.tls.certresolver=lets-encrypt
      - traefik.http.services.paperless.loadbalancer.server.port=8000

networks:
  traefik:
    external: true
```

Traefik passes WebSockets through without extra configuration. Keep `PAPERLESS_BIND_ADDR=0.0.0.0` (set in `fork.env.example`): otherwise the web server may listen on IPv6 only and Traefik gets "Bad Gateway". If the router does not show up in Traefik at all, check `traefik.enable=true` and the network name; restarting Traefik makes it pick up a network it was not attached to before.

Set `PAPERLESS_URL` in `fork.env` to exactly that public HTTPS URL. paperless uses it for the Microsoft sign-in redirect URI and for links; it must match the redirect URI registered in the Entra app.

## 5. Add sources and check

1. Log in as admin, open **Sources** in the sidebar (German UI: "Quellen") and add a source: a local folder with the container path (`/sources/local`), or OneDrive/SharePoint via "Connect …".
2. The first sync starts right away; `Sources` shows its state. Further syncs run every `PAPERLESS_SOURCES_SYNC_CRON` (default every 5 minutes) and, with webhooks, right after a change in OneDrive.
3. Check the result: the documents appear in the document list; `docker compose exec webserver find /usr/src/paperless/media/documents/originals -type f` lists nothing for indexed documents; the files in the sources are unchanged.

## Updates

```bash
# set the new PAPERLESS_TAG in .env
docker compose pull
docker compose up -d
```

Migrations run on start. Back up first (below). Downgrades are not supported once new migrations ran.

## Backup

Back up the database (`docker compose exec db pg_dump -U paperless paperless > paperless.sql`), the `data` and `media` volumes and `fork.env`, or use upstream's document exporter (`document_exporter ../export`). The index and the scratch volume are rebuilt on demand. Originals in the sources are not part of a paperless backup; back them up where they live.

## Troubleshooting

- **Web server restarts with "Address family not supported by protocol"**: the host has no IPv6. Set `PAPERLESS_BIND_ADDR=0.0.0.0` in `fork.env` (the example does).
- **Local source shows errors / no documents**: the folder is not readable by `USERMAP_UID`, or the path entered in Paperless is the host path instead of the container path.
- **OneDrive account "sign in again"**: the refresh token expired or the secret key changed; use "Sign in again" on the sources page.
- **Webhook subscriptions fail**: `PAPERLESS_SOURCES_ONEDRIVE_WEBHOOK_URL` must be a public `https` URL with a valid certificate; check `docker compose logs webserver | grep -i subscription`.

## Tested

The example was tested on a fresh Docker host (Docker 29, no IPv6) with an image of the fork's backend on top of upstream 3.6.2: stack starts healthy and runs the migrations; a local source mounted read-only is added through the REST API and synced by the scheduled task; a PDF and a JPG scan are indexed (no file in `originals/`), the original downloads byte-identical, a document is deleted and the trash emptied; checksums, modification times and permissions of the source folder are unchanged afterwards.
