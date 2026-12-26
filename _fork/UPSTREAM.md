# Pulling in upstream updates

This fork follows the **releases** of `paperless-ngx/paperless-ngx` (tags `vX.Y.Z`; upstream `main` always points to the latest release). Upstream `dev` is never merged: it may contain unfinished features and migrations that change again before a release. Fork logic lives in its own apps (`src/sources*/`) and docs (`_fork/`); upstream files are touched only at a few places, each marked with `FORK(sources)` and listed [below](#upstream-touch-points). That keeps merges small and reviewable.

## Branches and releases

| Branch / tag    | Purpose                                                                                                                                                  |
| --------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `dev`           | Integration branch (default). All fork work is merged here via PRs; upstream releases are merged here first, so they are tested together with fork code. |
| `main`          | Fork releases only. Updated from `dev` from time to time with a merge commit; every tag is a tested state.                                               |
| `vX.Y.Z-fork.N` | Fork release tag on `main`, e.g. `v3.6.2-fork.1` = N-th fork release on top of upstream v3.6.2. Pushing the tag builds the Docker image.                 |

Current upstream base: **v3.6.3** (merged on 2026-12-23; `dev` was rebuilt on top of v3.6.2 on 2026-12-20, upstream `dev` commits merged earlier were dropped).

### Making a fork release

Releases are published by `.github/workflows/fork-release.yml` from the version file [`_fork/RELEASE`](RELEASE) on `main`. Only the owner commissions a release; a merge into `main` without a new version releases nothing and runs no tests.

```bash
git fetch origin
git checkout -B main origin/main
git merge --no-ff origin/dev -m "Release v3.6.3-fork.N"
echo v3.6.3-fork.N > _fork/RELEASE
# optional: write _fork/release-notes/v3.6.3-fork.N.md
git add _fork/ && git commit --amend --no-edit   # part of the release merge
git push origin main
```

The workflow checks the format (`vX.Y.Z-fork.N`) and runs all tests once on the pushed commit: backend, live, frontend, lint and touch points, without path filters. `dev` itself has no test runs, so this is the first complete run of the merged state; it takes about 10-15 minutes. Only if everything is green, the workflow creates the tag and a GitHub pre-release with generated notes. Hand-written notes for the owner (steps before the update, settings to keep, what is not yet tested) go into `_fork/release-notes/<tag>.md`, committed with the release merge; the workflow puts them above the generated notes. Claude sessions cannot edit a release afterwards. Then it calls `fork-docker-image.yml`, which pushes `ghcr.io/lauff/paperless-ngx:v3.6.3-fork.N`, `:latest` and `:sha-<short>`. If the tag already exists, the workflow stops without running or changing anything: an existing tag is never moved or overwritten. The version file only ever changes on `main`; `dev` keeps whatever value it had, so merging `dev` into `main` never touches it.

**If the tests are red,** nothing is published and `main` holds an untagged commit. For a flaky test or a runner problem, use "Re-run failed jobs" on that run: the release continues where it stopped. For a real failure, fix it in `dev` with a PR and merge `dev` into `main` again. `_fork/RELEASE` keeps the version, because its tag does not exist yet, and the push starts the release again. Never push the fix directly to `main`.

**Complete test run without a release:** Actions → "Fork release" → Run workflow → branch `dev`. Manual runs only test, they never publish.

**By hand (fallback, untested):** a tag pushed or created in the GitHub UI (Releases → Draft a new release → tag `v3.6.3-fork.N`, target `main`) still builds the image through the tag trigger of `fork-docker-image.yml`, without waiting for tests. In that case also set `_fork/RELEASE` to that tag with the next release merge. The workflow then finds the tag and does nothing.

**Version in the UI:** the image workflow writes the build into `src-ui/src/app/sources/fork-build.ts` before it builds the image, so the sidebar shows the release tag (`v3.6.3-fork.N`) without a second place to maintain. Manually started builds show the upstream version plus the build (`v3.6.3 #dev-<short sha>`), local builds only the upstream version. The REST API (`X-Version`, `version`, `pngx_version`) and the update check keep the upstream version from `src/paperless/version.py`, because clients parse it.

The image workflow can also be started manually (Actions → "Fork Docker image" → Run workflow) for any branch or tag, e.g. to test `dev`; manual runs never move `:latest`.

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
   - `testpaths` in `pyproject.toml`: keep upstream's list, re-add the `src/sources*/tests/` lines.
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

   If the REST API changed, `src/sources/tests/test_api_compat.py` fails until the OpenAPI baseline matches the new release. Regenerate it and review the diff (upstream's own API changes, see [API.md](API.md#compatibility-with-upstream-clients)):

   ```bash
   uv run python _fork/tools/upstream_openapi.py $RELEASE
   git diff --stat _fork/openapi/upstream.json
   ```

   Also check that no migration is missing (`uv run python manage.py makemigrations --check --dry-run`) and that fork migrations still apply: `src/sources/migrations/0001_initial.py` depends only on `documents.0001_initial`, so upstream migration additions and squashes do not conflict.

6. **Open a PR** from the sync branch to `dev` titled "Merge upstream paperless-ngx vX.Y.Z", listing notable upstream changes and resolved conflicts. Merge it with a merge commit (no squash), so upstream history stays intact and the next merge base is correct. The new upstream version reaches `main` with the next fork release (`v<new upstream version>-fork.1`).

Bug fixes that cannot wait for the next release may be cherry-picked from upstream as an exception (one PR per fix, mention the upstream PR). Never merge upstream `dev`.

## Automation

- **Fork CI** (`.github/workflows/fork-ci.yml`): on every PR and before a release, checks the touch points against upstream `main` (latest release). The fork's tests run in upstream's backend job (they are in `testpaths`).
- **What runs when:** every change is tested once on its PR, and the merged state once completely before a release.
  - Pull request: all tests, limited by the path filters below.
  - Push to `dev`: no tests. Only code scanning (Static Analysis, CodeQL; GitHub runners, about 2 minutes), because GitHub compares the alerts of PRs with it.
  - Push to `main`: the complete run in the [release workflow](#making-a-fork-release) if the version is new, otherwise nothing. Code scanning and the documentation build are not repeated there.
- **Before merging a PR:** its run tested the merge with `dev` as it was at that time. If code was merged into `dev` since the PR's last green run, merge `dev` into the PR branch and wait for the checks again. Documentation-only changes in `dev` do not count. Otherwise two PRs that are green on their own can break `dev` together (duplicate migration numbers, missing registrations), and nobody notices before the next PR or release.
- **CI load in the fork:** runners are the bottleneck, so the fork trims upstream CI further: backend tests on one Python version (the Docker image's), no upstream Docker builds on PRs. Upstream's path filters stay, so a docs-only PR runs no backend or frontend tests.
- **CI runners:** the backend test job (the longest job) runs on the owner's self-hosted runner (labels `self-hosted`, `paperless-ngx`; ephemeral Docker container without Docker access). Only pushes and pull requests from this repository use it; pull requests from other repositories always run on GitHub. The runner has no Docker, so the job skips the service containers and the `live` tests there; `.github/workflows/fork-live-tests.yml` runs those on a GitHub runner. All other jobs stay on GitHub, because one runner would run them one after another. **Path filters:** backend, frontend, documentation, static analysis, CodeQL and the upstream Docker build have path filters in their `on:` triggers (for pull requests, and for code scanning also on pushes to `dev`), so a documentation-only change (e.g. `_fork/*.md`) starts only Lint and Fork CI. The `changes` jobs inside those workflows stay as upstream has them. No branch protection requires these checks; if required checks are added later, a skipped workflow leaves them pending, so they would need an always-running gate job. **Fallback** when the server is down: set the repository variable `CI_RUNNER` to `github` (Settings → Secrets and variables → Actions → Variables); then the backend job runs on GitHub with the live tests as upstream, and the live-test workflow is skipped. Delete the variable to switch back. Jobs already queued for the self-hosted runner have to be cancelled and re-run. On the self-hosted runner pytest uses at most 3 workers per run (several memory-limited runners share one server); the repository variable `CI_PYTEST_WORKERS` changes that.
- **Weekly release check** (`.github/workflows/fork-upstream-check.yml`, Mondays, or manually): if a newer upstream release exists than `dev` contains, it test-merges the release without pushing and opens an issue "Merge upstream release vX.Y.Z" with conflicting files and the touch-point check result.
- **Fork release** (`.github/workflows/fork-release.yml`): on a push to `main` with a version in `_fork/RELEASE` that has no tag yet, runs all tests, then creates the tag and a pre-release (never over an existing tag) and calls the Docker image workflow. Manual runs only test.
- **Docker image** (`.github/workflows/fork-docker-image.yml`): on a fork release tag pushed by hand, when called by the release workflow `vX.Y.Z-fork.N` (pushes `:<tag>`, `:latest`, `:sha-<short>`, linux/amd64) or manually for any branch/tag and platform (pushes `:<input tag>`, `:sha-<short>`).
- Upstream bots and release jobs that need upstream secrets or would act on fork PRs (issue/PR bots incl. anti-slop auto-close, project labeling, translation string generation, releases) are guarded with `github.repository_owner == 'paperless-ngx'` and therefore skipped in the fork. Crowdin, tag cleanup and repo maintenance already have this guard upstream.

## Upstream touch points

Fork-owned paths (not upstream changes): `_fork/`, `src/sources/`, `src/sources_local/`, `src/sources_onedrive/`, `src/sources_windows_agent/`, `src/paperless/settings/sources.py`, `src-ui/src/app/sources/`, `src-ui/src/locale/fork/`, `src-ui/e2e/sources/`, `.github/workflows/fork-*`, the s6 services `docker/rootfs/etc/s6-overlay/s6-rc.d/svc-sources-*` (plus their `user/contents.d/svc-sources-*` entries), `CLAUDE.md`.

Every other difference to upstream is listed here with its number of `FORK(sources)` markers. `_fork/tools/fork_changes.py check` keeps this table honest. Rows are kept unpadded (`prettier-ignore`), so parallel PRs that add rows do not conflict on every line.

<!-- fork-changes:start -->
<!-- prettier-ignore-start -->

| File | Markers | Why |
| --- | --- | --- |
| `src/paperless/settings/__init__.py` | 8 | Import fork settings; `sources`, `sources_local`, `sources_onedrive` and `sources_windows_agent` in `INSTALLED_APPS`; sync entry in `CELERY_BEAT_SCHEDULE`; OpenAPI enum names in `SPECTACULAR_SETTINGS`; `SourceUnavailableMiddleware` (503 for share links) |
| `src/paperless/urls.py` | 3 | Mount `/api/sources/`; Windows agent WebSocket route `/ws/sources/agent/` |
| `pyproject.toml` | 4 | Fork test folders in `testpaths` |
| `.github/workflows/ci-release.yml` | 1 | Skip releases in the fork |
| `.github/workflows/ci-docs.yml` | 5 | Skip GitHub Pages setup and deployment (not configured in the fork); no push runs; start only for documentation changes |
| `.github/workflows/ci-backend.yml` | 12 | No push runs, called by `fork-release.yml` instead; start only for backend changes; temporary uv cache on the self-hosted runner when its cache volume is not writable; test only the Docker image's Python version; tests on the self-hosted runner without containers and live tests (fallback `vars.CI_RUNNER`, worker cap `vars.CI_PYTEST_WORKERS`), with the system packages GitHub runners have preinstalled; job timeout of 45 minutes |
| `.github/workflows/ci-docker.yml` | 5 | Skip upstream image builds (fork images: `fork-docker-image.yml`); start only when the workflow itself changes |
| `.github/workflows/ci-frontend.yml` | 3 | No push runs, called by `fork-release.yml` instead; start only for frontend changes |
| `.github/workflows/ci-lint.yml` | 1 | No push runs, called by `fork-release.yml` instead |
| `.github/workflows/ci-static-analysis.yml` | 5 | Push runs only on `dev`; skip documentation-only changes |
| `.github/workflows/codeql-analysis.yml` | 5 | Push runs only on `dev`; skip documentation-only changes |
| `README.md` | 1 | Fork preface and feature overview at the top, one block above the unchanged upstream text |
| `src/documents/consumer.py` | 23 | Index-only: do not store the original (begin/end block), create the `DocumentLocation`, no check for duplicates because every file in a source is a document of its own (#188), a generic detected type of an indexed file falls back to its extension; safety net: never delete an input file inside a source folder; tag triggers start after the document is stored (`collects_tag_changes`, #207); a date in front of the file name comes before the date of the parser (`date_of_new_file`, #212); documents made from others keep automatic or fixed (`apply_copied_mode`, #214) |
| `src/paperless/parsers/tesseract.py` | 4 | CMYK images are parsed from a temporary RGB copy (`sources.cmyk`), OCRmyPDF rejects them (#158) |
| `src/documents/data_models.py` | 7 | `ConsumableDocument.source_location` for index-only consumption; whether the copied storage path was automatic (`storage_path_automatic`, #214) |
| `src/documents/tasks.py` | 16 | Validate index-only requests, skip barcode splitting and collation; reprocess reads the original via `local_original`; tag triggers: parent tags of a moved tag, AI suggestions continue the chain (#207) |
| `src/documents/bulk_edit.py` | 11 | Deleting documents also deletes their files if the source allows it (`deletes_files`, #194); tag triggers: report tags that are written directly (`record_added`, `record_removal`, #207) |
| `src/documents/bulk_operations.py` | 2 | Tag triggers start after the whole bulk edit (`collects_tag_changes`, #207) |
| `src/documents/views.py` | 27 | Deleting a document also deletes its file if the source allows it (`deletes_files`, #194); metadata, email and download/preview read originals of indexed documents from their source (`local_original`, `open_original`, `original_size`, `Content-Length`); page/file operations on indexed documents are rejected (`reject_file_operations`); changes to storage paths that lead into a source need access to it (`check_path_change`, #187); OCR zone replacement and "Remove all whitespace" (#162); tag triggers start after an edit (`collects_tag_changes`, #207); date suggestions include the file name, also of indexed documents (`suggested_dates`, #212) |
| `src/documents/bulk_download.py` | 4 | Bulk download reads originals via `local_original` |
| `src/documents/management/commands/document_thumbnails.py` | 5 | Thumbnail regeneration reads originals via `local_original`, releases them per document |
| `src/documents/workflows/actions.py` | 9 | Email and webhook actions attach the original of indexed documents; the trash action also deletes the file if the source allows it (`deletes_files`, #194); emails of tag triggers attach the original (#207) |
| `src/paperless_testing/migrations.py` | 2 | Test infrastructure: migration tests recreate the `ApplicationConfiguration` singleton after their flush, so later tests on the same worker find it (#145) |
| `src/documents/zone_ocr.py` | 8 | Zone OCR falls back to the original of indexed documents; OCR zone replacement and "Remove all whitespace" (#162) |
| `src/documents/sanity_checker.py` | 4 | Check the source locations of indexed documents instead of a stored original; location/trash consistency |
| `src/documents/signals/handlers.py` | 21 | Do not move a (non-existent) original to `EMPTY_TRASH_DIR` for indexed documents; never move or delete a file inside a source folder (safety net); task list entries of indexed files show the name of the original (#185); tag triggers: `run_workflows` collects tag changes, report tags removed by the retagger, chain of AI suggestions (#207); storage paths are assigned by their rules (`set_storage_path`, #214) |
| `src/documents/file_handling.py` | 3 | Safety net: never create or remove directories inside a source folder |
| `src/documents/file_moves.py` | 13 | Every change of a document may change the target of its file in a source (#191); safety net: this code never moves files from or into a source folder; the scope also collects changed documents and checks the rules of the storage paths before it moves files (#214) |
| `.github/workflows/issue-bot.yml` | 1 | Skip upstream issue bot |
| `.github/workflows/pr-bot.yml` | 2 | Skip anti-slop auto-close and PR bot |
| `.github/workflows/project-actions.yml` | 1 | Skip release-drafter labeling |
| `.github/workflows/translate-strings.yml` | 1 | Skip translation string commits |
| `src-ui/src/app/app-routing.module.ts` | 2 | Route `/sources` (import + spread of `SOURCES_ROUTES`) |
| `src-ui/src/app/components/app-frame/app-frame.component.html` | 2 | Sidebar entry "Sources" for admins and owners of a source (begin/end comments) |
| `src-ui/src/app/components/app-frame/app-frame.component.ts` | 4 | Sidebar shows the fork version (import, `versionString`); who gets the "Sources" entry (import, service) |
| `src-ui/src/app/components/document-detail/document-detail.component.ts` | 7 | Import the embedded locations component; source state service (import, inject); delete dialog notes what happens to the original in the source; state of the storage path (import, component, #214) |
| `src-ui/src/app/components/document-detail/document-detail.component.html` | 6 | Embed `pngx-sources-document-locations` in the details tab; disable PDF editor and remove password for indexed documents (two begin/end blocks); state of the storage path (`pngx-sources-document-storage-path`, #214) |
| `src-ui/angular.json` | 0 | Load the fork's German strings (`src/locale/fork/messages.de_DE.xlf`) next to upstream's for `de-DE`; JSON has no comments |
| `src-ui/src/app/components/document-list/bulk-editor/bulk-editor.component.ts` | 4 | Selection check service (import, inject); `getSelectionQuery` is not private, because the template opens "Move to storage path" with it (#195); delete dialog notes which files in the sources are deleted as well (#194) |
| `src-ui/src/app/components/document-list/bulk-editor/bulk-editor.component.spec.ts` | 2 | Test: the delete dialog asks about files in the sources (#194) |
| `src-ui/src/app/components/document-list/bulk-editor/bulk-editor.component.html` | 3 | Check the selection when the actions menu opens; disable rotate, merge and merge as versions for indexed documents, offer "Move to storage path" and "Date created from file name" (begin/end block); "Assign storage paths automatically" (#214); "Ignore files" (#216) |
| `src/documents/filters.py` | 2 | Source filters on `/api/documents/` (`SourceDocumentFilterSet` as base class, #142) |
| `src/documents/serialisers.py` | 27 | Saved views accept the fork's source filter rule types (`add_source_rule_types`, no model change); OCR zone replacement and "Remove all whitespace" (#162); workflow triggers accept a source and a source path (`sources.workflows`, #206); tag triggers (`TagTriggerFields`, `save_trigger_tags`, #207) |
| `src/documents/matching.py` | 9 | Workflow triggers limited to a source and a source path (`matches_source_filter`, #206); tag triggers (`tag_trigger_matches`, #207); storage paths are suggested by their rules (`match_storage_paths`, #214) |
| `src-ui/src/app/data/workflow-trigger.ts` | 5 | Source and source path of a trigger (#206); types and tags of the tag triggers (#207) |
| `src-ui/src/app/components/common/edit-dialog/workflow-edit-dialog/workflow-edit-dialog.component.ts` | 14 | Source and source path of a trigger (imports, component, form controls, not sent for other trigger types, #206); tag triggers (imports, types, component, form control, #207) |
| `src-ui/src/app/components/common/edit-dialog/workflow-edit-dialog/workflow-edit-dialog.component.html` | 4 | Source and source path of a trigger (`pngx-sources-workflow-trigger-filter`, #206); tag triggers (`pngx-sources-workflow-trigger-tags`, same filters as Document Added, #207) |
| `src-ui/src/app/data/filter-rule-type.ts` | 2 | Append the fork's source filter rule types (`SOURCES_FILTER_RULE_TYPES`) |
| `src-ui/src/app/components/document-list/filter-editor/filter-editor.component.ts` | 6 | Source filter dropdown (imports, component, selection model, rules from/to the model) |
| `src-ui/src/app/components/document-list/filter-editor/filter-editor.component.html` | 1 | Embed `pngx-sources-filter-dropdown` in the filter bar |
| `src/documents/management/commands/document_exporter.py` | 15 | Export the sources tables (without credentials and sync cursors); indexed documents get a reference instead of an original, `--include-external-originals` fetches them (`sources.export`) |
| `src/documents/management/commands/document_importer.py` | 18 | Accept indexed documents without original; `--store-external-originals`; list accounts that must sign in again; adapt data of older versions (`after_import`); importing tags starts no workflow (`ignores_tag_changes`, #207) |
| `docs/usage.md` | 0 | Document the OCR zone replacement and "Remove all whitespace" (#162); no marker, it would show up in the docs source |
| `src-ui/src/app/components/manage/ocr-templates/ocr-template-editor/ocr-template-editor.component.html` | 2 | OCR zone replacement and "Remove all whitespace" (#162) |
| `src-ui/src/app/components/manage/ocr-templates/ocr-template-editor/ocr-template-editor.component.spec.ts` | 2 | Tests: OCR zone replacement and "Remove all whitespace" (#162) |
| `src-ui/src/app/components/manage/ocr-templates/ocr-template-editor/ocr-template-editor.component.ts` | 4 | OCR zone replacement and "Remove all whitespace" (#162) |
| `src-ui/src/app/components/common/edit-dialog/storage-path-edit-dialog/storage-path-edit-dialog.component.html` | 4 | Storage location field (`pngx-sources-storage-location`); rule of the storage path instead of the matching fields (`pngx-sources-storage-path-rule`, #214) |
| `src-ui/src/app/components/common/edit-dialog/storage-path-edit-dialog/storage-path-edit-dialog.component.ts` | 8 | Storage location field (imports, component, form control); save through `LocatedStoragePathService`; rule of the storage path (import, component, form control, #214) |
| `src-ui/src/app/components/manage/document-attributes/management-list/storage-path-list/storage-path-list.component.ts` | 7 | Column with the storage location (import, two begin/end blocks); the rule in the column "Matching" (`getMatching`, #214) |
| `src-ui/src/app/data/ocr-template.ts` | 3 | OCR zone replacement and "Remove all whitespace" (#162) |
| `src/documents/migrations/0032_ocrtemplatezone_validation_replacement_and_more.py` | 1 | Migration for the OCR zone replacement and "Remove all whitespace" (#162); see [below](#changes-offered-to-upstream) if upstream releases another `0032` |
| `src/documents/models.py` | 3 | OCR zone replacement and "Remove all whitespace" (#162) |
| `src/documents/regex.py` | 2 | OCR zone replacement and "Remove all whitespace" (#162) |
| `src/documents/tests/test_api_ocr_templates.py` | 4 | Tests: OCR zone replacement and "Remove all whitespace" (#162) |
| `src/documents/tests/test_management_exporter.py` | 1 | Tests: independent of the tests that ran before |
| `src/paperless/tests/settings/test_db_cache.py` | 2 | Tests: unload the read cache afterwards |
| `src/documents/tests/test_regex.py` | 3 | Tests: OCR zone replacement and "Remove all whitespace" (#162) |
| `src/documents/tests/test_zone_ocr.py` | 7 | Tests: OCR zone replacement and "Remove all whitespace" (#162); checking the storage path rules is one more callback (#214) |
| `src/documents/workflows/ai.py` | 2 | A storage path set by an AI action is fixed (#214) |
| `src/documents/workflows/mutations.py` | 2 | A storage path set by a workflow is fixed (#214) |
| `src/documents/tests/test_management_retagger.py` | 3 | Tests: the retagger skips fixed documents, the order of the rules decides (#214) |
| `src-ui/src/app/components/manage/document-attributes/document-attributes.component.html` | 1 | Button for the order of the storage paths (#214) |
| `src-ui/src/app/components/manage/document-attributes/document-attributes.component.ts` | 2 | Button for the order of the storage paths (import, component, #214) |

<!-- prettier-ignore-end -->
<!-- fork-changes:end -->

## Changes offered to upstream

Some fork features are generic and written so that upstream can take them: one self-contained commit without fork code, followed by a separate commit with the fork's parts (markers, German texts, this table).

| Change                                                  | Clean commit                                                                   | When upstream releases it                                                                                                                                       |
| ------------------------------------------------------- | ------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| OCR zone replacement and "Remove all whitespace" (#162) | "Enhancement: regex replacement and whitespace removal for OCR template zones" | Take upstream's version of every file marked with `#162`, delete the numeric IDs from `src-ui/src/locale/fork/de_DE.json` and rebuild it, remove the rows above |

The change adds a migration to the `documents` app (`0032_ocrtemplatezone_validation_replacement_and_more`). Installations of the fork have applied it, so never rename or renumber it:

- Upstream releases the change under the same migration name: keep upstream's file, nothing else to do.
- Upstream releases a different `0032`: keep both and add a merge migration (`manage.py makemigrations --merge documents`).
- Upstream releases the change under another name: keep the fork's migration and turn the duplicate operations of upstream's into `SeparateDatabaseAndState` (state only) in the merge PR.
