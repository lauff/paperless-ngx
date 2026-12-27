<!-- FORK(sources): fork preface and feature overview, the upstream README follows unchanged below -->

> [!IMPORTANT]
> **This is an index-only fork of paperless-ngx. Status: beta, not yet ready for production.** It is running in a beta test; all [releases](https://github.com/lauff/paperless-ngx/releases) so far are pre-releases. Expect bugs and changes, and keep backups.
>
> Upstream paperless-ngx imports documents and takes ownership of the files. This fork instead **indexes documents where they already are** and keeps your existing folder structure:
>
> - **You stay in control of your files.** Sources are read-only by default, and you keep managing the files as before. If you allow it for a source, Paperless stores new documents there and renames or moves files when you change their title or storage path; if you allow that too, deleting a document moves its file to the recycle bin. It never overwrites a file and never changes its content. OCR archive, thumbnails and search index are stored separately.
> - **REST API compatible** with upstream, so mobile apps and AI tools such as paperless-ai and paperless-gpt keep working.
> - Follows upstream **releases**; fork changes are kept small and isolated in their own Django apps.
>
> Available in the beta:
>
> | Source                               | How it is read                                                                                                                                                                                                                                             | Uploads, renaming, moving |
> | ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------- |
> | **Local folders and network shares** | Mounted on the server                                                                                                                                                                                                                                      | optional                  |
> | **OneDrive and SharePoint**          | Online through the Microsoft Graph API (personal and business accounts), without a local copy of the library                                                                                                                                               | optional                  |
> | **Folders on Windows PCs**           | Through the [Windows agent](https://github.com/lauff/paperless-windows-agent), a tray app that connects to Paperless (beta, [installer](https://github.com/lauff/paperless-windows-agent/releases) not code-signed; [setup guide](_fork/WINDOWS_AGENT.md)) | optional                  |
>
> Uploads (mobile app, scan, web) stay in Paperless by default; a storage path can send them to a source: [FILE_OPERATIONS.md](_fork/FILE_OPERATIONS.md).
>
> Install with Docker: [DEPLOYMENT.md](_fork/DEPLOYMENT.md) (image `ghcr.io/lauff/paperless-ngx`); the installation steps further down are for upstream. Goals and architecture: [FORK.md](_fork/FORK.md), [ARCHITECTURE.md](_fork/ARCHITECTURE.md). Bugs and plans: [issues](https://github.com/lauff/paperless-ngx/issues). The fork is not affiliated with the paperless-ngx project; please do not report fork issues upstream.

## Features added by this fork

In addition to the features of upstream paperless-ngx. Only operations that would change the content of a file in a source, such as rotating or splitting, are not available ([details](_fork/INDEXING.md#page-and-file-operations)).

**Sources**

- **Index in place:** documents from local folders, network shares, OneDrive, SharePoint and Windows PCs, without a copy of the originals ([INDEXING.md](_fork/INDEXING.md), [GRAPH.md](_fork/GRAPH.md), [WINDOWS_AGENT.md](_fork/WINDOWS_AGENT.md)).
- **Follows your changes:** new, edited, moved and deleted files are picked up automatically; a moved file keeps its document with all its metadata ([Moved files](_fork/INDEXING.md#moved-files)).
- **Include and exclude rules** per source for paths, patterns and file types ([PATH_RULES.md](_fork/PATH_RULES.md)), and an optional check that keeps photos out ([Photo heuristic](_fork/INDEXING.md#photo-heuristic-optional)).
- **Ignore many files at once** from the document list, without deleting them; their documents can be restored from the trash ([Ignoring files](_fork/INDEXING.md#ignoring-files)).
- **Find photos** among the images that are already indexed, and ignore them after a look at the thumbnails ([Find photos](_fork/INDEXING.md#find-photos)).
- **Robust indexing of large collections:** continues after a restart, shows progress and lists failed files by cause, with retry and ignore ([Backlog](_fork/INDEXING.md#backlog)).
- **Owner and permissions** per source, passed on to its documents ([Owner and permissions](_fork/INDEXING.md#owner-and-permissions)).

**Files**

- **Four modes per source:** Read Only (default), Upload Only, Move-Rename, Move-Rename-Delete ([Mode of a source](_fork/FILE_OPERATIONS.md#mode-of-a-source)).
- **Storage paths for sources:** save uploads to a source, and rename and move files when a document changes, also between sources ([Storage location](_fork/FILE_OPERATIONS.md#storage-location-of-a-storage-path)); sort existing documents on request, with a preview ([Move to storage path](_fork/FILE_OPERATIONS.md#move-to-storage-path)).
- **Rules for storage paths:** assign them always or as learned, for documents that match a filter (text, title, file name, tags, correspondent, date, custom fields …), in an order you choose; a storage path set by hand stays ([STORAGE_PATHS.md](_fork/STORAGE_PATHS.md)).
- **Delete and restore** files together with their documents, using the recycle bin or a trash folder ([Deleting](_fork/FILE_OPERATIONS.md#deleting)).

**Documents**

- **Filter by source and path**, with wildcards, also in saved views ([API.md](_fork/API.md#filter-documents-by-source-and-path)).
- **Workflow triggers for a source or folder:** limit "Consumption Started", "Document Added" and "Document Updated" to sources and to a path in them ([Workflows](_fork/INDEXING.md#workflows)).
- **Workflows on tag changes:** start a workflow when a selected tag is assigned to or removed from a document ([WORKFLOWS.md](_fork/WORKFLOWS.md)).
- **Date from the file name:** a file named `20261226_Invoice.pdf` gets this creation date; existing documents can be corrected on request, with a preview ([Date in the file name](_fork/INDEXING.md#date-in-the-file-name)).
- **OCR templates:** rewrite recognized values with a regular expression, or remove all whitespace ([Zone settings](docs/usage.md#zone-settings)).
- **CMYK images** are supported ([CMYK images](_fork/INDEXING.md#cmyk-images)).

**Operation**

- **Export and import** also work with indexed documents ([EXPORT.md](_fork/EXPORT.md)).
- **REST API for sources**, purely additive ([API.md](_fork/API.md)).

---

[![ci](https://github.com/paperless-ngx/paperless-ngx/workflows/ci/badge.svg)](https://github.com/paperless-ngx/paperless-ngx/actions)
[![Crowdin](https://badges.crowdin.net/paperless-ngx/localized.svg)](https://crowdin.com/project/paperless-ngx)
[![Documentation Status](https://img.shields.io/github/deployments/paperless-ngx/paperless-ngx/github-pages?label=docs)](https://docs.paperless-ngx.com)
[![codecov](https://codecov.io/gh/paperless-ngx/paperless-ngx/branch/main/graph/badge.svg?token=VK6OUPJ3TY)](https://codecov.io/gh/paperless-ngx/paperless-ngx)
[![Chat on Matrix](https://matrix.to/img/matrix-badge.svg)](https://matrix.to/#/%23paperlessngx%3Amatrix.org)
[![demo](https://cronitor.io/badges/ve7ItY/production/W5E_B9jkelG9ZbDiNHUPQEVH3MY.svg)](https://demo.paperless-ngx.com)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://github.com/paperless-ngx/paperless-ngx/blob/main/docs/assets/logo_full_white.png" width="50%">
    <source media="(prefers-color-scheme: light)" srcset="https://github.com/paperless-ngx/paperless-ngx/blob/main/docs/assets/logo_full_black.png" width="50%">
    <img src="https://github.com/paperless-ngx/paperless-ngx/blob/main/docs/assets/logo_full_black.png" width="50%">
  </picture>
</p>

<!-- omit in toc -->

# Paperless-ngx

Paperless-ngx is a document management system that transforms your physical documents into a searchable online archive so you can keep, well, _less paper_.

Paperless-ngx is the official successor to the original [Paperless](https://github.com/the-paperless-project/paperless) & [Paperless-ng](https://github.com/jonaswinkler/paperless-ng) projects and is designed to distribute the responsibility of advancing and supporting the project among a team of people. [Consider joining us!](#community-support)

Thanks to the generous folks at [Fyra Stack](https://fyrastack.com), a demo is available at [demo.paperless-ngx.com](https://demo.paperless-ngx.com) using login `demo` / `demo`. _Note: demo content is reset frequently and confidential information should not be uploaded._

- [Features](#features)
- [Getting started](#getting-started)
- [Contributing](#contributing)
  - [Community Support](#community-support)
  - [Translation](#translation)
  - [Feature Requests](#feature-requests)
  - [Bugs](#bugs)
- [Related Projects](#related-projects)
- [Important Note](#important-note)

<p align="right">Demo hosting provided by:<br/>
  <a href="https://fyrastack.com">
    <img src="docs/assets/sponsors/fyra-stack.svg" alt="" width="28px" align="absmiddle"> Fyra Stack
  </a>
</p>

# Features

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/paperless-ngx/paperless-ngx/main/docs/assets/screenshots/documents-smallcards-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/paperless-ngx/paperless-ngx/main/docs/assets/screenshots/documents-smallcards.png">
  <img src="https://raw.githubusercontent.com/paperless-ngx/paperless-ngx/main/docs/assets/screenshots/documents-smallcards.png">
</picture>

A full list of [features](https://docs.paperless-ngx.com/#features) and [screenshots](https://docs.paperless-ngx.com/#screenshots) are available in the [documentation](https://docs.paperless-ngx.com/).

# Getting started

The easiest way to deploy paperless is `docker compose`. The files in the [`/docker/compose` directory](https://github.com/paperless-ngx/paperless-ngx/tree/main/docker/compose) are configured to pull the image from the GitHub container registry.

If you'd like to jump right in, you can configure a `docker compose` environment with our install script:

```bash
bash -c "$(curl -L https://raw.githubusercontent.com/paperless-ngx/paperless-ngx/main/install-paperless-ngx.sh)"
```

More details and step-by-step guides for alternative installation methods can be found in [the documentation](https://docs.paperless-ngx.com/setup/#installation).

Migrating from Paperless-ng is easy, just drop in the new docker image! See the [documentation on migrating](https://docs.paperless-ngx.com/setup/#migrating-to-paperless-ngx) for more details.

<!-- omit in toc -->

### Documentation

The documentation for Paperless-ngx is available at [https://docs.paperless-ngx.com](https://docs.paperless-ngx.com/).

# Contributing

If you feel like contributing to the project, please do! Bug fixes, enhancements, visual fixes etc. are always welcome. If you want to implement something big: Please start a discussion about that! The [documentation](https://docs.paperless-ngx.com/development/) has some basic information on how to get started.

## Community Support

People interested in continuing the work on paperless-ngx are encouraged to reach out here on github and in the [Matrix Room](https://matrix.to/#/#paperless:matrix.org). If you would like to contribute to the project on an ongoing basis there are multiple [teams](https://github.com/orgs/paperless-ngx/people) (frontend, ci/cd, etc) that could use your help so please reach out!

## Translation

Paperless-ngx is available in many languages that are coordinated on Crowdin. If you want to help out by translating paperless-ngx into your language, please head over to https://crowdin.com/project/paperless-ngx, and thank you! More details can be found in [CONTRIBUTING.md](https://github.com/paperless-ngx/paperless-ngx/blob/main/CONTRIBUTING.md#translating-paperless-ngx).

## Feature Requests

Feature requests can be submitted via [GitHub Discussions](https://github.com/paperless-ngx/paperless-ngx/discussions/categories/feature-requests), you can search for existing ideas, add your own and vote for the ones you care about.

## Bugs

For bugs please [open an issue](https://github.com/paperless-ngx/paperless-ngx/issues) or [start a discussion](https://github.com/paperless-ngx/paperless-ngx/discussions) if you have questions.

# Related Projects

Please see [the wiki](https://github.com/paperless-ngx/paperless-ngx/wiki/Related-Projects) for a user-maintained list of related projects and software that is compatible with Paperless-ngx.

# Important Note

> Document scanners are typically used to scan sensitive documents like your social insurance number, tax records, invoices, etc. **Paperless-ngx should never be run on an untrusted host** because information is stored in clear text without encryption. No guarantees are made regarding security (but we do try!) and you use the app at your own risk.
> **The safest way to run Paperless-ngx is on a local server in your own home with backups in place**.
