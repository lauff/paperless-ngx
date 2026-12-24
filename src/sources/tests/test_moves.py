"""One file, one document: moved files keep their document, copies don't (#188)."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from django.utils import timezone

from documents.models import Document
from documents.models import Note
from documents.models import ShareLink
from documents.models import Tag
from documents.permissions import set_permissions_for_objects
from documents.tasks import empty_trash
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources import backlog
from sources import indexer as indexer_module
from sources import moves
from sources import tasks
from sources.access import discard_borrowed_copy
from sources.consumer import IndexOnlyError
from sources.consumer import LocationSpec
from sources.consumer import attach_location
from sources.locations import store_location
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import PendingItem
from sources.models import SourceDrive
from sources.registry import registry
from sources.sync import SyncRunner
from sources.sync import request_full_resync
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from pytest_django.fixtures import Settings

    from paperless_testing.dirs import PaperlessDirs
    from sources.adapters import SourceItem

pytestmark = pytest.mark.django_db

Status = DocumentLocation.Status


class MovesDummyAdapter(DummyAdapter):
    type_key = "dummy-moves"
    backends: dict[str, DummyBackend] = {}
    fetched: list[str] = []
    #: Whether the source tells the SHA-256 without a download.
    reports_hash = True

    @property
    def backend(self) -> DummyBackend:
        return self.backends[self.drive.external_id]

    def open_stream(self, item: SourceItem):
        type(self).fetched.append(item.path)
        return super().open_stream(item)

    def changes(self, cursor: str | None):
        batch = super().changes(cursor)
        if not self.reports_hash:
            for event in batch.events:
                object.__setattr__(event.item, "sha256", None)
        return batch


class FakeConsumer:
    """Stands in for ``consume_file`` and creates the documents at once."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        #: Called while a file is being processed, before its document exists.
        self.during: Callable[[], None] | None = None

    def __call__(self, input_doc, overrides) -> None:
        from documents.utils import compute_checksum

        spec = input_doc.source_location
        copy = Path(input_doc.original_file)
        checksum = compute_checksum(copy)
        copy.unlink()
        self.paths.append(spec["path"])
        if self.during is not None:
            during, self.during = self.during, None
            during()
        document = Document.objects.create(
            title=overrides.filename,
            checksum=checksum,
            mime_type="application/pdf",
            root_document_id=input_doc.root_document_id,
            owner_id=overrides.owner_id,
        )
        attach_location(document, input_doc)
        moves.consumption_finished(spec["pending"])


class Source:
    """A drive with its fake backend."""

    def __init__(self, **fields) -> None:
        self.drive: SourceDrive = SourceDriveFactory(
            account__adapter_type=MovesDummyAdapter.type_key,
            **fields,
        )
        self.backend = DummyBackend()
        MovesDummyAdapter.backends[self.drive.external_id] = self.backend

    def sync(self, *, full: bool = False) -> dict[str, int]:
        if full:
            request_full_resync(self.drive)
        result = SyncRunner(SourceDrive.objects.get(pk=self.drive.pk)).run(
            raise_errors=True,
        )
        assert result.status == "ok", result.error
        return result.counts

    def document(self, path: str) -> Document:
        return self.location(path).document

    def location(self, path: str) -> DocumentLocation:
        return DocumentLocation.objects.get(
            drive=self.drive,
            path=path,
            status=Status.PRESENT,
        )


@pytest.fixture(autouse=True)
def _env(settings: Settings, paperless_dirs: PaperlessDirs, mocker) -> Iterator[None]:
    settings.SOURCES_ENABLED = True
    settings.SOURCES_TMP_DIR = None
    settings.SOURCES_CONSUME_CONCURRENCY = 2
    MovesDummyAdapter.backends = {}
    MovesDummyAdapter.fetched = []
    MovesDummyAdapter.reports_hash = True
    registry.register(MovesDummyAdapter)
    mocker.patch("sources.tasks.update_index.delay")
    mocker.patch("documents.search.get_backend")
    mocker.patch("documents.bulk_edit.get_backend", create=True)
    yield
    registry.unregister(MovesDummyAdapter.type_key)


@pytest.fixture
def consumer(monkeypatch: pytest.MonkeyPatch) -> FakeConsumer:
    fake = FakeConsumer()
    monkeypatch.setattr(indexer_module, "dispatch_consume", fake)
    return fake


@pytest.fixture
def discarded(mocker) -> list[int]:
    """Documents that are removed for good once the transaction is through."""
    ids: list[int] = []
    mocker.patch("sources.tasks.discard_document.delay", side_effect=ids.append)
    return ids


@pytest.fixture
def old(consumer: FakeConsumer) -> Source:
    return Source(name="Old")


@pytest.fixture
def new(consumer: FakeConsumer) -> Source:
    return Source(name="New")


@pytest.fixture
def document(old: Source, new: Source) -> Document:
    """The document of ``/contract.pdf`` in the old source, with a tag."""
    old.backend.create("/contract.pdf", b"contract")
    old.sync()
    document = old.document("/contract.pdf")
    document.tags.add(Tag.objects.create(name="Contracts"))
    MovesDummyAdapter.fetched.clear()
    return document


def waiting() -> PendingItem:
    return PendingItem.objects.get(status=PendingItem.Status.PENDING)


class TestMoveBetweenSources:
    def test_old_source_synced_first(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        old.backend.delete("/contract.pdf")
        new.backend.create("/2026/contract.pdf", b"contract")
        old.sync()
        assert not Document.objects.exists()

        new.sync()

        assert new.document("/2026/contract.pdf") == document
        assert [tag.name for tag in document.tags.all()] == ["Contracts"]
        assert Document.global_objects.count() == 1
        assert DocumentLocation.global_objects.count() == 1
        assert MovesDummyAdapter.fetched == []  # recognized without a download

    def test_new_source_synced_first(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        """The old file still has a record, but its source says it is gone."""
        old.backend.delete("/contract.pdf")
        new.backend.create("/contract.pdf", b"contract")

        new.sync()
        assert new.document("/contract.pdf") == document
        assert old.sync()["deleted"] == 0
        assert new.document("/contract.pdf") == document
        assert Document.global_objects.count() == 1

    def test_source_without_hash_is_recognized_after_the_download(
        self,
        old: Source,
        new: Source,
        document: Document,
        consumer: FakeConsumer,
        paperless_dirs: PaperlessDirs,
        settings: Settings,
    ) -> None:
        MovesDummyAdapter.reports_hash = False
        old.backend.delete("/contract.pdf")
        new.backend.create("/contract.pdf", b"contract")
        consumer.paths.clear()
        new.sync()
        assert new.document("/contract.pdf") == document
        assert MovesDummyAdapter.fetched == ["/contract.pdf"]
        assert consumer.paths == []
        from sources import conf

        leftovers = [p for p in conf.tmp_dir().rglob("*") if p.is_file()]
        assert leftovers == []

    def test_copy_gets_its_own_document(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        copy = new.document("/contract.pdf")
        assert copy != document
        assert not copy.tags.exists()
        assert old.document("/contract.pdf") == document
        # Nothing changes with later syncs
        old.sync(full=True)
        new.sync(full=True)
        assert old.document("/contract.pdf") == document
        assert new.document("/contract.pdf") == copy

    def test_one_file_takes_over_one_document(
        self,
        old: Source,
        new: Source,
    ) -> None:
        """Two identical files are gone, two new ones are found."""
        old.backend.create("/a.pdf", b"same")
        old.backend.create("/b.pdf", b"same")
        old.sync()
        a, b = old.document("/a.pdf"), old.document("/b.pdf")
        for document in (a, b):
            document.tags.add(Tag.objects.create(name=document.title))
        old.backend.delete("/a.pdf")
        old.backend.delete("/b.pdf")
        new.backend.create("/x/b.pdf", b"same")
        new.backend.create("/x/a.pdf", b"same")
        new.backend.create("/x/c.pdf", b"same")
        old.sync()
        new.sync()
        # The name decides which one is which.
        assert new.document("/x/a.pdf") == a
        assert new.document("/x/b.pdf") == b
        assert new.document("/x/c.pdf") not in (a, b)
        assert Document.global_objects.count() == 3

    def test_document_without_a_source_is_reconnected(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        """The source was removed, its documents were kept."""
        old.drive.delete()
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        assert new.document("/contract.pdf") == document

    def test_document_with_a_stored_original_stays_alone(self, new: Source) -> None:
        """Upload the same file as an existing one: two documents."""
        from hashlib import sha256

        stored = DocumentFactory(
            checksum=sha256(b"contract").hexdigest(),
            filename="0000001.pdf",
        )
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        assert new.document("/contract.pdf") != stored
        assert not stored.source_locations.exists()

    def test_versions_move_along(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        old.backend.modify("/contract.pdf", b"signed contract")
        old.sync()
        version = Document.objects.get(root_document=document)
        old.backend.delete("/contract.pdf")
        new.backend.create("/contract.pdf", b"signed contract")
        old.sync()
        assert not Document.objects.exists()
        new.sync()
        assert new.document("/contract.pdf") == document
        assert Document.objects.get(root_document=document) == version

    def test_older_version_does_not_count(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        old.backend.modify("/contract.pdf", b"signed contract")
        old.sync()
        old.drive.delete()
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        assert new.document("/contract.pdf") != document


class TestTrash:
    def test_trashed_by_the_user_is_not_brought_back_from_elsewhere(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        document.delete()
        old.backend.delete("/contract.pdf")
        old.sync()
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        assert new.document("/contract.pdf") != document
        assert not Document.objects.filter(pk=document.pk).exists()

    def test_still_there_and_trashed_by_the_user(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        document.delete()
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        assert new.document("/contract.pdf") != document
        assert not Document.objects.filter(pk=document.pk).exists()

    def test_back_in_the_same_source(self, old: Source, document: Document) -> None:
        old.backend.delete("/contract.pdf")
        old.sync()
        assert not Document.objects.filter(pk=document.pk).exists()
        old.backend.create("/again.pdf", b"contract")
        old.sync()
        assert old.document("/again.pdf") == document
        assert [tag.name for tag in document.tags.all()] == ["Contracts"]

    def test_permanently_deleted_stays_deleted(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        document.delete()
        empty_trash([document.pk])
        old.sync(full=True)
        assert not Document.global_objects.exists()
        assert IgnoredItem.objects.get().path == "/contract.pdf"


class TestUnreachableSource:
    @pytest.fixture
    def held(self, old: Source, new: Source, document: Document) -> PendingItem:
        old.backend.delete("/contract.pdf")
        old.backend.available = False
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        return waiting()

    def test_file_waits(
        self,
        old: Source,
        new: Source,
        document: Document,
        held: PendingItem,
    ) -> None:
        assert held.waiting_for == old.drive
        assert held.waiting_since is not None
        assert held.not_before > timezone.now()
        assert held.attempts == 0
        assert Document.objects.count() == 1
        progress = backlog.progress(new.drive)
        assert (progress.pending, progress.held) == (1, 1)
        assert progress.held_for == ("Old",)
        # Not looked at again right away
        assert backlog.feed() == 0
        assert waiting().token == held.token

    def test_goes_on_when_the_source_is_back(
        self,
        old: Source,
        new: Source,
        document: Document,
        held: PendingItem,
    ) -> None:
        old.backend.available = True
        old.sync()
        assert new.document("/contract.pdf") == document
        assert Document.global_objects.count() == 1
        assert not PendingItem.objects.exclude(status="done").exists()

    def test_waits_on(self, new: Source, held: PendingItem) -> None:
        PendingItem.objects.update(not_before=timezone.now())
        backlog.feed()
        again = waiting()
        assert again.waiting_since == held.waiting_since
        assert again.not_before > timezone.now()

    def test_not_forever(
        self,
        new: Source,
        document: Document,
        held: PendingItem,
    ) -> None:
        PendingItem.objects.update(
            waiting_since=timezone.now() - moves.MOVE_WINDOW,
            not_before=None,
        )
        backlog.feed()
        assert new.document("/contract.pdf") != document
        assert backlog.progress(new.drive).held == 0

    def test_file_that_vanished_meanwhile(
        self,
        new: Source,
        held: PendingItem,
    ) -> None:
        new.backend.delete("/contract.pdf")
        new.sync()
        assert not PendingItem.objects.exclude(status="done").exists()

    def test_known_gone_file_needs_no_answer(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        old.backend.delete("/contract.pdf")
        old.sync()
        old.backend.available = False
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        assert new.document("/contract.pdf") == document

    def test_waits_without_downloading_twice(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        MovesDummyAdapter.reports_hash = False
        old.backend.available = False
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        assert MovesDummyAdapter.fetched == ["/contract.pdf"]
        PendingItem.objects.update(not_before=None)
        backlog.feed()
        assert MovesDummyAdapter.fetched == ["/contract.pdf"]
        new.sync(full=True)  # reported again without the hash
        assert MovesDummyAdapter.fetched == ["/contract.pdf"]

    def test_answer_of_another_source_is_enough(
        self,
        old: Source,
        new: Source,
        document: Document,
    ) -> None:
        third = Source(name="Third")
        third.backend.create("/other.pdf", b"contract")
        third.sync()
        other = third.document("/other.pdf")
        old.backend.available = False
        third.backend.delete("/other.pdf")
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        assert new.document("/contract.pdf") == other


class TestCopiedFirstDeletedLater:
    """What a move between two drives looks like when a sync comes in between."""

    @pytest.fixture
    def copy(self, old: Source, new: Source, document: Document) -> Document:
        new.backend.create("/contract.pdf", b"contract")
        new.sync()
        copy = new.document("/contract.pdf")
        assert copy != document
        return copy

    def test_old_document_follows(
        self,
        old: Source,
        new: Source,
        document: Document,
        copy: Document,
        discarded: list[int],
        django_capture_on_commit_callbacks,
    ) -> None:
        old.backend.delete("/contract.pdf")
        with django_capture_on_commit_callbacks(execute=True):
            assert old.sync()["moved"] == 1
        assert new.document("/contract.pdf") == document
        assert Document.objects.get() == document
        assert discarded == [copy.pk]
        assert DocumentLocation.global_objects.count() == 1
        # Known from now on
        assert new.sync(full=True)["unchanged"] == 1

    def test_discarded_document_leaves_nothing_behind(
        self,
        old: Source,
        new: Source,
        copy: Document,
    ) -> None:
        old.backend.delete("/contract.pdf")
        old.sync()
        tasks.discard_document(copy.pk)
        assert not Document.global_objects.filter(pk=copy.pk).exists()
        assert not IgnoredItem.objects.exists()
        assert new.sync(full=True)["unchanged"] == 1

    @pytest.mark.parametrize(
        "change",
        [
            lambda doc: Document.objects.filter(pk=doc.pk).update(title="Mine"),
            lambda doc: doc.tags.add(Tag.objects.create(name="Mine")),
            lambda doc: Note.objects.create(document=doc, note="Mine"),
            lambda doc: ShareLink.objects.create(document=doc, slug="mine"),
            lambda doc: Document.objects.create(
                root_document=doc,
                checksum="v",
                mime_type="application/pdf",
            ),
            lambda doc: set_permissions_for_objects(
                {
                    "view": {"users": [UserFactory().pk], "groups": []},
                    "change": {"users": [], "groups": []},
                },
                Document,
                [doc.pk],
            ),
        ],
        ids=["title", "tag", "note", "share link", "version", "permissions"],
    )
    def test_changed_copy_stays(
        self,
        old: Source,
        new: Source,
        document: Document,
        copy: Document,
        change: Callable[[Document], object],
    ) -> None:
        change(copy)
        old.backend.delete("/contract.pdf")
        assert old.sync()["deleted"] == 1
        assert new.document("/contract.pdf") == copy
        assert not Document.objects.filter(pk=document.pk).exists()

    def test_after_the_window_it_is_a_copy(
        self,
        old: Source,
        new: Source,
        copy: Document,
    ) -> None:
        DocumentLocation.objects.filter(document=copy).update(
            created=timezone.now() - moves.MOVE_WINDOW - datetime.timedelta(minutes=1),
        )
        old.backend.delete("/contract.pdf")
        assert old.sync()["deleted"] == 1
        assert new.document("/contract.pdf") == copy

    def test_older_file_is_no_copy(
        self,
        old: Source,
        new: Source,
        document: Document,
        copy: Document,
    ) -> None:
        """The copy is deleted again: the original keeps its document."""
        new.backend.delete("/contract.pdf")
        assert new.sync()["deleted"] == 1
        assert old.document("/contract.pdf") == document
        assert not Document.objects.filter(pk=copy.pk).exists()

    def test_copy_that_is_still_being_processed(
        self,
        old: Source,
        new: Source,
        copy: Document,
    ) -> None:
        """Workflows still run: only consumption_finished() may decide."""
        DocumentLocation.objects.filter(document=copy).update(indexed_state="")
        old.backend.delete("/contract.pdf")
        assert old.sync()["deleted"] == 1

    def test_excluded_file_is_not_moved(
        self,
        old: Source,
        new: Source,
        document: Document,
        copy: Document,
    ) -> None:
        """No longer indexed because of a new rule, but the file is there."""
        from sources.services import add_rule

        add_rule(old.drive, kind="exclude", expression="contract.pdf")
        old.sync(full=True)
        assert new.document("/contract.pdf") == copy
        assert not Document.objects.filter(pk=document.pk).exists()

    def test_trashed_by_the_user(
        self,
        old: Source,
        new: Source,
        document: Document,
        copy: Document,
    ) -> None:
        document.delete()
        old.backend.delete("/contract.pdf")
        old.sync()
        assert new.document("/contract.pdf") == copy

    def test_deleted_while_the_copy_was_processed(
        self,
        old: Source,
        new: Source,
        document: Document,
        consumer: FakeConsumer,
        discarded: list[int],
        django_capture_on_commit_callbacks,
    ) -> None:
        def delete_original() -> None:
            old.backend.delete("/contract.pdf")
            old.sync()

        consumer.during = delete_original
        new.backend.create("/contract.pdf", b"contract")
        with django_capture_on_commit_callbacks(execute=True):
            new.sync()
        assert new.document("/contract.pdf") == document
        assert Document.objects.get() == document
        assert len(discarded) == 1

    def test_same_name_is_preferred(
        self,
        old: Source,
        new: Source,
        document: Document,
        copy: Document,
    ) -> None:
        new.backend.create("/other name.pdf", b"contract")
        new.sync()
        other = new.document("/other name.pdf")
        old.backend.delete("/contract.pdf")
        old.sync()
        assert new.document("/contract.pdf") == document
        assert new.document("/other name.pdf") == other


class TestTakeOver:
    def test_only_once(self) -> None:
        """Two files were found at the same time; the second one comes late."""
        location = DocumentLocationFactory(sha256="s" * 64, status=Status.DELETED)
        drive = SourceDriveFactory()

        def spec(name: str) -> LocationSpec:
            return LocationSpec(drive.pk, f"/{name}", name, sha256="s" * 64)

        first = moves.resolve(spec("a.pdf")).take_over
        second = moves.resolve(spec("b.pdf")).take_over
        assert first is not None
        assert second is not None
        assert moves.take_over(first, spec("a.pdf")) is not None
        assert moves.take_over(second, spec("b.pdf")) is None
        location.refresh_from_db()
        assert location.path == "/a.pdf"
        assert moves.resolve(spec("a.pdf")) == moves.Decision()

    def test_document_deleted_for_good_meanwhile(self) -> None:
        location = DocumentLocationFactory(sha256="s" * 64, status=Status.DELETED)
        spec = LocationSpec(
            SourceDriveFactory().pk,
            "/a.pdf",
            "a",
            sha256="s" * 64,
        )
        candidate = moves.resolve(spec).take_over
        Document.objects.filter(pk=location.document_id).hard_delete()
        assert moves.take_over(candidate, spec) is None

    def test_keeps_data_of_the_document(self) -> None:
        document = DocumentFactory(filename=None, archive_serial_number=7)
        location = DocumentLocationFactory(
            document=document,
            sha256="s" * 64,
            status=Status.DELETED,
            gone_at=timezone.now(),
        )
        document.delete()
        spec = LocationSpec(
            SourceDriveFactory().pk,
            "/a.pdf",
            "a",
            sha256="s" * 64,
        )
        moves.take_over(moves.resolve(spec).take_over, spec)
        document = Document.objects.get(pk=document.pk)
        assert document.archive_serial_number == 7
        assert document.source_locations.get().pk == location.pk


class TestResolve:
    def test_no_hash_no_match(self) -> None:
        DocumentLocationFactory(size=1)
        spec = LocationSpec(SourceDriveFactory().pk, "/a.pdf", "a", size=1)
        assert moves.find_candidates(spec) == []

    def test_source_hash_needs_matching_size(self) -> None:
        location = DocumentLocationFactory(source_hash="QXH=", size=10)
        drive = SourceDriveFactory()

        def found(size: int | None) -> list[int]:
            spec = LocationSpec(
                drive.pk,
                "/a.pdf",
                "a",
                size=size,
                source_hash="QXH=",
            )
            return [c.document.pk for c in moves.find_candidates(spec)]

        assert found(10) == [location.document_id]
        assert found(11) == []
        assert found(None) == []

    def test_limits_the_questions(self, mocker) -> None:
        drive = SourceDriveFactory()
        for _ in range(moves.MAX_CHECKS + 3):
            DocumentLocationFactory(sha256="s" * 64, drive=drive)
        adapter = mocker.patch("sources.models.SourceDrive.get_adapter")
        adapter.return_value.exists.return_value = True
        spec = LocationSpec(SourceDriveFactory().pk, "/a.pdf", "a", sha256="s" * 64)
        assert moves.resolve(spec) == moves.Decision()
        assert adapter.return_value.exists.call_count == moves.MAX_CHECKS

    def test_same_path_first_then_same_name_then_last_gone(self) -> None:
        drive = SourceDriveFactory()
        now = timezone.now()
        common = {"sha256": "s" * 64, "status": Status.DELETED}
        early = DocumentLocationFactory(
            path="/x.pdf",
            gone_at=now - datetime.timedelta(hours=1),
            **common,
        )
        late = DocumentLocationFactory(path="/y.pdf", gone_at=now, **common)
        name = DocumentLocationFactory(path="/b/a.pdf", gone_at=None, **common)
        place = DocumentLocationFactory(path="/a.pdf", drive=drive, **common)
        spec = LocationSpec(drive.pk, "/a.pdf", "new", sha256="s" * 64)
        assert [c.location for c in moves.find_candidates(spec)] == [
            place,
            name,
            late,
            early,
        ]


class TestStoreLocation:
    @pytest.fixture
    def drive(self) -> SourceDrive:
        return SourceDriveFactory()

    def test_creates_location(self, drive: SourceDrive) -> None:
        document = DocumentFactory(filename=None)
        location = store_location(
            document,
            LocationSpec(drive.pk, "/a/b.pdf", "E", size=4, sha256="s" * 64),
        )
        assert location.document == document
        assert location.file_name == "b.pdf"
        assert location.sha256 == "s" * 64
        assert location.status == Status.PRESENT

    def test_known_hash_is_kept(self, drive: SourceDrive) -> None:
        row = DocumentLocationFactory(drive=drive, external_id="E", sha256="s" * 64)
        location = store_location(row.document, LocationSpec(drive.pk, "/n.pdf", "E"))
        assert location.pk == row.pk
        assert (location.path, location.file_name) == ("/n.pdf", "n.pdf")
        assert location.sha256 == "s" * 64

    def test_restores_trashed_document(
        self,
        drive: SourceDrive,
        django_capture_on_commit_callbacks,
    ) -> None:
        row = DocumentLocationFactory(
            drive=drive,
            status=Status.DELETED,
            gone_at=timezone.now(),
        )
        row.document.delete()
        with django_capture_on_commit_callbacks(execute=True):
            store_location(
                Document.global_objects.get(pk=row.document_id),
                LocationSpec(drive.pk, "/x.pdf", "E", location_id=row.pk),
            )
        assert Document.objects.filter(pk=row.document_id).exists()
        assert DocumentLocation.objects.get().gone_at is None
        tasks.update_index.delay.assert_called_once_with([row.document_id])

    def test_belongs_to_the_root_of_a_version(self, drive: SourceDrive) -> None:
        root = DocumentFactory(filename=None)
        version = DocumentFactory(root_document=root, filename=None)
        spec = LocationSpec(drive.pk, "/x.pdf", "E")
        assert store_location(version, spec).document == root


class TestDiscardBorrowedCopy:
    def test_deletes_copy(self, paperless_dirs: PaperlessDirs) -> None:
        copy = paperless_dirs.scratch_dir / "x.pdf"
        copy.write_bytes(b"x")
        discard_borrowed_copy(copy)
        assert not copy.exists()

    def test_refuses_original(self, tmp_path: Path) -> None:
        original = tmp_path / "x.pdf"
        original.write_bytes(b"x")
        with pytest.raises(IndexOnlyError):
            discard_borrowed_copy(original)
        assert original.is_file()
