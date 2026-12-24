"""End-to-end test of the index-only mode (#59).

One scenario over the whole lifecycle with two read-only sources, a local
share (local adapter) and a OneDrive (Graph adapter against the in-memory
Graph fake): sync, filter, consume, duplicate grouping across sources, editing
metadata, blocked operations, deleting in paperless, moving, modifying and
deleting files in the sources, and a new upload that is written once into the
OneDrive.

The sources are only changed where the test plays the user, plus the one file
paperless uploads. Every such change is recorded in a :class:`Ledger`; after every step the files in both sources
must match the ledger exactly (content, and for the share also modification
time and the set of folders). A failure names each file that changed.

Consumption and the upload run synchronously instead of through Celery; everything else is
the production code path (sync runner, indexing handler, index-only consumer,
REST API).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from documents import tasks
from documents.models import Document
from documents.models import StoragePath
from documents.models import Tag
from paperless_testing import samples
from sources import fileops
from sources import indexer as indexer_module
from sources import tasks as sources_tasks
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.services import create_drive
from sources.sync import SyncRunner
from sources.sync import request_full_resync
from sources_onedrive.tests.conftest import graph  # noqa: F401
from sources_onedrive.tests.conftest import graph_account  # noqa: F401
from sources_onedrive.tests.conftest import graph_httpx  # noqa: F401

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings
    from rest_framework.test import APIClient

    from paperless_testing.dirs import PaperlessDirs
    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import FakeGraphDrive
    from sources_onedrive.tests.graph_mock import GraphMock

SAMPLES = Path(__file__).resolve().parents[2] / "documents" / "tests" / "samples"

NOTICE = samples.SIMPLE_DIGITAL_PDF.read_bytes()
CONTRACT = samples.MULTI_PAGE_DIGITAL_PDF.read_bytes()
INVOICE = samples.WITH_FORM_PDF.read_bytes()
RECEIPT_JPG = (SAMPLES / "simple.jpg").read_bytes()
SCAN_PNG = (SAMPLES / "simple.png").read_bytes()
PHOTO = (SAMPLES / "simple-noalpha.png").read_bytes()
VIDEO = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
LETTER = NOTICE + b"\n% scanned letter"

#: The local share: documents, a JPG scan, an image scan, a photo folder and
#: a video. ``/Contracts/contract.pdf`` is also in the OneDrive.
SHARE_FILES = {
    "Taxes/notice.pdf": NOTICE,
    "Contracts/contract.pdf": CONTRACT,
    "Scans/receipt.jpg": RECEIPT_JPG,
    "Scans/scan.png": SCAN_PNG,
    "Pictures/holiday.png": PHOTO,
    "Videos/clip.mp4": VIDEO,
}

ONEDRIVE_FILES = {
    "/Contracts/contract.pdf": CONTRACT,
    "/Invoices/invoice.pdf": INVOICE,
    "/Camera Roll/IMG_0001.png": PHOTO,
    "/Documents/talk.mov": VIDEO,
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Ledger:
    """What both sources must contain: changed only where the user acts."""

    def __init__(self, share: Path, onedrive: FakeGraphDrive) -> None:
        self.share = share
        self.onedrive = onedrive
        self.expected_share = self.share_state()
        self.expected_onedrive = self.onedrive_state()

    def share_state(self) -> dict[str, str]:
        state: dict[str, str] = {}
        for path in sorted(self.share.rglob("*")):
            rel = path.relative_to(self.share).as_posix()
            if path.is_dir():
                state[rel + "/"] = "folder"
            else:
                st = path.stat()
                state[rel] = (
                    f"sha256={sha256(path.read_bytes())} size={st.st_size} "
                    f"mtime_ns={st.st_mtime_ns}"
                )
        return state

    def onedrive_state(self) -> dict[str, str]:
        return {
            path: f"sha256={sha256(data)} size={len(data)}"
            for path, data in sorted(self.onedrive.files().items())
        }

    def paperless_uploaded(self, path: str) -> None:
        """Accept exactly one new file in the OneDrive, written by an upload."""
        assert path not in self.expected_onedrive, f"{path} already existed"
        self.expected_onedrive[path] = self.onedrive_state()[path]

    def paperless_moved_in_share(self, old: str, new: str) -> None:
        """Accept one moved file, with the same content and times."""
        self.expected_share[new.lstrip("/")] = self.expected_share.pop(old.lstrip("/"))

    def paperless_moved_in_onedrive(self, old: str, new: str) -> None:
        self.expected_onedrive[new] = self.expected_onedrive.pop(old)

    def user_changed_sources(self) -> None:
        """Accept the current state after the test changed a source as the user."""
        self.expected_share = self.share_state()
        self.expected_onedrive = self.onedrive_state()

    def assert_unchanged(self, step: str) -> None:
        problems = diff("share", self.expected_share, self.share_state())
        problems += diff("OneDrive", self.expected_onedrive, self.onedrive_state())
        assert not problems, f"Originals changed during '{step}':\n  " + "\n  ".join(
            problems,
        )


def diff(source: str, expected: dict[str, str], actual: dict[str, str]) -> list[str]:
    problems = [
        f"{source}: {path} was removed" for path in expected if path not in actual
    ]
    problems += [
        f"{source}: {path} was created" for path in actual if path not in expected
    ]
    problems += [
        f"{source}: {path} changed: {expected[path]} -> {actual[path]}"
        for path in expected
        if path in actual and expected[path] != actual[path]
    ]
    return problems


@pytest.fixture
def share(tmp_path: Path) -> Path:
    root = tmp_path / "share"
    for rel, data in SHARE_FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


@pytest.fixture
def onedrive(graph_account: FakeAccount) -> FakeGraphDrive:  # noqa: F811
    fake = graph_account.drive
    for path, data in ONEDRIVE_FILES.items():
        fake.create(path, data)
    return fake


@pytest.fixture
def ledger(share: Path, onedrive: FakeGraphDrive) -> Ledger:
    return Ledger(share, onedrive)


@pytest.fixture
def environment(
    settings: Settings,
    paperless_dirs: PaperlessDirs,
    monkeypatch: pytest.MonkeyPatch,
    fake_progress_manager,
) -> None:
    settings.SOURCES_ENABLED = True
    settings.SOURCES_TMP_DIR = paperless_dirs.data_dir / "sources-tmp"
    settings.SOURCES_CACHE_MAX_MB = 0
    settings.SOURCES_ONEDRIVE_CLIENT_ID = "test-client-id"
    settings.SOURCES_ONEDRIVE_CLIENT_SECRET = "test-client-secret"
    settings.SOURCES_ONEDRIVE_TENANT = "common"
    settings.SOURCES_ONEDRIVE_MAX_RETRIES = 4
    settings.SOURCES_UPLOAD_DEFAULT_PATH = ""
    monkeypatch.setattr(
        indexer_module,
        "dispatch_consume",
        # As a task, so the signals of its end are sent as well
        lambda doc, overrides: tasks.consume_file.apply(
            kwargs={"input_doc": doc, "overrides": overrides},
            throw=True,
        ),
    )

    monkeypatch.setattr(sources_tasks.feed_backlog, "delay", lambda: None)
    monkeypatch.setattr(fileops, "SETTLE_SECONDS", 0)
    for task in (
        sources_tasks.dispatch_file_operations,
        sources_tasks.run_file_operations,
    ):
        monkeypatch.setattr(
            task,
            "apply_async",
            lambda args=(), countdown=None, task=task: task.apply(args, throw=True),
        )


@pytest.fixture
def share_drive(db: None, share: Path) -> SourceDrive:
    account = SourceAccount.objects.create(adapter_type="local", name="NAS")
    return create_drive(account, external_id=str(share), name="NAS", short_name="nas")


@pytest.fixture
def onedrive_drive(
    db: None,
    graph_account: FakeAccount,  # noqa: F811
    onedrive: FakeGraphDrive,
) -> SourceDrive:
    account = SourceAccount.objects.create(
        adapter_type="onedrive",
        kind=SourceAccount.Kind.PERSONAL,
        name="OneDrive",
        username=graph_account.upn,
    )
    account.credentials = {
        "refresh_token": graph_account.refresh_token,
        "token_tenant": "common",
        "scope": "Files.ReadWrite.All",
    }
    account.save()
    return create_drive(
        account,
        external_id=onedrive.id,
        name="OneDrive",
        short_name="od",
        kind=SourceDrive.Kind.ONEDRIVE,
        web_url=onedrive.web_url,
        mode=SourceDrive.Mode.UPLOAD_ONLY,
    )


def sync(drive: SourceDrive, *, full: bool = False) -> dict:
    if full:
        request_full_resync(drive)
    result = SyncRunner(drive).run(raise_errors=True)
    assert result.status == "ok", result.error
    return result.counts


def located(drive: SourceDrive, path: str) -> Document:
    return DocumentLocation.objects.get(
        drive=drive,
        path=path,
        status="present",
    ).document


def paths_of(document: Document) -> set[tuple[str, str]]:
    return {
        (loc.drive.short_name, loc.path)
        for loc in DocumentLocation.objects.filter(
            document=document,
            status="present",
        ).select_related("drive")
    }


def body(response) -> bytes:
    return b"".join(response.streaming_content)


def graph_writes(graph: GraphMock) -> list[str]:  # noqa: F811
    """Graph requests that could change a file (sign-in is not one)."""
    return [
        f"{r.method} {r.url.path}"
        for r in graph.requests
        if r.method not in {"GET", "HEAD"} and r.url.host != "login.microsoftonline.com"
    ]


@pytest.mark.django_db
@pytest.mark.usefixtures("environment")
def test_index_only_lifecycle(
    admin_client: APIClient,
    paperless_dirs: PaperlessDirs,
    graph_httpx: GraphMock,  # noqa: F811
    share: Path,
    onedrive: FakeGraphDrive,
    ledger: Ledger,
    share_drive: SourceDrive,
    onedrive_drive: SourceDrive,
    django_capture_on_commit_callbacks,
) -> None:
    # 1. First sync: documents are consumed, photos and videos filtered.
    share_counts = sync(share_drive)
    ledger.assert_unchanged("first sync of the share")
    onedrive_counts = sync(onedrive_drive)
    ledger.assert_unchanged("first sync of the OneDrive")

    assert share_counts["queued"] == 4, share_counts
    assert share_counts["filtered"] == 2, share_counts  # Pictures/, Videos/
    assert onedrive_counts["filtered"] == 2, onedrive_counts  # Camera Roll/, .mov
    assert Document.objects.count() == 6
    assert not [p for p in paperless_dirs.originals_dir.rglob("*") if p.is_file()]
    assert Document.objects.filter(filename__isnull=False).count() == 0

    notice = located(share_drive, "/Taxes/notice.pdf")
    receipt = located(share_drive, "/Scans/receipt.jpg")
    scan = located(share_drive, "/Scans/scan.png")
    invoice = located(onedrive_drive, "/Invoices/invoice.pdf")
    contract = located(share_drive, "/Contracts/contract.pdf")
    assert receipt.mime_type == "image/jpeg"
    assert scan.mime_type == "image/png"

    # 2. Identical files in two sources are two documents, and each shows the
    #    other one as a duplicate, as in upstream.
    copy = located(onedrive_drive, "/Contracts/contract.pdf")
    assert copy != contract
    for one, other in ((contract, copy), (copy, contract)):
        assert len(paths_of(one)) == 1
        details = admin_client.get(f"/api/documents/{one.pk}/").json()
        assert [d["id"] for d in details["duplicate_documents"]] == [other.pk]
    response = admin_client.get(f"/api/sources/documents/{contract.pk}/")
    assert response.status_code == 200
    assert response.json()["indexed"] is True

    # 3. A single scan in an included folder is ignored.
    location = DocumentLocation.objects.get(drive=share_drive, path="/Scans/scan.png")
    response = admin_client.post(
        "/api/sources/ignored/",
        {
            "drive": share_drive.pk,
            "external_id": location.external_id,
            "path": location.path,
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    sync(share_drive, full=True)
    ledger.assert_unchanged("ignoring a scan")
    assert not Document.objects.filter(pk=scan.pk).exists()

    # 4. Metadata is edited through the REST API.
    tag = admin_client.post("/api/tags/", {"name": "Contracts"}, format="json")
    response = admin_client.patch(
        f"/api/documents/{contract.pk}/",
        {"title": "Rental contract", "tags": [tag.json()["id"]]},
        format="json",
    )
    assert response.status_code == 200, response.content
    ledger.assert_unchanged("editing metadata")

    # 5. Downloads stream the original; operations that rewrite it are blocked.
    response = admin_client.get(f"/api/documents/{contract.pk}/download/?original=true")
    assert body(response) == CONTRACT
    response = admin_client.get(f"/api/documents/{invoice.pk}/download/?original=true")
    assert body(response) == INVOICE
    for method, parameters in (
        ("rotate", {"degrees": 90}),
        ("delete_pages", {"pages": [1]}),
        ("remove_password", {"password": "x"}),
    ):
        response = admin_client.post(
            "/api/documents/bulk_edit/",
            {"documents": [contract.pk], "method": method, "parameters": parameters},
            format="json",
        )
        assert response.status_code == 400, (method, response.content)
    ledger.assert_unchanged("downloads and blocked operations")

    # 6. Deleting in paperless only removes the index entry, also from the trash.
    assert admin_client.delete(f"/api/documents/{invoice.pk}/").status_code == 204
    response = admin_client.post(
        "/api/trash/",
        {"action": "empty", "documents": [invoice.pk]},
        format="json",
    )
    assert response.status_code == 200, response.content
    sync(onedrive_drive, full=True)
    ledger.assert_unchanged("deleting a document in paperless")
    assert not Document.global_objects.filter(pk=invoice.pk).exists()
    assert IgnoredItem.objects.filter(path="/Invoices/invoice.pdf").exists()
    assert not DocumentLocation.objects.filter(path="/Invoices/invoice.pdf").exists()

    # 7. The user moves, modifies and deletes files in the sources.
    (share / "Taxes" / "2026").mkdir()
    (share / "Taxes" / "notice.pdf").rename(share / "Taxes" / "2026" / "notice.pdf")
    (share / "Scans" / "receipt.jpg").unlink()
    onedrive.modify("/Contracts/contract.pdf", NOTICE + b"\n% signed copy")
    ledger.user_changed_sources()

    share_counts = sync(share_drive)
    onedrive_counts = sync(onedrive_drive)
    ledger.assert_unchanged("syncing the user's changes")
    assert share_counts["moved"] == 1, share_counts
    assert share_counts["deleted"] == 1, share_counts
    assert onedrive_counts["modified"] == 1, onedrive_counts

    assert located(share_drive, "/Taxes/2026/notice.pdf") == notice
    assert not Document.objects.filter(pk=receipt.pk).exists()
    assert Document.deleted_objects.filter(pk=receipt.pk).exists()
    # The changed file got a new version; its copy has nothing to do with it.
    contract.refresh_from_db()
    assert paths_of(contract) == {("nas", "/Contracts/contract.pdf")}
    assert contract.title == "Rental contract"
    assert not contract.versions.exists()
    signed = located(onedrive_drive, "/Contracts/contract.pdf")
    assert signed == copy
    assert signed.versions.count() == 1
    assert not signed.tags.exists()
    response = admin_client.get(f"/api/documents/{signed.pk}/download/?original=true")
    assert response.status_code == 200, response.content
    assert body(response) == NOTICE + b"\n% signed copy"

    # So far nothing was written to a source or stored as an original.
    assert graph_httpx.requests, "the OneDrive was read through the Graph fake"
    assert graph_writes(graph_httpx) == []
    assert not [p for p in paperless_dirs.originals_dir.rglob("*") if p.is_file()]

    # 8. A new upload (e.g. from the mobile app) waits while it
    #    has the inbox tag, then is written once into the OneDrive.
    inbox = Tag.objects.create(name="Inbox", is_inbox_tag=True)
    target = StoragePath.objects.create(name="Letters", path="Letters/{{ title }}")
    response = admin_client.patch(
        f"/api/sources/storage-paths/{target.pk}/",
        {"location": "source", "drive": onedrive_drive.pk},
        format="json",
    )
    assert response.status_code == 200, response.content
    letter = upload(
        admin_client,
        django_capture_on_commit_callbacks,
        LETTER,
        "letter.pdf",
        tags=[inbox.pk],
        storage_path=target.pk,
    )
    assert letter.filename  # waits as an upstream original (until it is uploaded)
    ledger.assert_unchanged("an upload waiting in the inbox")

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.patch(
            f"/api/documents/{letter.pk}/",
            {"tags": []},
            format="json",
        )
    assert response.status_code == 200, response.content
    assert onedrive.files()["/Letters/letter.pdf"] == LETTER
    ledger.paperless_uploaded("/Letters/letter.pdf")
    ledger.assert_unchanged("uploading the approved document")
    writes = graph_writes(graph_httpx)
    # One request that creates the new file (small files need no upload session).
    assert len(writes) == 1, writes
    assert writes[0].startswith("PUT "), writes
    assert writes[0].endswith("/root:/Letters/letter.pdf:/content"), writes

    letter.refresh_from_db()
    assert letter.filename is None
    assert paths_of(letter) == {("od", "/Letters/letter.pdf")}
    assert not [p for p in paperless_dirs.originals_dir.rglob("*") if p.is_file()]

    # The sync finds the uploaded file and keeps it with the same document.
    counts = sync(onedrive_drive)
    assert Document.objects.filter(checksum=sha256(LETTER)).count() == 1, counts
    assert located(onedrive_drive, "/Letters/letter.pdf") == letter
    assert graph_writes(graph_httpx) == writes, "uploaded exactly once"
    response = admin_client.get(f"/api/documents/{letter.pk}/download/?original=true")
    assert body(response) == LETTER
    ledger.assert_unchanged("a second sync after the upload")

    # 9. Renaming and moving (#191): not before the mode allows it, then in both
    #    sources, without a new document.
    def edit(document: Document, **values) -> dict:
        with django_capture_on_commit_callbacks(execute=True):
            response = admin_client.patch(
                f"/api/documents/{document.pk}/",
                values,
                format="json",
            )
        assert response.status_code == 200, response.content
        return admin_client.get(f"/api/sources/documents/{document.pk}/").json()[
            "file_operation"
        ]

    state = edit(letter, title="Letter to ACME")
    assert state["status"] == "refused"
    ledger.assert_unchanged("a new title in an upload only source")

    for drive in (share_drive, onedrive_drive):
        response = admin_client.patch(
            f"/api/sources/drives/{drive.pk}/",
            {"mode": "move_rename"},
            format="json",
        )
        assert response.status_code == 200, response.content
    ledger.assert_unchanged("allowing to rename and move")

    ((_, old),) = paths_of(notice)
    state = edit(notice, title="Tax notice: 2024")
    assert state["status"] == "done", state
    new = f"{old.rpartition('/')[0]}/Tax notice- 2024.pdf"
    ledger.paperless_moved_in_share(old, new)
    ledger.assert_unchanged("renaming a file in the share")

    archive = StoragePath.objects.create(name="Archive", path="Archive/{{ title }}")
    state = edit(letter, storage_path=archive.pk)
    assert state["status"] == "done", state
    ledger.paperless_moved_in_onedrive(
        "/Letters/letter.pdf",
        "/Archive/Letter to ACME.pdf",
    )
    ledger.assert_unchanged("moving a file in the OneDrive")

    documents = set(Document.objects.values_list("pk", flat=True))
    for drive, path, document in (
        (share_drive, new, notice),
        (onedrive_drive, "/Archive/Letter to ACME.pdf", letter),
    ):
        for full in (False, True):
            sync(drive, full=full)
            assert located(drive, path) == document
    assert set(Document.objects.values_list("pk", flat=True)) == documents
    ledger.assert_unchanged("syncs after moving")

    # 10. The share is removed with its documents (#163): what exists only there
    #    goes to the trash, files and documents of the OneDrive stay.
    kept = set(
        DocumentLocation.objects.filter(drive=onedrive_drive).values_list(
            "document_id",
            flat=True,
        ),
    )
    with (
        mock.patch.object(
            sources_tasks.remove_drive,
            "delay",
            sources_tasks.remove_drive,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = admin_client.delete(
            f"/api/sources/drives/{share_drive.pk}/?delete_documents=true",
        )
    assert response.status_code == 202, response.content
    assert not SourceDrive.objects.filter(pk=share_drive.pk).exists()
    roots = Document.objects.filter(root_document=None)
    assert set(roots.values_list("pk", flat=True)) == kept
    assert Document.deleted_objects.filter(pk=notice.pk).exists()
    assert Document.deleted_objects.filter(pk=contract.pk).exists()
    ledger.assert_unchanged("end of the scenario")


def upload(
    client: APIClient,
    capture,
    data: bytes,
    name: str,
    **fields,
) -> Document:
    """``POST /api/documents/post_document/`` and consume it right away."""
    before = set(Document.objects.values_list("pk", flat=True))
    with mock.patch.object(tasks.consume_file, "apply_async") as apply_async:
        apply_async.return_value.id = "task-upload"
        response = client.post(
            "/api/documents/post_document/",
            {"document": SimpleUploadedFile(name, data), **fields},
        )
    assert response.status_code == 200, response.content
    kwargs = apply_async.call_args.kwargs["kwargs"]
    with capture(execute=True):
        tasks.consume_file(kwargs["input_doc"], kwargs["overrides"])
    return Document.objects.exclude(pk__in=before).get()


class TestLedgerDiff:
    def test_names_every_changed_file(self) -> None:
        expected = {"a.pdf": "sha256=1", "b.pdf": "sha256=2", "c/": "folder"}
        actual = {"a.pdf": "sha256=9", "c/": "folder", "d.pdf": "sha256=4"}
        assert diff("share", expected, actual) == [
            "share: b.pdf was removed",
            "share: d.pdf was created",
            "share: a.pdf changed: sha256=1 -> sha256=9",
        ]

    def test_no_change(self) -> None:
        assert diff("share", {"a": "1"}, {"a": "1"}) == []
