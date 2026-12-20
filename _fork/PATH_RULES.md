# Path rules: include and exclude

Every source (a OneDrive, a SharePoint library, a local folder …) has a list of **include** and **exclude** rules that decide which files are indexed. They are entered when the source is added and can be changed later. Implementation: [`src/sources/pathrules.py`](../src/sources/pathrules.py); background: [ARCHITECTURE.md](ARCHITECTURE.md#path-rules-include-and-exclude).

## Evaluation

1. A file is a **candidate** if it matches at least one include rule. Without include rules, every file is a candidate.
2. A candidate is **dropped** if it matches any exclude rule. **Exclude always wins**, the order of rules does not matter.
3. Afterwards the file type filter and the list of individually ignored files apply (sync, #33).

Rules are evaluated on the path from the source's metadata, before anything is downloaded.

## Syntax

One glob expression per rule, similar to `.gitignore`:

| Token            | Meaning                                                | Example                          |
| ---------------- | ------------------------------------------------------ | -------------------------------- |
| `*`              | any characters within one path segment                 | `*.pdf`                          |
| `**`             | any characters across segments (any number of folders) | `Finance/**`, `/a/**/b.pdf`      |
| `?`              | exactly one character (not `/`)                        | `scan?.pdf`                      |
| `[abc]`, `[a-z]` | one character from the class                           | `scan[0-9].pdf`                  |
| `[!abc]`         | one character not in the class                         | `scan[!0-9].pdf`                 |
| `{a,b}`          | alternatives, nestable                                 | `*.{jpg,png}`, `*.{jp{e,}g,png}` |
| trailing `/`     | folders only: the folder and everything below it       | `Camera Roll/`                   |

All other characters are literal (spaces, parentheses, `+`, `$`, umlauts …). There is no escape character; a backslash is read as a path separator.

An expression **without** a trailing `/` matches a file of that name _or_ a folder of that name with everything below it: `Archive` matches `/Archive` (a file) and `/x/Archive/file.pdf`.

## Relative and absolute expressions

| Form                      | Example                                                                                                           | Matches                                                                                           |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| Relative (no leading `/`) | `Scans/**`                                                                                                        | at **any depth**: `/Scans/a.pdf`, `/Home/Scans/2024/a.pdf`                                        |
| Absolute (leading `/`)    | `/Documents/Finance/**`                                                                                           | anchored at the **source root**: `/Documents/Finance/x.pdf`, not `/Other/Documents/Finance/x.pdf` |
| Native absolute path      | `/mnt/docs/Scans/**` (local), `https://contoso.sharepoint.com/sites/HR/Shared Documents/Policies/**` (SharePoint) | translated to source-root form on save (`/Scans/**`, `/Policies/**`)                              |

The **source root** is the root of the drive, library or selected root folder. Native paths are translated by the source's adapter; a native path outside the source is rejected with an error. `/` alone matches the whole source.

## Case sensitivity

Matching is **case-insensitive** by default (OneDrive and SharePoint are case-insensitive): `*.pdf` matches `SCAN.PDF`. Each source has an option for case-sensitive matching.

## Normalization and validation

Rules are validated and normalized **when they are saved**, not at sync time. Both forms are stored: the user's input (shown in the UI) and the normalized expression (used for matching).

- Leading/trailing whitespace is removed, `\` becomes `/`, `//` and `./` are collapsed.
- `..` is rejected.
- Unbalanced `{`/`}` and unclosed `[` are rejected; `/` inside `[...]` is rejected.
- URLs that the source does not recognize are rejected.

## Examples

| Goal                                       | Rule                                         |
| ------------------------------------------ | -------------------------------------------- |
| Only PDFs                                  | include `*.pdf`                              |
| Scans as images too                        | include `*.{jpg,jpeg,png,tif,tiff}`          |
| Only one folder tree                       | include `/Documents/Finance/**`              |
| No photos from the phone                   | exclude `Camera Roll/`                       |
| No picture folders                         | exclude `Pictures/`, exclude `Bilder/`       |
| No videos anywhere                         | exclude `**/*.{mp4,mov,mkv}`                 |
| No Office lock files                       | exclude `**/~$*`                             |
| No hidden files and folders                | exclude `**/.*`                              |
| Everything in `Scans` except one subfolder | include `Scans/**`, exclude `Scans/Private/` |

## Default rule set

New sources get a suggested set (editable before saving): include PDFs, images (scans) and office/text formats; exclude `Camera Roll/`, `Pictures/`, `Bilder/`, `Eigene Aufnahmen/`, `Videos/`, video and camera RAW formats, Office lock files and hidden files. See `DEFAULT_PATH_RULES` in [`src/sources/services.py`](../src/sources/services.py).

## Performance

All rules of a source are compiled into two regular expressions once per sync run. Matching 100,000 paths against 50 rules takes well under a second (tested).
