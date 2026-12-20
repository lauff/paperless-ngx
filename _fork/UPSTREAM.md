# Pulling in upstream updates

This fork follows the **releases** of `paperless-ngx/paperless-ngx` (tags `vX.Y.Z`; upstream `main` always points to the latest release). Upstream `dev` is never merged: it may contain unfinished features and migrations that change again before a release. Fork logic lives in its own apps (`src/sources*/`) and docs (`_fork/`); upstream files are touched only at a few places, each marked with `FORK(sources)` and listed [below](#upstream-touch-points). That keeps merges small and reviewable.

## Branches and releases

| Branch / tag    | Purpose                                                                                                                                                  |
| --------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `dev`           | Integration branch (default). All fork work is merged here via PRs; upstream releases are merged here first, so they are tested together with fork code. |
| `main`          | Fork releases only. Updated from `dev` from time to time with a merge commit; always a tested state.                                                     |
| `vX.Y.Z-fork.N` | Fork release tag on `main`, e.g. `v3.6.2-fork.1` = N-th fork release on top of upstream v3.6.2. Pushing the tag builds the Docker image.                 |

Current upstream base: **v3.6.2** (`dev` was rebuilt on top of it on 2026-12-20; upstream `dev` commits merged earlier were dropped).

### Making a fork release

```bash
git fetch origin
git checkout -B main origin/main
git merge --no-ff origin/dev -m "Release v3.6.2-fork.N"
git tag -a v3.6.2-fork.N -m "Fork release v3.6.2-fork.N"
git push origin main v3.6.2-fork.N
```

The tag push starts `.github/workflows/fork-docker-image.yml`, which pushes `ghcr.io/lauff/paperless-ngx:v3.6.2-fork.N` and `:latest`. The workflow can also be started manually (Actions → "Fork Docker image" → Run workflow) for any branch or tag, e.g. to test `dev`; manual runs never move `:latest`.

## Process

1. **Fetch the latest release**

   ```bash
   git remote add upstream https://github.com/paperless-ngx/paperless-ngx.git   # once
   git fetch --tags upstream main
   RELEASE=$(git tag --list 'v*' | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -n 1)
   git log --oneline origin/dev..$RELEASE     # what is new
   ```

   Read the [release notes](https://github.com/paperless-ngx/paperless-ngx/releases), especially breaking changes and API version bumps (the REST API must stay compatible for mobile apps and AI tools).

2. **Merge on a sync branch** (never rebase `dev`, never force-push):

   ```bash
   git checkout -b upstream-sync/$RELEASE origin/dev     # releases go into dev first, never directly into main
   git merge --no-ff $RELEASE -m "Merge upstream paperless-ngx $RELEASE"
   ```

3. **Resolve conflicts.** Conflicts can only occur in the files listed under [touch points](#upstream-touch-points). Keep upstream's version and re-apply the fork's marked line(s). Typical cases:
   - `INSTALLED_APPS` / imports in `src/paperless/settings/__init__.py`: keep both.
   - `testpaths` in `pyproject.toml`: keep upstream's list, re-add the three `src/sources*/tests/` lines.
   - `uv.lock`: take upstream's (`git checkout --theirs uv.lock`), then `uv lock` if `pyproject.toml` differs.
   - Workflows: keep upstream's file and re-add the `github.repository_owner == 'paperless-ngx'` guard.

4. **Check the touch points**

   ```bash
   python3 _fork/tools/fork_changes.py check --upstream $RELEASE
   python3 _fork/tools/fork_changes.py list     # all markers with line numbers
   ```

   It fails if a marker is missing or extra compared to the table, or if a file outside the fork-owned paths differs from upstream without being listed. Update the table when a touch point is added or removed on purpose.

5. **Run the tests**

   ```bash
   uv sync --group dev
   cd src && uv run pytest -m "not live" --no-cov
   ```

   Also check that no migration is missing (`uv run python manage.py makemigrations --check --dry-run`) and that fork migrations still apply: `src/sources/migrations/0001_initial.py` depends only on `documents.0001_initial`, so upstream migration additions and squashes do not conflict.

6. **Open a PR** from the sync branch to `dev` titled "Merge upstream paperless-ngx vX.Y.Z", listing notable upstream changes and resolved conflicts. Merge it with a merge commit (no squash), so upstream history stays intact and the next merge base is correct. The new upstream version reaches `main` with the next fork release (`v<new upstream version>-fork.1`).

Bug fixes that cannot wait for the next release may be cherry-picked from upstream as an exception (one PR per fix, mention the upstream PR). Never merge upstream `dev`.

## Automation

- **Fork CI** (`.github/workflows/fork-ci.yml`): on every push/PR, checks the touch points against upstream `main` (latest release) and runs the sources test suites. Upstream's own workflows (backend tests, lint, docs …) keep running too.
- **Weekly release check** (`.github/workflows/fork-upstream-check.yml`, Mondays, or manually): if a newer upstream release exists than `dev` contains, it test-merges the release without pushing and opens an issue "Merge upstream release vX.Y.Z" with conflicting files and the touch-point check result.
- **Docker image** (`.github/workflows/fork-docker-image.yml`): on a fork release tag `vX.Y.Z-fork.N` (pushes `:<tag>`, `:latest`, `:sha-<short>`, linux/amd64) or manually for any branch/tag and platform (pushes `:<input tag>`, `:sha-<short>`).
- Upstream bots and release jobs that need upstream secrets or would act on fork PRs (issue/PR bots incl. anti-slop auto-close, project labeling, translation string generation, releases) are guarded with `github.repository_owner == 'paperless-ngx'` and therefore skipped in the fork. Crowdin, tag cleanup and repo maintenance already have this guard upstream.

## Upstream touch points

Fork-owned paths (not upstream changes): `_fork/`, `src/sources/`, `src/sources_local/`, `src/sources_onedrive/`, `src/paperless/settings/sources.py`, `src-ui/src/app/sources/`, `src-ui/src/locale/fork/`, `.github/workflows/fork-*`, `CLAUDE.md`.

Every other difference to upstream is listed here with its number of `FORK(sources)` markers. `_fork/tools/fork_changes.py check` keeps this table honest.

<!-- fork-changes:start -->

| File                                                                       | Markers | Why                                                                                                                                                                             |
| -------------------------------------------------------------------------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `src/paperless/settings/__init__.py`                                       | 6       | Import fork settings; `sources`, `sources_local` and `sources_onedrive` in `INSTALLED_APPS`; sync entry in `CELERY_BEAT_SCHEDULE`; OpenAPI enum names in `SPECTACULAR_SETTINGS` |
| `src/paperless/urls.py`                                                    | 1       | Mount `/api/sources/`                                                                                                                                                           |
| `pyproject.toml`                                                           | 3       | Fork test folders in `testpaths`                                                                                                                                                |
| `.github/workflows/ci-release.yml`                                         | 1       | Skip releases in the fork                                                                                                                                                       |
| `.github/workflows/ci-docs.yml`                                            | 1       | Skip GitHub Pages setup (not configured in the fork)                                                                                                                            |
| `README.md`                                                                | 1       | Fork preface at the top                                                                                                                                                         |
| `src/documents/consumer.py`                                                | 7       | Index-only: do not store the original (begin/end block), create the `DocumentLocation`, duplicates become locations                                                             |
| `src/documents/data_models.py`                                             | 2       | `ConsumableDocument.source_location` for index-only consumption                                                                                                                 |
| `src/documents/tasks.py`                                                   | 4       | Validate index-only requests, skip barcode splitting and collation                                                                                                              |
| `src/documents/signals/handlers.py`                                        | 2       | Do not move a (non-existent) original to `EMPTY_TRASH_DIR` for indexed documents                                                                                                |
| `.github/workflows/issue-bot.yml`                                          | 1       | Skip upstream issue bot                                                                                                                                                         |
| `.github/workflows/pr-bot.yml`                                             | 2       | Skip anti-slop auto-close and PR bot                                                                                                                                            |
| `.github/workflows/project-actions.yml`                                    | 1       | Skip release-drafter labeling                                                                                                                                                   |
| `.github/workflows/translate-strings.yml`                                  | 1       | Skip translation string commits                                                                                                                                                 |
| `src-ui/src/app/app-routing.module.ts`                                     | 2       | Route `/sources` (import + spread of `SOURCES_ROUTES`)                                                                                                                          |
| `src-ui/src/app/components/app-frame/app-frame.component.html`             | 2       | Sidebar entry "Sources" for admins (begin/end comments)                                                                                                                         |
| `src-ui/src/app/components/document-detail/document-detail.component.ts`   | 2       | Import the embedded locations component                                                                                                                                         |
| `src-ui/src/app/components/document-detail/document-detail.component.html` | 1       | Embed `pngx-sources-document-locations` in the details tab                                                                                                                      |
| `src-ui/angular.json`                                                      | 0       | Load the fork's German strings (`src/locale/fork/messages.de_DE.xlf`) next to upstream's for `de-DE`; JSON has no comments                                                      |

<!-- fork-changes:end -->
