# Fork: index-only paperless-ngx

This fork (`lauff/paperless-ngx`) adapts paperless-ngx so that documents are **indexed in an existing folder structure** instead of being imported and moved into paperless' own storage. The structure can always be maintained by hand; if the owner allows it for a source, paperless also renames, moves and deletes files there.

## Goal

Use paperless-ngx with all its core features (OCR, full-text search, tags, correspondents, document types, web UI) and its ecosystem (mobile apps, AI tools), while the original files stay wherever their owner puts them.

## Requirements

1. **The user's structure stays the place of the files.** Originals keep their content and can always be managed manually. What paperless may do with the files is set **per source** ([#187](https://github.com/lauff/paperless-ngx/issues/187), owner's decision of 2026-12-24): Read Only (default), Upload Only, Move-Rename, Move-Rename-Delete. Without such a permission it moves, renames or deletes **nothing**; it never overwrites a file. See [FILE_OPERATIONS.md](FILE_OPERATIONS.md).
2. **Derived data is stored separately.** OCR archive PDFs, thumbnails and the search index live outside the user's structure.
3. **The REST API stays compatible**, so mobile clients and AI tools (e.g. paperless-ai, paperless-gpt) keep working.
4. **Keep upstream changes minimal**, so paperless-ngx updates are easy to pull in. Put new logic into separate modules/settings instead of rewriting existing code.
5. **License:** stays GPL-3.0.

## How upstream handles files (analysis)

- The consumer picks up files from `consume/`, copies/moves them to `media/originals/` and creates an archive PDF and thumbnails.
- The database stores the file path **relative to `MEDIA_ROOT`**.
- When metadata changes (correspondent, title, storage path …) the file is renamed or moved automatically (`FILENAME_FORMAT`, storage paths).
- The sanity checker compares checksums and reports missing or modified files.

## Architecture

Target design, compared options and open points: [ARCHITECTURE.md](ARCHITECTURE.md). Running the fork on a server with Docker: [DEPLOYMENT.md](DEPLOYMENT.md).

## Required changes

- **Index-only consumer:** consuming a file of a source references it where it is; it is not copied, moved or deleted.
- **Replace upstream's renaming/moving** for indexed documents with a queue of file operations that follows the mode of the source.
- **Change tracking:** detect external moves, renames, modifications and deletions and update the index accordingly (update path, reprocess, mark as missing).
- **Archive and thumbnails** in a separate directory outside the user's structure.
- **Sanity checker** adapted to externally managed files (changes are expected, not an error).
- **Merge upstream releases** (`paperless-ngx/paperless-ngx`, tags `vX.Y.Z`; never upstream `dev`). Releases go into `dev` first; `main` only carries fork releases (`vX.Y.Z-fork.N`). Process: [UPSTREAM.md](UPSTREAM.md).

## Rejected alternatives

- **Let paperless rebuild the structure** (storage paths / `FILENAME_FORMAT`): rejected as the only way: files must also stay manageable by hand. Moving by storage path is available per source since #187.
- **Pure search indexers** (sist2, fscrawler, Recoll): rejected because there are no mobile apps, no AI tools and no paperless ecosystem.

## Ideas

- Scheduled tasks (**not** set up yet): monthly upstream check, weekly ecosystem check (paperless-ai, paperless-gpt, mobile clients).
