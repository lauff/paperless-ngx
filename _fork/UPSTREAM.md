# Pulling in upstream updates

This fork follows `paperless-ngx/paperless-ngx`, branch `dev`. Fork logic lives in its own apps (`src/sources*/`) and docs (`_fork/`); upstream files are touched only at a few places, each marked with `FORK(sources)` and listed [below](#upstream-touch-points). That keeps merges small and reviewable.

## Process

1. **Fetch upstream**

   ```bash
   git remote add upstream https://github.com/paperless-ngx/paperless-ngx.git   # once
   git fetch upstream dev
   git log --oneline dev..upstream/dev        # what is new
   ```

2. **Merge on a sync branch** (never rebase `dev`, never force-push):

   ```bash
   git checkout -b upstream-sync/$(date +%Y-%m-%d) origin/dev
   git merge --no-ff upstream/dev -m "Merge upstream paperless-ngx dev ($(git rev-parse --short upstream/dev))"
   ```

3. **Resolve conflicts.** Conflicts can only occur in the files listed under [touch points](#upstream-touch-points). Keep upstream's version and re-apply the fork's marked line(s). Typical cases:
   - `INSTALLED_APPS` / imports in `src/paperless/settings/__init__.py`: keep both.
   - `testpaths` in `pyproject.toml`: keep upstream's list, re-add the three `src/sources*/tests/` lines.
   - `uv.lock`: take upstream's (`git checkout --theirs uv.lock`), then `uv lock` if `pyproject.toml` differs.
   - Workflows: keep upstream's file and re-add the `github.repository_owner == 'paperless-ngx'` guard.

4. **Check the touch points**

   ```bash
   python3 _fork/tools/fork_changes.py check --upstream upstream/dev
   python3 _fork/tools/fork_changes.py list     # all markers with line numbers
   ```

   It fails if a marker is missing or extra compared to the table, or if a file outside the fork-owned paths differs from upstream without being listed. Update the table when a touch point is added or removed on purpose.

5. **Run the tests**

   ```bash
   uv sync --group dev
   cd src && uv run pytest -m "not live" --no-cov
   ```

   Also check that no migration is missing (`uv run python manage.py makemigrations --check --dry-run`) and that fork migrations still apply: `src/sources/migrations/0001_initial.py` depends only on `documents.0001_initial`, so upstream migration additions and squashes do not conflict.

6. **Open a PR** from the sync branch to `dev` titled "Merge upstream paperless-ngx dev (<short sha>)", listing notable upstream changes and resolved conflicts. Merge it with a merge commit (no squash), so upstream history stays intact and the next merge base is correct.

## Automation

- **Fork CI** (`.github/workflows/fork-ci.yml`): on every push/PR, checks the touch points against upstream `dev` and runs the sources test suites. Upstream's own workflows (backend tests, lint, docs …) keep running too.
- **Monthly test merge** (`.github/workflows/fork-upstream-check.yml`, 1st of the month, or manually): merges upstream `dev` without pushing and opens an issue "Upstream merge needs attention" on conflicts or a failed touch-point check.
- Upstream bots and release jobs that need upstream secrets or would act on fork PRs (issue/PR bots incl. anti-slop auto-close, project labeling, translation string generation, releases) are guarded with `github.repository_owner == 'paperless-ngx'` and therefore skipped in the fork. Crowdin, tag cleanup and repo maintenance already have this guard upstream.

## Upstream touch points

Fork-owned paths (not upstream changes): `_fork/`, `src/sources/`, `src/sources_local/`, `src/sources_onedrive/`, `src/paperless/settings/sources.py`, `.github/workflows/fork-*`, `CLAUDE.md`.

Every other difference to upstream is listed here with its number of `FORK(sources)` markers. `_fork/tools/fork_changes.py check` keeps this table honest.

<!-- fork-changes:start -->

| File                                      | Markers | Why                                                                                                           |
| ----------------------------------------- | ------- | ------------------------------------------------------------------------------------------------------------- |
| `src/paperless/settings/__init__.py`      | 4       | Import fork settings; `sources` and `sources_local` in `INSTALLED_APPS`; sync entry in `CELERY_BEAT_SCHEDULE` |
| `src/paperless/urls.py`                   | 1       | Mount `/api/sources/`                                                                                         |
| `pyproject.toml`                          | 3       | Fork test folders in `testpaths`                                                                              |
| `.github/workflows/ci-release.yml`        | 1       | Skip releases in the fork                                                                                     |
| `.github/workflows/ci-docs.yml`           | 1       | Skip GitHub Pages setup (not configured in the fork)                                                          |
| `.github/workflows/issue-bot.yml`         | 1       | Skip upstream issue bot                                                                                       |
| `.github/workflows/pr-bot.yml`            | 2       | Skip anti-slop auto-close and PR bot                                                                          |
| `.github/workflows/project-actions.yml`   | 1       | Skip release-drafter labeling                                                                                 |
| `.github/workflows/translate-strings.yml` | 1       | Skip translation string commits                                                                               |

<!-- fork-changes:end -->
