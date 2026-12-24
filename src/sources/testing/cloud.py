"""An in-memory source for tests of file operations (``sources.fileops``).

:class:`CloudAdapter` works with real ``SourceDrive`` rows. ``Cloud`` bundles
such a row with its backend and drives the queue like the Celery tasks would:
nothing happens in the background, every step is started by the test.
"""

from __future__ import annotations

import hashlib
import posixpath
from contextlib import contextmanager
from typing import TYPE_CHECKING
from typing import Any

from documents import bulk_edit
from documents.models import Document
from documents.models import StoragePath
from documents.models import Tag
from documents.tasks import consume_file
from documents.tasks import empty_trash
from paperless_testing.factories import DocumentFactory
from sources import conf
from sources import deletion
from sources import fileops
from sources import targets
from sources import tasks
from sources.adapters import Removal
from sources.consumer import LocationSpec
from sources.exceptions import RestoreByHand
from sources.locations import store_location
from sources.models import DeletedFile
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import StoragePathTarget
from sources.sync import SyncResult
from sources.sync import SyncRunner
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from pathlib import Path

    import pytest

    from sources.adapters import RemovedFile
    from sources.adapters import SourceAdapter
    from sources.adapters import SourceItem

BACKENDS: dict[int, DummyBackend] = {}


class CloudAdapter(DummyAdapter):
    """The dummy adapter for ``SourceDrive`` rows, with places to interfere."""

    type_key = "cloud-test"
    display_name = "Cloud (tests)"
    #: Called as ``hook(step, item)`` before and after each writing operation;
    #: steps: ``before-move``, ``after-move``, ``before-upload`` ...
    hook: Callable[[str, Any], None] | None = None
    #: ``False`` simulates a drive or share that does not accept uploads.
    allow_upload = True
    #: Whether files can move to another source of this type in one step.
    direct = False
    #: Only the user can restore files (OneDrive for Business).
    by_hand = False

    @property
    def backend(self) -> DummyBackend:
        return BACKENDS.setdefault(self.drive.pk, DummyBackend())

    def can_upload(self) -> bool:
        return super().can_upload() and type(self).allow_upload

    def _step(self, step: str, item: Any) -> None:
        if type(self).hook is not None:
            type(self).hook(step, item)

    def upload(self, folder: str, name: str, file: Path) -> SourceItem:
        self._step("before-upload", None)
        item = super().upload(folder, name, file)
        self._step("after-upload", item)
        return item

    def move(self, item: SourceItem, folder: str, name: str) -> SourceItem:
        self._step("before-move", item)
        moved = super().move(item, folder, name)
        self._step("after-move", moved)
        return moved

    def move_directly(
        self,
        item: SourceItem,
        target: SourceAdapter,
        folder: str,
        name: str,
    ) -> SourceItem | None:
        if not type(self).direct:
            return None
        self._step("before-direct", item)
        file = self._unchanged(item)
        moved = DummyAdapter.upload(target, folder, name, self._content_of(file))
        self.backend.delete(file.path)
        self._step("after-direct", moved)
        return moved

    def _content_of(self, file: Any) -> Path:
        path = conf.tmp_dir() / "direct"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(file.content)
        return path

    @contextmanager
    def fetch(self, item: SourceItem) -> Iterator[Path]:
        self._step("before-fetch", item)
        with super().fetch(item) as path:
            yield path

    def delete(
        self,
        item: SourceItem,
        *,
        reason: Removal = Removal.MOVED,
    ) -> RemovedFile:
        self._step("before-delete", item)
        removed = super().delete(item, reason=reason)
        self._step("after-delete", item)
        return removed

    def restore(self, removed: RemovedFile, folder: str, name: str) -> SourceItem:
        self._step("before-restore", removed)
        if type(self).by_hand:
            raise RestoreByHand(removed.external_id)
        item = super().restore(removed, folder, name)
        self._step("after-restore", item)
        return item

    def discard_upload(self, item: SourceItem) -> None:
        self._step("before-discard", item)
        super().discard_upload(item)
        self._step("after-discard", item)


def isolate_queue(
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
    state_dir: Path,
) -> None:
    """No background tasks, no waiting, and locks of its own: tests run in
    parallel, and all have a source with ID 1."""
    settings.SOURCES_ENABLED = True
    settings.SOURCES_UPLOAD_DEFAULT_PATH = ""
    monkeypatch.setattr(conf, "state_dir", lambda: state_dir)
    monkeypatch.setattr(fileops, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(fileops, "request_dispatch", lambda: None)
    monkeypatch.setattr(tasks.run_file_operations, "apply_async", lambda **kwargs: None)
    monkeypatch.setattr(consume_file, "apply_async", lambda **kwargs: None)
    monkeypatch.setattr(tasks.update_index, "delay", lambda *args: None)
    monkeypatch.setattr(tasks.trash_document, "delay", lambda *args: None)
    monkeypatch.setattr(tasks.sync_drive, "delay", lambda *args: None)


class Crash(BaseException):
    """The worker was killed: nothing after this point runs."""


def crash_at(step: str) -> Callable[[str, Any], None]:
    def hook(current: str, item: Any) -> None:
        if current == step:
            raise Crash(step)

    return hook


class Cloud:
    """A source, its files and the queue of file operations."""

    def __init__(
        self,
        capture: Callable[..., Any],
        name: str = "Business",
        *,
        mode: str = SourceDrive.Mode.MOVE_RENAME,
        drive: SourceDrive | None = None,
    ) -> None:
        """``drive``: an existing one, also of another adapter."""
        self.capture = capture
        if drive is not None:
            self.drive = drive
            return
        account, _ = SourceAccount.objects.get_or_create(
            adapter_type=CloudAdapter.type_key,
            name="Cloud",
        )
        self.drive = SourceDrive.objects.create(
            account=account,
            external_id=name,
            name=name,
            short_name=name.lower(),
            mode=mode,
        )

    @property
    def backend(self) -> DummyBackend:
        return BACKENDS.setdefault(self.drive.pk, DummyBackend())

    @property
    def paths(self) -> list[str]:
        return sorted(f.path for f in self.backend.files.values())

    def set_mode(self, mode: str) -> None:
        SourceDrive.objects.filter(pk=self.drive.pk).update(mode=mode)
        self.drive.refresh_from_db()

    def storage_path(self, path: str, location: str = "source") -> StoragePath:
        storage_path = StoragePath.objects.create(name=path, path=path)
        StoragePathTarget.objects.create(
            storage_path=storage_path,
            location=location,
            drive=self.drive if location == "source" else None,
        )
        return storage_path

    def indexed(
        self,
        path: str,
        content: bytes = b"content",
        *,
        baseline: bool = True,
        **kwargs: Any,
    ) -> Document:
        """A file and its document, as if indexed some time ago."""
        external_id = self.backend.create(path, content)
        item = self.backend.item(self.backend.files[external_id])
        kwargs.setdefault("title", posixpath.splitext(item.name)[0])
        kwargs.setdefault("mime_type", "application/pdf")
        with self.capture(execute=True):
            document = DocumentFactory(
                filename=None,
                checksum=hashlib.sha256(content).hexdigest(),
                **kwargs,
            )
            store_location(
                document,
                LocationSpec(
                    drive_id=self.drive.pk,
                    path=item.path,
                    external_id=external_id,
                    etag=item.etag,
                    ctag=item.ctag,
                    size=item.size,
                    modified=item.modified,
                    sha256=item.sha256,
                ),
            )
        if baseline:
            fileops.record_baselines()
        return document

    def stored(self, path: Path, content: bytes = b"content", **kwargs) -> Document:
        """An upload whose original is stored by paperless (in ``path``)."""
        kwargs.setdefault("mime_type", "application/pdf")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        document = DocumentFactory(
            filename=path.name,
            checksum=hashlib.sha256(content).hexdigest(),
            **kwargs,
        )
        with self.capture(execute=True):
            fileops.register_upload(document)
        return document

    def change(self, document: Document, **values: Any) -> None:
        """Edit a document like the API does (including all signals)."""
        document.refresh_from_db()
        with self.capture(execute=True):
            for name, value in values.items():
                setattr(document, name, value)
            document.save()

    def remove_tag(self, document: Document, tag: Tag) -> None:
        with self.capture(execute=True):
            document.tags.remove(tag)

    def work(self, *, raise_errors: bool = True) -> None:
        """Run everything that is due now, like the workers would."""
        with self.capture(execute=True):
            fileops.dispatch()
        for drive_id in sorted(
            {
                *fileops._due().values_list("drive_id", flat=True),
                *deletion.due().values_list("drive_id", flat=True),
            },
        ):
            with self.capture(execute=True):
                try:
                    fileops.run_drive(drive_id)
                except Exception:
                    if raise_errors:
                        raise

    def wake_up(self) -> None:
        """The pause before the next attempt is over."""
        FileOperation.global_objects.update(not_before=None)
        DeletedFile.objects.update(not_before=None)

    def sync(self) -> SyncResult:
        with self.capture(execute=True):
            return SyncRunner(self.drive).run(raise_errors=True)

    def operation(self, document: Document) -> FileOperation:
        return FileOperation.global_objects.get(document_id=document.pk)

    def deleted_file(self, document: Document) -> DeletedFile | None:
        return DeletedFile.objects.filter(document_id=document.pk).first()

    def delete(self, *documents: Document) -> None:
        """Delete documents like a user (they go to the trash)."""
        with self.capture(execute=True):
            bulk_edit.delete([document.pk for document in documents])

    def restore(self, document: Document) -> None:
        with self.capture(execute=True):
            Document.deleted_objects.get(pk=document.pk).restore(strict=False)

    def empty_trash(self, *documents: Document) -> None:
        with self.capture(execute=True):
            empty_trash([document.pk for document in documents])

    def location(self, document: Document) -> DocumentLocation:
        return DocumentLocation.global_objects.get(document_id=document.pk)

    def title(self, document: Document) -> str:
        return targets.title_name(document.title)
