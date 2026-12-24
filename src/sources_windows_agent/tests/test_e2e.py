"""End to end with a simulated Windows agent (#94).

One run through everything a PC folder goes through in Paperless:
pair → enable share → initial listing → consume → search → download through
the REST API → rename/move/delete on the PC → offline → reconnect → upload.

The folder on the "PC" is compared after every step the user takes: Paperless
must leave it byte-identical (content, mtime, set of folders); the only new
file at the end is the uploaded one.

Runs with the in-memory channel layer; the ``live`` variant repeats it with
Redis (``PAPERLESS_TEST_REDIS``, set in ``fork-live-tests.yml``).
"""

from __future__ import annotations

import hashlib
import os
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

import pytest

from documents import tasks
from paperless_testing import samples
from paperless_testing.factories import UserFactory
from sources import indexer as indexer_module
from sources.exceptions import NameTaken
from sources.models import DocumentLocation
from sources.models import SourceDrive
from sources.sync import SyncRunner
from sources_windows_agent import presence
from sources_windows_agent.models import AgentDevice
from sources_windows_agent.testing import harness
from sources_windows_agent.testing.sim_agent import SimShare
from sources_windows_agent.testing.sqlite_locks import wait_for_table_locks

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from pytest_django.fixtures import Settings
    from rest_framework.test import APIClient

    from documents.models import Document
    from sources_windows_agent.testing.sim_agent import SimAgent

SAMPLES = Path(__file__).resolve().parents[2] / "documents" / "tests" / "samples"
API = "/api/sources/agent/"
REDIS_URL = os.environ.get("PAPERLESS_TEST_REDIS", "")


def tree_state(root: Path) -> dict[str, tuple[str, int]]:
    """Content hash and mtime of every file and the set of folders."""
    state: dict[str, tuple[str, int]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            state[rel + "/"] = ("dir", 0)
        else:
            state[rel] = (
                hashlib.sha256(path.read_bytes()).hexdigest(),
                path.stat().st_mtime_ns,
            )
    return state


def wait_for(condition: Callable[[], bool], timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:  # pragma: no cover - failure path
            msg = "condition not met in time"
            raise AssertionError(msg)
        time.sleep(0.05)


@pytest.fixture(
    params=[
        "memory",
        pytest.param(
            "redis",
            marks=[
                pytest.mark.live,
                pytest.mark.skipif(
                    not REDIS_URL,
                    reason="PAPERLESS_TEST_REDIS not set",
                ),
            ],
        ),
    ],
)
def channel_layer(request: pytest.FixtureRequest, settings: Settings) -> str:
    if request.param == "redis":
        settings.CHANNEL_LAYERS = {
            "default": {
                "BACKEND": "channels_redis.pubsub.RedisPubSubChannelLayer",
                "CONFIG": {
                    "hosts": [REDIS_URL],
                    "capacity": 2000,
                    "expiry": 15,
                    "prefix": f"e2e-{os.getpid()}",
                },
            },
        }
    return request.param


@pytest.fixture(autouse=True)
def _wait_for_table_locks() -> Iterator[None]:
    """The agent's connection (heartbeats, share states) and the test thread
    use the database at the same time; see ``testing/sqlite_locks.py``."""
    with wait_for_table_locks():
        yield


@pytest.fixture
def share_root(tmp_path: Path, simple_digital_pdf_file: Path) -> Path:
    root = tmp_path / "pc" / "Documents"
    (root / "Taxes").mkdir(parents=True)
    (root / "Pictures").mkdir()
    shutil.copy2(simple_digital_pdf_file, root / "Taxes" / "notice.pdf")
    shutil.copy2(SAMPLES / "simple.png", root / "scan.png")
    shutil.copy2(SAMPLES / "simple.jpg", root / "Pictures" / "holiday.jpg")
    (root / "notes.xyz").write_text("not a document")
    return root


@pytest.fixture
def consumed(monkeypatch: pytest.MonkeyPatch, fake_progress_manager) -> list:
    """Run consumptions synchronously (instead of through Celery)."""
    calls: list = []

    def run_now(input_doc, overrides) -> None:
        calls.append(input_doc)
        tasks.consume_file(input_doc, overrides)

    monkeypatch.setattr(indexer_module, "dispatch_consume", run_now)
    return calls


@pytest.fixture
def agents() -> Iterator[list[SimAgent]]:
    started: list[SimAgent] = []
    yield started
    for agent in started:
        harness.run(agent.stop())


def sync(drive: SourceDrive, status: str = "ok") -> dict[str, int]:
    result = SyncRunner(drive).run()
    assert result.status == status, result.error
    return result.counts


def located(path: str) -> Document:
    return DocumentLocation.objects.get(path=path, status="present").document


def download(client: APIClient, doc: Document) -> tuple[int, bytes]:
    response = client.get(f"/api/documents/{doc.pk}/download/?original=true")
    if response.status_code != 200:
        return response.status_code, b""
    if getattr(response, "streaming", False):
        return 200, b"".join(response.streaming_content)
    return 200, response.content


@pytest.mark.usefixtures("agent_settings", "paperless_dirs")
def test_windows_pc_end_to_end(
    transactional_db: None,
    channel_layer: str,
    settings: Settings,
    rest_api_client: APIClient,
    share_root: Path,
    consumed: list,
    agents: list[SimAgent],
    tmp_path: Path,
) -> None:
    settings.SOURCES_AGENT_HEARTBEAT_INTERVAL = 5
    admin = UserFactory.create(is_staff=True, is_superuser=True)
    client = rest_api_client
    client.force_authenticate(user=admin)
    expected = tree_state(share_root)

    # --- pair -------------------------------------------------------------
    response = client.post(f"{API}pairing-codes/", {}, format="json")
    assert response.status_code == 201, response.data
    code = response.data["code"]
    code_id = response.data["id"]

    client.force_authenticate(user=None)
    response = client.post(
        f"{API}pair/",
        {
            "code": code,
            "device_id": "e2e-pc",
            "device_name": "OFFICE-PC",
            "agent_version": "0.1.0",
        },
        format="json",
    )
    assert response.status_code == 201, response.data
    token = response.data["device_token"]
    assert response.data["ws_url"].endswith("/ws/sources/agent/")
    client.force_authenticate(user=admin)
    assert client.get(f"{API}pairing-codes/{code_id}/").data["used"]

    # --- connect and enable the share -------------------------------------
    share = SimShare(
        share_id="s-docs",
        root=share_root,
        name="Documents",
        native_root="D:\\Documents",
        mode="move_rename",
    )
    agents.append(harness.connect(token, [share]))
    device = AgentDevice.objects.get(device_id="e2e-pc")
    wait_for(lambda: presence.is_online(device.pk))

    devices = client.get(f"{API}devices/").data
    assert [d["status"] for d in devices] == ["online"]
    (reported,) = devices[0]["shares"]
    assert reported["state"] == "pending"
    assert reported["uploads_allowed"] is True
    assert reported["mode"] == "move_rename"

    response = client.post(f"{API}shares/{reported['id']}/enable/", {}, format="json")
    assert response.status_code == 200, response.data
    drive = SourceDrive.objects.get(pk=response.data["id"])
    # the agent serves the share from here on
    wait_for(lambda: agents[0].share_states.get("s-docs") == "enabled")
    # Windows-native rule: photos are not documents
    rules = client.get(f"/api/sources/drives/{drive.pk}/rules/").data
    rules = [{"kind": r["kind"], "expression": r["expression"]} for r in rules]
    rules.append({"kind": "exclude", "expression": "D:\\Documents\\Pictures\\**"})
    response = client.put(
        f"/api/sources/drives/{drive.pk}/rules/",
        {"rules": rules},
        format="json",
    )
    assert response.status_code == 200, response.data

    # --- initial listing and consumption ----------------------------------
    counts = sync(drive)
    assert counts["queued"] == 2, counts
    notice = located("/Taxes/notice.pdf")
    scan = located("/scan.png")
    assert not DocumentLocation.objects.filter(path__startswith="/Pictures").exists()
    assert notice.filename is None
    assert scan.filename is None
    assert tree_state(share_root) == expected

    # --- search -----------------------------------------------------------
    word = next(w for w in notice.content.split() if len(w) > 3 and w.isalpha())
    response = client.get(f"/api/documents/?query={word}")
    assert response.status_code == 200
    assert notice.pk in [r["id"] for r in response.data["results"]]

    # --- download through the REST API ------------------------------------
    status, body = download(client, notice)
    assert status == 200
    assert body == (share_root / "Taxes" / "notice.pdf").read_bytes()
    assert client.get(f"/api/documents/{notice.pk}/thumb/").status_code == 200
    assert tree_state(share_root) == expected

    # --- rename, move and delete on the PC --------------------------------
    (share_root / "Archive").mkdir()
    (share_root / "Taxes" / "notice.pdf").rename(
        share_root / "Archive" / "notice-2026.pdf",
    )
    (share_root / "scan.png").unlink()
    expected = tree_state(share_root)
    settings.SOURCES_ENABLED = True
    with mock.patch("sources.tasks.sync_drive.apply_async") as queued:
        harness.run(agents[0].changes_available("s-docs"))
        wait_for(lambda: queued.called)
    settings.SOURCES_ENABLED = False
    assert queued.call_args.kwargs["args"] == [drive.pk]
    counts = sync(drive)
    assert counts["moved"] == 1, counts
    assert counts["deleted"] == 1, counts
    assert located("/Archive/notice-2026.pdf").pk == notice.pk
    scan.refresh_from_db()
    assert scan.deleted_at is not None
    assert tree_state(share_root) == expected

    # --- offline ----------------------------------------------------------
    harness.run(agents.pop().stop())
    wait_for(lambda: not presence.is_online(device.pk))
    assert client.get(f"{API}devices/").data[0]["status"] == "offline"
    sync(drive, status="offline")
    drive.refresh_from_db()
    assert client.get(f"/api/sources/drives/{drive.pk}/").data["health"] == "offline"
    status, _ = download(client, notice)
    assert status != 200
    # index, OCR text and thumbnails stay available
    assert client.get(f"/api/documents/{notice.pk}/").status_code == 200
    assert client.get(f"/api/documents/{notice.pk}/thumb/").status_code == 200
    # the user keeps working on the PC meanwhile
    shutil.copy2(samples.MULTI_PAGE_DIGITAL_PDF, share_root / "Taxes" / "letter.pdf")
    expected = tree_state(share_root)

    # --- reconnect --------------------------------------------------------
    agents.append(harness.connect(token, [share]))
    wait_for(lambda: presence.is_online(device.pk))
    counts = sync(drive)
    assert counts["queued"] == 1, counts
    letter = located("/Taxes/letter.pdf")
    status, body = download(client, letter)
    assert status == 200
    assert body == (share_root / "Taxes" / "letter.pdf").read_bytes()
    assert tree_state(share_root) == expected

    # --- upload -----------------------------------------------------------
    adapter = drive.get_adapter()
    assert adapter.can_upload()
    upload = tmp_path / "upload.pdf"
    shutil.copy2(samples.MULTI_PAGE_DIGITAL_PDF, upload)
    shutil.copy2(  # name conflict: the existing file must stay untouched
        samples.MULTI_PAGE_DIGITAL_PDF,
        share_root / "Taxes" / "letter (copy).pdf",
    )
    expected = tree_state(share_root)
    with pytest.raises(NameTaken):
        adapter.upload("/Taxes", "letter.pdf", upload)
    assert tree_state(share_root) == expected
    item = adapter.upload("/Taxes", "letter (PPL-1).pdf", upload)
    assert item.path == "/Taxes/letter (PPL-1).pdf"
    after = tree_state(share_root)
    new = {k: v for k, v in after.items() if k not in expected}
    assert list(new) == ["Taxes/letter (PPL-1).pdf"]
    assert {k: v for k, v in after.items() if k in expected} == expected
    assert (
        share_root / "Taxes" / "letter (PPL-1).pdf"
    ).read_bytes() == upload.read_bytes()

    # nothing left behind by Paperless in the folder
    assert not [p for p in share_root.rglob("*") if p.name.startswith(".")]
    assert len(consumed) == 3
