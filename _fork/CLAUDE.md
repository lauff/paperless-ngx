# Notes for Claude

This is a fork of paperless-ngx with its own goals. **Read [FORK.md](FORK.md) before every change.**

Summary:

- Goal: index documents in the existing folder structure instead of importing them.
- What paperless may do with original files is set per source (Read Only is the default). File operations go only through `src/sources/fileops.py` and the adapters; they never overwrite a file and never change its content. See [FILE_OPERATIONS.md](FILE_OPERATIONS.md). Archive, thumbnails and index are stored separately.
- Keep the REST API compatible (mobile apps, paperless-ai, paperless-gpt).
- Keep changes to upstream code minimal; encapsulate new logic where possible.
- Language: all development artifacts (code, comments, docs, issues, commits, PRs) are in **English**. Only the UI is German (English i18n source strings plus a German translation). Chat with the owner is in German.

The general rules in [AGENTS.md](../AGENTS.md) still apply. PRs go only to this fork (`lauff/paperless-ngx`), never to the upstream project.

## Code layout and upstream changes

- Fork logic lives in its own Django apps: the core `src/sources/` and one app per adapter (`src/sources_local/`, `src/sources_onedrive/` …). Migrations only in those apps.
- Fork settings are prefixed `PAPERLESS_SOURCES_*` and defined in `src/paperless/settings/sources.py`; fallbacks that depend on other settings are resolved in `src/sources/conf.py`.
- Every changed or added line in upstream code is marked with `# FORK(sources): <reason>` (or a trailing `# FORK(sources)` when the reason is obvious). This keeps upstream merges reviewable: `git grep -n "FORK(sources)"` lists every touch point. When an upstream block has to be re-indented (e.g. wrapped in a condition), mark only its start with `# FORK(sources): begin, <reason>` and its end with `# FORK(sources): end` instead of every line.
- The fork is based on upstream **releases**, never on upstream `dev`. Branches: `dev` = integration (PRs go here, upstream releases are merged here first), `main` = fork releases tagged `vX.Y.Z-fork.N`. See [UPSTREAM.md](UPSTREAM.md).
- Fork frontend code lives in `src-ui/src/app/sources/` (standalone components, own service and routes); upstream templates only get small marked hooks. UI strings use explicit IDs `@@sources.*`; German texts are in `src-ui/src/locale/fork/de_DE.json` and compiled with `_fork/tools/fork_i18n.py` into `src-ui/src/locale/fork/messages.de_DE.xlf` (never edit upstream's `messages.*.xlf`). Strings of changes offered to upstream keep Angular's generated IDs and are listed in `de_DE.json` by that numeric ID.
- Fork tests live next to the fork apps (`src/sources/tests/` …) and are registered in `testpaths` in `pyproject.toml`. Fork Playwright tests live in `src-ui/e2e/sources/` (mocked `/api/sources/`).

## Documentation of features

**Every new feature is documented** (owner's rule, 2026-12-25), in the same PR as the code. A PR that adds or changes a feature is not finished without:

1. **A description in the documentation:** what it does, how to use it, settings and limits. It goes into the matching file in `_fork/` (a new file only for a new subject), REST API changes into [API.md](API.md). Changes offered to upstream are described in `docs/`.
2. **A short entry in the overview in the root [README.md](../README.md)**, section "Features added by this fork": one line for users with a link to the description. If a feature is changed or removed, update its entry.

Everything of the fork in `README.md` stays in the one block above the `---`; never edit the upstream text below it. Bug fixes and internal changes need no entry.

## Issues and parallel work

- **Every new requirement gets an issue first** (owner's rule, 2026-12-21): before implementing anything that is not covered by an existing issue (a feature request, a changed behavior, a new setting), open an issue that documents the requirement: problem, expected behavior, acceptance criteria, affected areas and open questions. Link it from the PR (`Closes #…`). Bug fixes found while working on an issue may be fixed in that issue's PR.
- **Approval when in doubt:** if it is not clear that the owner asked for exactly this (scope, design or priority are open), give the issue the label `needs-approval` and do not start it until the owner approves (then remove the label). Requirements the owner stated explicitly may be started right away, but still get their issue.
- Several agents work on this repository at the same time. Before starting an issue, check that it does not already carry the label `in-progress`; if it does, pick another one or coordinate with whoever holds it.
- Add the label `in-progress` to an issue as soon as you start working on it (`gh api -X POST repos/lauff/paperless-ngx/issues/<n>/labels -f "labels[]=in-progress"`). Label only the single issues you are actually working on, never all sub-issues of an epic at once, and never the epic itself.
- Remove the label when the PR that closes the issue is merged, or as soon as the work stops (blocked, handed over, abandoned): `gh api -X DELETE repos/lauff/paperless-ngx/issues/<n>/labels/in-progress`. A PR that only partly covers an issue keeps the label only while someone is still working on the rest.
- The same rule applies in the Windows agent repository (`lauff/paperless-windows-agent`).
- The implementation plan is tracked as issues (epics with sub-issues, milestones, "blocked by" relations). Start only issues whose blockers are closed.
- One PR per issue or small group, against `dev`, with a detailed description and `Closes #…`. Code PRs are merged only when the GitHub checks are green. `dev` itself is not tested after a merge: if code was merged into `dev` since the PR's last green run, merge `dev` into the PR branch and wait for the checks again (see [UPSTREAM.md](UPSTREAM.md#automation)). PRs that only change docs or workflows may be merged after a local check.
