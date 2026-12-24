"""Real adapters: local folders, OneDrive and SharePoint in every combination (#193)."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest

from documents.models import Document
from paperless_testing.factories import DocumentFactory
from sources import fileops
from sources.consumer import LocationSpec
from sources.locations import store_location
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import PendingItem
from sources.models import SourceDrive
from sources.testing.cloud import Cloud
from sources.testing.cloud import isolate_queue
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_django.fixtures import SettingsWrapper

    from paperless_testing.dirs import PaperlessDirs
    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import FakeGraphDrive
    from sources_onedrive.tests.graph_mock import GraphMock

CONTENT = b"%PDF-1.4 the only content"
PLACES = ["folder", "other folder", "personal", "business", "paperless"]


class Places:
    """Four sources and paperless' own storage."""

    def __init__(
        self,
        capture: Callable[..., Any],
        folder: Path,
        personal: FakeAccount,
        business: FakeAccount,
        originals: Path,
    ) -> None:
        self.capture = capture
        self.originals = originals
        self.fakes = {"personal": personal.drive, "business": business.drive}
        self.folders = {}
        self.drives = {}
        for name in ("folder", "other folder"):
            root = folder / name
            root.mkdir()
            self.folders[name] = root
            self.drives[name] = SourceDriveFactory(
                name=name,
                short_name=name.replace(" ", "-"),
                account=SourceAccountFactory(adapter_type="local"),
                kind=SourceDrive.Kind.LOCAL,
                external_id=str(root),
                mode=SourceDrive.Mode.MOVE_RENAME,
            )
        for name, fake in (("personal", personal), ("business", business)):
            self.drives[name] = self.graph_drive(name, fake)

    @staticmethod
    def graph_drive(name: str, fake: FakeAccount) -> SourceDrive:
        account = SourceAccountFactory(adapter_type="onedrive", username=fake.upn)
        account.credentials = {
            "refresh_token": fake.refresh_token,
            "token_tenant": "common",
            "scope": "Files.ReadWrite.All",
        }
        account.save()
        return SourceDriveFactory(
            name=name,
            short_name=name,
            account=account,
            kind=SourceDrive.Kind.ONEDRIVE,
            external_id=fake.drive.id,
            mode=SourceDrive.Mode.MOVE_RENAME,
        )

    def cloud(self, place: str) -> Cloud:
        drive = self.drives["folder" if place == "paperless" else place]
        return Cloud(self.capture, drive=drive)

    def files(self) -> dict[tuple[str, str], bytes]:
        """Every file that exists anywhere, also hidden ones."""
        found = {
            (name, path): content
            for name, fake in self.fakes.items()
            for path, content in fake.files().items()
        }
        for name, root in (*self.folders.items(), ("paperless", self.originals)):
            for path in root.rglob("*"):
                if path.is_file():
                    found[name, f"/{path.relative_to(root)}"] = path.read_bytes()
        return found

    def document(self, place: str) -> Document:
        """A document whose file is ``/In/a.pdf``."""
        checksum = hashlib.sha256(CONTENT).hexdigest()
        values = {
            "title": "a",
            "mime_type": "application/pdf",
            "checksum": checksum,
        }
        if place == "paperless":
            path = self.originals / "In" / "a.pdf"
            path.parent.mkdir()
            path.write_bytes(CONTENT)
            return DocumentFactory(filename="In/a.pdf", **values)
        drive = self.drives[place]
        if place in self.fakes:
            self.fakes[place].create("/In/a.pdf", CONTENT)
        else:
            path = self.folders[place] / "In" / "a.pdf"
            path.parent.mkdir()
            path.write_bytes(CONTENT)
            os.utime(path, (1_700_000_000, 1_700_000_000))
        item = drive.get_adapter().stat_path("/In/a.pdf")
        with self.capture(execute=True):
            document = DocumentFactory(filename=None, **values)
            store_location(
                document,
                LocationSpec(
                    drive_id=drive.pk,
                    path=item.path,
                    external_id=item.external_id,
                    etag=item.etag or "",
                    ctag=item.ctag or "",
                    size=item.size,
                    source_hash=item.source_hash or "",
                    modified=item.modified,
                    sha256=checksum,
                ),
            )
        fileops.record_baselines()
        return document

    def sync(self) -> None:
        for name in self.drives:
            self.cloud(name).sync()


@pytest.fixture
def places(
    db: None,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    paperless_dirs: PaperlessDirs,
    graph_httpx: GraphMock,
    graph_account: FakeAccount,
    graph_business_account: FakeAccount,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> Places:
    settings.SOURCES_TMP_DIR = tmp_path / "sources-tmp"
    isolate_queue(settings, monkeypatch, tmp_path / "state")
    return Places(
        django_capture_on_commit_callbacks,
        tmp_path,
        graph_account,
        graph_business_account,
        paperless_dirs.originals_dir,
    )


@pytest.mark.parametrize("target", PLACES)
@pytest.mark.parametrize("origin", PLACES)
def test_every_combination(places: Places, origin: str, target: str) -> None:
    document = places.document(origin)
    places.sync()
    cloud = places.cloud(target)
    location = "paperless" if target == "paperless" else "source"
    cloud.change(document, storage_path=cloud.storage_path("New/{{ title }}", location))
    cloud.work()
    assert places.files() == {(target, "/New/a.pdf"): CONTENT}
    if (origin, target) != ("paperless", "paperless"):
        operation = FileOperation.objects.get()
        assert (operation.status, operation.error) == ("done", "")
    # The syncs have nothing to add
    places.sync()
    places.sync()
    assert not PendingItem.objects.exists()
    assert Document.global_objects.get() == document
    document.refresh_from_db()
    if target == "paperless":
        assert document.filename == "New/a.pdf"
        assert not DocumentLocation.global_objects.exists()
    else:
        assert not document.filename
        current = DocumentLocation.objects.get()
        assert current.drive == places.drives[target]
        assert (current.path, current.status) == ("/New/a.pdf", "present")
        # and the file can be moved again right away
        cloud.change(document, title="b")
        cloud.work()
        assert places.files() == {(target, "/New/b.pdf"): CONTENT}


def test_local_file_keeps_its_date(places: Places) -> None:
    document = places.document("folder")
    for target in ("other folder", "paperless"):
        cloud = places.cloud(target)
        location = "paperless" if target == "paperless" else "source"
        cloud.change(document, storage_path=cloud.storage_path(f"X/{target}", location))
        cloud.work()
    document.refresh_from_db()
    assert document.source_path.stat().st_mtime == 1_700_000_000


def test_folders_on_different_file_systems(places: Places, tmp_path: Path) -> None:
    shared_memory = Path("/dev/shm")
    if not shared_memory.is_dir() or (
        shared_memory.stat().st_dev == tmp_path.stat().st_dev
    ):
        pytest.skip("There is no second file system")
    with tempfile.TemporaryDirectory(dir=shared_memory) as other:
        document = places.document("folder")
        SourceDrive.objects.filter(pk=places.drives["other folder"].pk).update(
            external_id=other,
        )
        places.drives["other folder"].refresh_from_db()
        cloud = places.cloud("other folder")
        cloud.change(document, storage_path=cloud.storage_path("X/{{ title }}"))
        cloud.work()
        moved = Path(other, "X", "a.pdf")
        assert moved.read_bytes() == CONTENT
        assert moved.stat().st_mtime == 1_700_000_000
        assert places.files() == {}


def test_two_folders_of_the_same_onedrive(
    places: Places,
    graph_httpx: GraphMock,
    graph_account: FakeAccount,
) -> None:
    """One request, nothing is downloaded; also from a source around the other."""
    fake: FakeGraphDrive = graph_account.drive
    inner = SourceDriveFactory(
        name="inner",
        short_name="inner",
        account=places.drives["personal"].account,
        kind=SourceDrive.Kind.ONEDRIVE,
        external_id=fake.id,
        root_path="/Inner",
        mode=SourceDrive.Mode.MOVE_RENAME,
    )
    document = places.document("personal")
    file_id = fake.find("/In/a.pdf").id
    graph_httpx.requests.clear()
    cloud = Cloud(places.capture, drive=inner)
    cloud.change(document, storage_path=cloud.storage_path("X/{{ title }}"))
    cloud.work()
    assert fake.files() == {"/Inner/X/a.pdf": CONTENT}
    assert fake.find("/Inner/X/a.pdf").id == file_id
    assert "PATCH" in {request.method for request in graph_httpx.requests}
    assert "DELETE" not in {request.method for request in graph_httpx.requests}
    location = DocumentLocation.objects.get()
    assert (location.drive, location.path) == (inner, "/X/a.pdf")


def test_removed_files_are_in_the_recycle_bin(
    places: Places,
    graph_httpx: GraphMock,
) -> None:
    document = places.document("business")
    cloud = places.cloud("folder")
    cloud.change(document, storage_path=cloud.storage_path("X/{{ title }}"))
    cloud.work()
    deletes = [r for r in graph_httpx.requests if r.method == "DELETE"]
    assert len(deletes) == 1
    assert "permanentDelete" not in str(deletes[0].url)
    assert deletes[0].headers["If-Match"]
