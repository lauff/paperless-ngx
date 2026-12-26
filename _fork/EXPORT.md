# Export and import with indexed documents

Upstream's `document_exporter` and `document_importer` work for collections
that contain indexed documents. Code: `src/sources/export.py`, called from
the two commands (marked `# FORK(sources)`).

## What is exported

| Data                                                         | In the export                                                                                                    |
| ------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| Documents, metadata, notes, archive PDFs, thumbnails         | As upstream                                                                                                      |
| Originals of upstream documents                              | As upstream                                                                                                      |
| Originals of indexed documents                               | **Not exported** by default; the manifest keeps the reference. With `--include-external-originals`: fetched once |
| Source accounts                                              | Yes, **without credentials**                                                                                     |
| Owner and permissions of accounts and drives                 | Yes, including whether they are confirmed and inherited                                                          |
| Drives, path rules, ignored files, photo check exemptions    | Yes. Drives from an export made before the modes existed become Read Only                                        |
| Rules of storage paths, automatic or fixed documents         | Yes                                                                                                              |
| Storage locations of storage paths                           | Yes                                                                                                              |
| Document locations (drive, external ID, path, hashes, state) | Yes, also those of trashed documents                                                                             |
| Files of deleted documents (where they went)                 | Yes                                                                                                              |
| Sync state                                                   | Yes, **without cursor**                                                                                          |
| Windows agent PCs and their shared folders                   | Yes, PCs **without device tokens**; pairing codes are not exported                                               |

A document record of an indexed document carries `"__external_original__":
false` instead of `__exported_file_name__`. With
`--include-external-originals` the exporter reads the original from the
preferred present location (falling back to the next one, like downloads do)
and stores it under the usual name; the record then has
`"__external_original__": true` and `__exported_file_name__`.

- A file is only exported if its SHA-256 matches the document. If the file
  changed in the source since the last sync, or no location is reachable, the
  document is exported as a reference and listed in a warning.
- Older versions of an indexed document have no original any more (the
  source only holds the newest content); they are always references.
- A repeated export into the same directory keeps an identical file from the
  previous run instead of downloading it again.
- `--data-only` never reads a source.
- The export only reads from sources: nothing is written, moved, renamed or
  deleted there.

## Import

- References are restored as they were: the documents stay indexed in their
  sources (no stored original, `filename` empty).
- Accounts that had credentials are imported with the status "sign-in
  required"; the importer lists them at the end. Sign in again in the
  sources settings, then syncing resumes. Local folders need no sign-in.
- Windows PCs are imported without their device tokens and show as
  "pairing revoked". Pair each PC again (same agent installation): it gets
  its folders, sources and documents back.
- Without a cursor the first sync after an import is a full listing. It
  reconciles the restored locations with the current state of each source
  (new, changed and deleted files) without downloading files whose content
  is already known.
- Originals included with `--include-external-originals` are ignored by
  default. `--store-external-originals` stores them as the documents' own
  originals in `MEDIA_ROOT` instead, e.g. when a source is gone for good. Such
  a document is then read from `MEDIA_ROOT` and keeps its locations.
- A local folder is restored with its path on the old machine. If the folder
  is mounted elsewhere on the new machine, change the drive's path before the
  first sync.

- Exports from before every file had its own document (#188) can still be
  imported. Documents that stand for several files are split afterwards, see
  [Splitting existing documents](INDEXING.md#splitting-existing-documents).

An export that contains indexed documents can only be imported by this fork:
upstream's importer requires an original for every document.
