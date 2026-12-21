"""Rule preview and path test helpers (sources.preview)."""

from __future__ import annotations

from unittest import mock

import pytest

from sources import conf
from sources import preview as preview_module
from sources import services
from sources.adapters import KnownPaths
from sources.exceptions import Throttled
from sources.preview import RuleErrors
from sources.preview import compile_rules
from sources.preview import preview
from sources.preview import test_path as check_path
from sources.registry import registry
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend
from sources.testing.factories import SourceAccountFactory

pytestmark = pytest.mark.django_db


class PreviewAdapter(DummyAdapter):
    type_key = "dummy-preview"
    backend_obj = DummyBackend()

    @property
    def backend(self) -> DummyBackend:
        return type(self).backend_obj


@pytest.fixture(autouse=True)
def _adapter(settings, tmp_path):
    settings.DATA_DIR = tmp_path / "data"
    PreviewAdapter.backend_obj = DummyBackend()
    registry.register(PreviewAdapter)
    yield
    registry.unregister(PreviewAdapter.type_key)


@pytest.fixture
def drive():
    account = SourceAccountFactory(adapter_type=PreviewAdapter.type_key)
    return services.create_drive(
        account,
        external_id="x",
        name="X",
        short_name="x",
        rules=[
            {"kind": "include", "expression": "*.pdf"},
            {"kind": "exclude", "expression": "Old/"},
        ],
    )


def files(*paths: str) -> None:
    for path in paths:
        PreviewAdapter.backend_obj.create(path, path.encode())


class TestCompile:
    def test_stored_rules_keep_model_reference(self, drive) -> None:
        compiled = compile_rules(drive)
        assert [r.source.expression for r in compiled.rules] == ["*.pdf", "Old/"]

    def test_collects_all_errors(self, drive) -> None:
        with pytest.raises(RuleErrors) as exc_info:
            compile_rules(
                drive,
                [
                    {"kind": "include", "expression": ""},
                    {"kind": "include", "expression": "*.pdf"},
                    {"kind": "exclude", "expression": "{x"},
                ],
            )
        assert set(exc_info.value.errors) == {0, 2}
        assert "rule 0" in str(exc_info.value)

    def test_unknown_kind(self, drive) -> None:
        with pytest.raises(RuleErrors):
            compile_rules(drive, [{"kind": "other", "expression": "*"}])

    def test_index_of_unknown_rule(self, drive) -> None:
        assert compile_rules(drive).index_of(None) is None


class TestPreview:
    def test_counts_and_samples(self, drive) -> None:
        files("/a.pdf", "/Old/b.pdf", "/c.txt", "/d/e.PDF")
        result = preview(drive, samples=1)
        assert (result.total, result.included, result.excluded) == (4, 2, 2)
        assert result.not_included == 1
        assert result.rule_counts == [2, 1]
        assert len(result.included_samples) == 1
        assert len(result.excluded_samples) == 1

    def test_limit_marks_truncated(self, drive) -> None:
        files("/a.pdf", "/b.pdf", "/c.pdf")
        result = preview(drive, limit=2)
        assert result.total == 2
        assert result.truncated is True
        result = preview(drive, limit=3)
        assert result.truncated is False

    def test_asks_adapter_for_one_more_than_limit(self, drive) -> None:
        with mock.patch.object(
            PreviewAdapter,
            "list_paths",
            return_value=iter([]),
        ) as list_paths:
            preview(drive, limit=10)
        list_paths.assert_called_once_with(limit=11)

    def test_no_rules_include_everything(self, drive) -> None:
        files("/a.pdf", "/x.bin")
        result = preview(drive, [])
        assert result.included == 2
        assert result.rule_counts == []


class TestListingSource:
    """Where the file list of a preview comes from (large, throttled sources)."""

    def test_adapter_is_interactive_and_closed(self, drive) -> None:
        seen = []
        original = PreviewAdapter.list_paths

        def spy(self, limit=None):
            seen.append(self.interactive)
            return original(self, limit)

        with (
            mock.patch.object(PreviewAdapter, "list_paths", spy),
            mock.patch.object(PreviewAdapter, "close", create=True) as close,
        ):
            preview(drive)
        assert seen == [True]
        close.assert_called_once()

    def test_known_paths_win_over_listing(self, drive) -> None:
        files("/remote.pdf")
        known = KnownPaths(paths=iter(["/a.pdf", "/Old/b.pdf"]), complete=True)
        with (
            mock.patch.object(PreviewAdapter, "known_paths", return_value=known),
            mock.patch.object(PreviewAdapter, "list_paths") as list_paths,
        ):
            result = preview(drive)
        list_paths.assert_not_called()
        assert (result.total, result.included) == (2, 1)
        assert result.partial is False

    def test_incomplete_known_paths_mark_partial(self, drive) -> None:
        known = KnownPaths(paths=iter(["/a.pdf"]), complete=False)
        with mock.patch.object(PreviewAdapter, "known_paths", return_value=known):
            result = preview(drive)
        assert result.partial is True
        assert result.total == 1

    def test_known_paths_get_the_limit(self, drive) -> None:
        with mock.patch.object(
            PreviewAdapter,
            "known_paths",
            return_value=KnownPaths(paths=iter(["/a.pdf", "/b.pdf", "/c.pdf"])),
        ) as known_paths:
            result = preview(drive, limit=2)
        known_paths.assert_called_once_with(limit=3)
        assert result.truncated is True

    def test_slow_listing_is_reused_by_next_preview(
        self,
        drive,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(preview_module, "LISTING_CACHE_MIN_SECONDS", 0.0)
        files("/a.pdf", "/b.pdf")
        assert preview(drive).total == 2
        files("/c.pdf")
        with mock.patch.object(PreviewAdapter, "list_paths") as list_paths:
            result = preview(drive, [{"kind": "include", "expression": "a.pdf"}])
        list_paths.assert_not_called()
        assert (result.total, result.included) == (2, 1)

    def test_fast_listing_is_not_cached(self, drive) -> None:
        files("/a.pdf")
        assert preview(drive).total == 1
        files("/b.pdf")
        assert preview(drive).total == 2

    def test_expired_listing_is_listed_again_and_pruned(
        self,
        drive,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(preview_module, "LISTING_CACHE_MIN_SECONDS", 0.0)
        files("/a.pdf")
        preview(drive)
        assert list((conf.state_dir() / "preview").glob("*.json"))
        monkeypatch.setattr(preview_module, "LISTING_CACHE_TTL", -1)
        files("/b.pdf")
        monkeypatch.setattr(preview_module, "LISTING_CACHE_MIN_SECONDS", 1e9)
        assert preview(drive).total == 2
        assert not list((conf.state_dir() / "preview").glob("*.json"))

    def test_concurrent_listing_of_same_drive_fails_with_throttled(
        self,
        drive,
    ) -> None:
        """Another preview of the same drive holds the listing lock too long."""
        with (
            mock.patch.object(preview_module, "FileLock", return_value=_AlwaysBusy()),
            mock.patch.object(PreviewAdapter, "list_paths") as list_paths,
            pytest.raises(Throttled),
        ):
            preview(drive)
        list_paths.assert_not_called()

    def test_listing_lock_is_per_drive_and_limit(self, drive) -> None:
        other = services.create_drive(
            drive.account,
            external_id="y",
            name="Y",
            short_name="y",
            rules=[],
        )
        keys = {
            preview_module._listing_key(drive, 10),
            preview_module._listing_key(drive, 11),
            preview_module._listing_key(other, 10),
        }
        assert len(keys) == 3

    def test_throttled_source_fails_the_preview(self, drive) -> None:
        with (
            mock.patch.object(
                PreviewAdapter,
                "list_paths",
                side_effect=Throttled(30.0),
            ),
            pytest.raises(Throttled),
        ):
            preview(drive)


class _AlwaysBusy:
    def __enter__(self):
        from filelock import Timeout

        raise Timeout("busy")

    def __exit__(self, *exc) -> None:  # pragma: no cover - never entered
        return None


class TestPathTest:
    def test_decision_and_rule(self, drive) -> None:
        result = check_path(drive, "/Old/a.pdf")
        assert (result.included, result.rule, result.kind) == (False, 1, "exclude")
        assert result.expression == "Old/"

    def test_empty_path(self, drive) -> None:
        with pytest.raises(ValueError, match="Empty"):
            check_path(drive, "  ")

    def test_unknown_adapter_still_evaluates(self) -> None:
        account = SourceAccountFactory(adapter_type="gone")
        orphan = services.create_drive(
            account,
            external_id="y",
            name="Y",
            short_name="y",
            rules=[],
        )
        assert check_path(orphan, "a\\b.pdf").path == "/a/b.pdf"


class TestQueueSync:
    def test_disabled_or_inactive_queues_nothing(self, drive, settings) -> None:
        settings.SOURCES_ENABLED = False
        assert services.queue_sync(drive) is None
        settings.SOURCES_ENABLED = True
        drive.active = False
        assert services.queue_sync(drive) is None

    def test_queues_on_commit(
        self,
        drive,
        settings,
        django_capture_on_commit_callbacks,
    ) -> None:
        settings.SOURCES_ENABLED = True
        with (
            mock.patch("sources.tasks.sync_drive.apply_async") as apply_async,
            django_capture_on_commit_callbacks(execute=True),
        ):
            task_id = services.rules_changed(drive)
        apply_async.assert_called_once_with(args=(drive.pk,), task_id=task_id)

    def test_rules_changed_forces_full_listing(self, drive, settings) -> None:
        from sources.models import SyncState

        settings.SOURCES_ENABLED = False  # nothing queued, cursor still reset
        SyncState.objects.update_or_create(drive=drive, defaults={"cursor": "page-7"})
        assert services.rules_changed(drive) is None
        assert SyncState.objects.get(drive=drive).cursor is None
