"""The OneDrive adapter driven by the real sync runner, with DB models.

A mirroring handler applies every event to a ``{external_id: path}`` map the
way the core keeps ``DocumentLocation`` rows. After every scenario the map
must equal the files in the fake OneDrive: no lost, duplicated or stale
entries, also across folder moves, 410 resyncs, crashes and auth failures.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import ClassVar

import pytest
from django.core.cache import cache

from sources import sync as sync_module
from sources.adapters import ChangeEvent
from sources.adapters import ChangeType
from sources.handlers import EventHandler
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import SyncState
from sources.sync import sync_drive
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings

    from sources_onedrive.tests.graph_mock import FakeAccount
    from sources_onedrive.tests.graph_mock import FakeGraphDrive
    from sources_onedrive.tests.graph_mock import GraphMock

pytestmark = pytest.mark.django_db


class MirrorHandler(EventHandler):
    """Keeps ``index`` = {external_id: path} like the core keeps locations."""

    index: ClassVar[dict[str, str]] = {}
    events: ClassVar[list[ChangeEvent]] = []
    crash_on: ClassVar[str | None] = None

    def handle(self, event: ChangeEvent) -> str:
        if type(self).crash_on and event.item.path == type(self).crash_on:
            raise RuntimeError("worker died")
        type(self).events.append(event)
        item = event.item
        if event.type is ChangeType.DELETED:
            type(self).index.pop(item.external_id, None)
        else:
            type(self).index[item.external_id] = item.path
        return event.type.value

    def finish_reset(self, seen_external_ids: set[str]) -> int:
        stale = set(type(self).index) - seen_external_ids
        for external_id in stale:
            del type(self).index[external_id]
        return len(stale)


@pytest.fixture(autouse=True)
def _mirror(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.SOURCES_ENABLED = True
    MirrorHandler.index = {}
    MirrorHandler.events = []
    MirrorHandler.crash_on = None
    monkeypatch.setattr(sync_module, "HANDLER_CLASS", MirrorHandler)


def make_drive(
    fake: FakeAccount,
    fake_drive: FakeGraphDrive,
    root: str = "/",
) -> SourceDrive:
    account = SourceAccountFactory(
        adapter_type="onedrive",
        kind=SourceAccount.Kind.PERSONAL,
        username=fake.upn,
    )
    account.credentials = {
        "refresh_token": fake.refresh_token,
        "token_tenant": "common",
    }
    account.save()
    return SourceDriveFactory(
        account=account,
        kind=SourceDrive.Kind.ONEDRIVE,
        external_id=fake_drive.id,
        root_path=root,
        web_url=fake_drive.web_url,
    )


def expected(fake_drive: FakeGraphDrive, root: str = "/") -> dict[str, str]:
    prefix = "" if root == "/" else root
    result = {}
    for path in fake_drive.files():
        if prefix and not path.startswith(prefix + "/"):
            continue
        result[fake_drive.find(path).id] = path[len(prefix) :]
    return result


def run(drive: SourceDrive):
    result = sync_drive(drive)
    assert result.status == "ok", result.error
    return result


class TestSyncRunner:
    def test_full_lifecycle(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        fake = graph_account.drive
        fake.page_size = 3
        for i in range(10):
            fake.create(f"/Finance/{2020 + i % 3}/invoice {i}.pdf", f"{i}".encode())
        drive = make_drive(graph_account, fake)
        result = run(drive)
        assert result.reset
        assert MirrorHandler.index == expected(fake)
        state = SyncState.objects.get(drive=drive)
        assert state.cursor
        assert state.last_error == ""

        fake.move("/Finance/2021", "/Archive/2021")
        fake.modify("/Finance/2020/invoice 0.pdf", b"changed")
        fake.delete("/Finance/2022/invoice 2.pdf")
        fake.create("/New/scan.pdf", b"scan")
        MirrorHandler.events = []
        result = run(drive)
        assert not result.reset
        assert MirrorHandler.index == expected(fake)
        assert result.counts["moved"] == 3
        assert result.counts["modified"] == 1
        assert result.counts["deleted"] == 1
        assert result.counts["created"] == 1

        # nothing changed: no events
        MirrorHandler.events = []
        run(drive)
        assert MirrorHandler.events == []

    def test_410_resync_creates_no_duplicates(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        fake = graph_account.drive
        fake.create("/a.pdf", b"a")
        fake.create("/F/b.pdf", b"b")
        drive = make_drive(graph_account, fake)
        run(drive)
        fake.expire_tokens()
        fake.delete("/a.pdf")
        fake.create("/F/c.pdf", b"c")
        result = run(drive)
        assert result.reset
        assert MirrorHandler.index == expected(fake)
        assert result.counts["deleted"] == 1  # via finish_reset

    def test_crash_mid_run_recovers(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        fake = graph_account.drive
        fake.page_size = 2
        fake.create("/a.pdf", b"a")
        drive = make_drive(graph_account, fake)
        run(drive)
        for name in ("b", "c", "d", "e"):
            fake.create(f"/{name}.pdf", name.encode())
        MirrorHandler.crash_on = "/d.pdf"
        with pytest.raises(RuntimeError, match="worker died"):
            sync_drive(drive)
        MirrorHandler.crash_on = None
        run(drive)
        assert MirrorHandler.index == expected(fake)

    def test_root_folder(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        fake = graph_account.drive
        fake.create("/Docs/a.pdf", b"a")
        fake.create("/Private/p.pdf", b"p")
        drive = make_drive(graph_account, fake, "/Docs")
        run(drive)
        assert MirrorHandler.index == expected(fake, "/Docs")
        fake.move("/Private/p.pdf", "/Docs/p.pdf")
        fake.move("/Docs/a.pdf", "/Private/a.pdf")
        run(drive)
        assert MirrorHandler.index == expected(fake, "/Docs")

    def test_revoked_account_needs_sign_in(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = make_drive(graph_account, graph_account.drive)
        graph_httpx.revoke(graph_account)
        result = sync_drive(drive)
        assert result.status == "error"
        drive.account.refresh_from_db()
        assert drive.account.status == SourceAccount.Status.REAUTH_REQUIRED

    def test_throttling_is_recorded(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
        settings: Settings,
    ) -> None:
        settings.SOURCES_ONEDRIVE_MAX_RETRIES = 1
        drive = make_drive(graph_account, graph_account.drive)
        graph_httpx.inject(429, retry_after=30, match=r"/delta$")
        result = sync_drive(drive)
        assert result.status == "error"
        assert "Throttled" in result.error

    def test_throttled_first_listing_resumes_instead_of_starting_over(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        """A large first listing that Graph throttles mid-way continues from
        the last stored page; nothing is listed twice, nothing is lost."""
        fake = graph_account.drive
        fake.page_size = 2
        for i in range(7):
            fake.create(f"/Docs/{i}.pdf", f"{i}".encode())
        drive = make_drive(graph_account, fake)

        def second_page(request) -> bool:
            return request.url.path.endswith("/delta") and (
                request.url.params.get("skip") == "4"
            )

        graph_httpx.inject(429, retry_after=600, match=second_page)
        result = sync_drive(drive)
        assert result.status == "error"
        assert "Throttled" in result.error
        listed_before = len(MirrorHandler.events)
        assert 0 < listed_before < 7
        cache.clear()  # the pause Graph asked for has passed
        first_pages = [
            r
            for r in graph_httpx.requests
            if r.url.path.endswith("/delta") and "skip" not in r.url.params
        ]
        assert len(first_pages) == 1
        result = run(drive)
        assert result.reset
        assert MirrorHandler.index == expected(fake)
        assert len(MirrorHandler.events) == 7  # every file exactly once
        first_pages = [
            r
            for r in graph_httpx.requests
            if r.url.path.endswith("/delta") and "skip" not in r.url.params
        ]
        assert len(first_pages) == 1

    def test_resumed_listing_removes_files_deleted_meanwhile(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        fake = graph_account.drive
        fake.create("/old.pdf", b"o")
        drive = make_drive(graph_account, fake)
        run(drive)
        fake.delete("/old.pdf")
        fake.page_size = 2
        for i in range(5):
            fake.create(f"/{i}.pdf", f"{i}".encode())
        sync_module.request_full_resync(drive)

        def second_page(request) -> bool:
            return request.url.path.endswith("/delta") and (
                request.url.params.get("skip") == "2"
            )

        graph_httpx.inject(429, retry_after=600, match=second_page)
        assert sync_drive(drive).status == "error"
        cache.clear()
        result = run(drive)
        assert MirrorHandler.index == expected(fake)
        assert result.counts["deleted"] == 1

    def test_rotated_refresh_token_is_stored(
        self,
        graph_httpx: GraphMock,
        graph_account: FakeAccount,
    ) -> None:
        drive = make_drive(graph_account, graph_account.drive)
        old = drive.account.credentials["refresh_token"]
        run(drive)
        account = SourceAccount.objects.get(pk=drive.account.pk)
        assert (
            account.credentials["refresh_token"] == graph_account.refresh_token != old
        )

    def test_sharepoint_library(
        self,
        graph_httpx: GraphMock,
        graph_business_account: FakeAccount,
    ) -> None:
        library = graph_httpx.sites[0].drives[1]
        library.create("/Policies/Travel.pdf", b"t")
        drive = make_drive(graph_business_account, library)
        run(drive)
        assert MirrorHandler.index == expected(library)
