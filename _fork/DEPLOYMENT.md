# Deployment on a server (Docker)

How to run the fork on a (virtual) server with Docker Compose. The example files are in [`_fork/deploy/`](deploy/):

| File                                              | Purpose                                                                      |
| ------------------------------------------------- | ---------------------------------------------------------------------------- |
| [`docker-compose.yml`](deploy/docker-compose.yml) | paperless, PostgreSQL, Valkey (Redis), optional Caddy as HTTPS reverse proxy |
| [`env.example`](deploy/env.example)               | → `.env`: image tag, database password, host name, local source folder       |
| [`fork.env.example`](deploy/fork.env.example)     | → `fork.env`: paperless settings and secrets, sources, OneDrive app          |
| [`Caddyfile`](deploy/Caddyfile)                   | HTTPS with an automatic Let's Encrypt certificate                            |

The general upstream documentation (users, OCR, mail, backups with the document exporter) applies unchanged: [docs.paperless-ngx.com](https://docs.paperless-ngx.com/setup/).

## What is stored where

In index-only mode the originals stay where they are; paperless only keeps derived data. Every kind of data has its own volume, so they can be placed, sized and backed up separately:

| Volume / mount              | Path in the container                    | Contents                                                                                   | Backup                        |
| --------------------------- | ---------------------------------------- | ------------------------------------------------------------------------------------------ | ----------------------------- |
| `pgdata`                    | (database container)                     | Documents, metadata, tags, sources, sync state, encrypted OneDrive refresh tokens          | **yes**                       |
| `data`                      | `/usr/src/paperless/data`                | Settings state, local-source snapshots (`sources/local/`), logs                            | **yes**                       |
| `index`                     | `/usr/src/paperless/data/index`          | Full-text index                                                                            | no (`document_index reindex`) |
| `media`                     | `/usr/src/paperless/media`               | Archive PDFs (OCR result), thumbnails, documents uploaded to paperless (not from a source) | **yes**                       |
| `scratch`                   | `/tmp/paperless`                         | Temporary copies of originals during OCR and downloads (`PAPERLESS_SOURCES_TMP_DIR`)       | no                            |
| `./consume`, `./export`     | `/usr/src/paperless/consume`, `…/export` | Upstream consume folder and document exporter target                                       | as upstream                   |
| local sources (bind, `:ro`) | `/sources/…`                             | Your folders. Mounted **read-only**; paperless never writes there                          | your own backup               |
| `fork.env`                  | –                                        | `PAPERLESS_SECRET_KEY`, `PAPERLESS_SOURCES_SECRET_KEY`, OneDrive client secret             | **yes, kept private**         |

Size `media` for roughly the size of your documents again (archive PDFs) plus thumbnails; `scratch` needs room for the largest few files being processed at the same time. Documents uploaded to paperless (app, scanner, web) whose target is a source wait in `media` as ordinary originals (the outbox) until they are uploaded into the source once; then the copy in `media` is removed (epic #12).

Without `PAPERLESS_SOURCES_SECRET_KEY` the refresh tokens are encrypted with `PAPERLESS_SECRET_KEY`. Losing the key means every OneDrive account has to sign in again; nothing else is lost.

## 1. Prepare the server

- Docker Engine with the Compose plugin.
- A DNS name pointing to the server (A/AAAA record), ports 80 and 443 reachable from the internet. HTTPS is needed for the Microsoft sign-in redirect and for OneDrive webhooks. Without a public name, paperless also works behind a VPN with your own certificate; OneDrive then finds changes by polling only.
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

- `.env`: `POSTGRES_PASSWORD`, `PAPERLESS_HOST`, `LOCAL_SOURCE_DIR`, `PAPERLESS_TAG`.
- `fork.env`: both secret keys, `PAPERLESS_URL=https://<PAPERLESS_HOST>`, time zone, OCR languages, `USERMAP_UID`/`USERMAP_GID`.
- More local folders: add one read-only bind mount per folder under `webserver.volumes`, e.g. `- /mnt/nas/scans:/sources/scans:ro`. The path inside the container (`/sources/scans`) is what you enter as folder when adding the source in Paperless.
- OneDrive and SharePoint: register the Entra app as described in [GRAPH.md](GRAPH.md) (redirect URI `https://<PAPERLESS_HOST>/api/sources/oauth/callback/`) and fill in `PAPERLESS_SOURCES_ONEDRIVE_*`. Keep `PAPERLESS_SOURCES_ONEDRIVE_WEBHOOK_URL` only if the server is reachable from the internet.

## 4. Start

```bash
docker compose --profile proxy up -d    # with Caddy; without the profile, port 8000 is published on 127.0.0.1 only
docker compose exec webserver python3 manage.py createsuperuser
docker compose logs -f webserver        # first start runs the migrations
```

With your own reverse proxy (nginx, Traefik …) drop `--profile proxy`, proxy `https://<PAPERLESS_HOST>` to `127.0.0.1:8000`, allow large request bodies and pass WebSocket upgrades (`/ws/`), as described in the upstream docs.

## 5. Add sources and check

1. Log in as admin, open **Sources** in the sidebar (German UI: "Quellen") and add a source: a local folder with the container path (`/sources/local`), or OneDrive/SharePoint via "Connect …".
2. The first sync starts right away; `Sources` shows its state. Further syncs run every `PAPERLESS_SOURCES_SYNC_CRON` (default every 5 minutes) and, with webhooks, right after a change in OneDrive.
3. Check the result: the documents appear in the document list; `docker compose exec webserver find /usr/src/paperless/media/documents/originals -type f` lists nothing for indexed documents; the files in the sources are unchanged.

## Updates

```bash
# set the new PAPERLESS_TAG in .env
docker compose pull
docker compose --profile proxy up -d
```

Migrations run on start. Back up first (below). Downgrades are not supported once new migrations ran.

## Backup

Back up the database (`docker compose exec db pg_dump -U paperless paperless > paperless.sql`), the `data` and `media` volumes and `fork.env`, or use upstream's document exporter (`document_exporter ../export`). The index and the scratch volume are rebuilt on demand. Originals in the sources are not part of a paperless backup; back them up where they live.

## Troubleshooting

- **Web server restarts with "Address family not supported by protocol"**: the host has no IPv6. Add `PAPERLESS_BIND_ADDR=0.0.0.0` to `fork.env`.
- **Local source shows errors / no documents**: the folder is not readable by `USERMAP_UID`, or the path entered in Paperless is the host path instead of the container path.
- **OneDrive account "sign in again"**: the refresh token expired or the secret key changed; use "Sign in again" on the sources page.
- **Webhook subscriptions fail**: `PAPERLESS_SOURCES_ONEDRIVE_WEBHOOK_URL` must be a public `https` URL with a valid certificate; check `docker compose logs webserver | grep -i subscription`.

## Tested

The example was tested on a fresh Docker host (Docker 29, no IPv6) with an image of the fork's backend on top of upstream 3.6.2: stack starts healthy and runs the migrations; a local source mounted read-only is added through the REST API and synced by the scheduled task; a PDF and a JPG scan are indexed (no file in `originals/`), the original downloads byte-identical, a document is deleted and the trash emptied; checksums, modification times and permissions of the source folder are unchanged afterwards.
