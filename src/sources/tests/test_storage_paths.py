"""Modes of sources and storage locations of storage paths (#190)."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from guardian.shortcuts import assign_perm
from rest_framework.test import APIClient

from documents.models import StoragePath
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources import checks
from sources import ownership
from sources import storage_paths
from sources.models import SourceDrive
from sources.models import StoragePathTarget
from sources.registry import registry
from sources.testing.dummy import DummyAdapter
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.contrib.auth.models import User
    from pytest_django.fixtures import Settings

Mode = SourceDrive.Mode
Location = StoragePathTarget.Location
Review = StoragePathTarget.Review

API = "/api/sources"


class ModeAdapter(DummyAdapter):
    """Uploads, and write permissions that depend on the account's name."""

    type_key = "dummy-modes"
    capabilities = dataclasses.replace(DummyAdapter.capabilities, delete=False)

    def needs_sign_in(self) -> bool:
        return self.accepts_files and self.drive.account.name == "read only sign-in"


@pytest.fixture(autouse=True)
def _adapter(settings: Settings) -> Iterator[None]:
    settings.SOURCES_ENABLED = True
    registry.register(ModeAdapter)
    yield
    registry.unregister(ModeAdapter.type_key)


@pytest.fixture(autouse=True)
def update_documents() -> Iterator[mock.MagicMock]:
    with mock.patch("documents.tasks.bulk_update_documents.apply_async") as task:
        yield task


@pytest.fixture
def drive(db: None) -> SourceDrive:
    account = SourceAccountFactory(adapter_type=ModeAdapter.type_key)
    return SourceDriveFactory(account=account, name="Business", short_name="business")


@pytest.fixture
def invoices(db: None) -> StoragePath:
    return StoragePath.objects.create(name="Invoices", path="Invoices/{{ title }}")


def client_of(user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user)
    return client


@pytest.fixture
def editor(db: None) -> User:
    """May edit storage paths, no admin."""
    user = UserFactory(username="editor")
    user.user_permissions.add(
        *Permission.objects.filter(
            codename__in=["view_storagepath", "change_storagepath"],
        ),
    )
    return user


def point_to(storage_path: StoragePath, drive: SourceDrive | None) -> StoragePathTarget:
    return StoragePathTarget.objects.create(
        storage_path=storage_path,
        location=Location.SOURCE,
        drive=drive,
    )


# --------------------------------------------------------------------------
# Modes
# --------------------------------------------------------------------------


class TestModes:
    def patch(self, client: APIClient, drive: SourceDrive, mode: str) -> Any:
        return client.patch(
            f"{API}/drives/{drive.pk}/",
            {"mode": mode},
            format="json",
        )

    def test_new_sources_are_read_only(self, drive: SourceDrive) -> None:
        assert drive.mode == Mode.READ_ONLY
        assert not drive.accepts_files

    def test_change(self, admin_client: APIClient, drive: SourceDrive) -> None:
        response = self.patch(admin_client, drive, Mode.UPLOAD_ONLY)
        assert response.status_code == 200, response.content
        assert response.json()["mode"] == "upload_only"
        assert response.json()["mode_needs_sign_in"] is False
        drive.refresh_from_db()
        assert drive.accepts_files

    def test_only_what_the_adapter_can_do(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
    ) -> None:
        response = self.patch(admin_client, drive, Mode.MOVE_RENAME_DELETE)
        assert response.status_code == 400
        assert "mode" in response.json()

    @pytest.mark.parametrize("mode", ["upload_only", "move_rename", "read_only"])
    def test_local_folders(self, admin_client: APIClient, mode: str) -> None:
        local = SourceDriveFactory(account=SourceAccountFactory(adapter_type="local"))
        assert self.patch(admin_client, local, mode).status_code == 200

    def test_windows_folders_are_set_on_the_pc(self, admin_client: APIClient) -> None:
        folder = SourceDriveFactory(
            account=SourceAccountFactory(adapter_type="windows_agent"),
        )
        response = self.patch(admin_client, folder, "upload_only")
        assert response.status_code == 400
        assert "PC" in response.json()["mode"][0]

    def test_missing_write_permission(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
    ) -> None:
        type(drive.account).objects.update(name="read only sign-in")
        response = self.patch(admin_client, drive, Mode.UPLOAD_ONLY)
        assert response.json()["mode_needs_sign_in"] is True

    def test_adapters_list_their_modes(self, admin_client: APIClient) -> None:
        adapters = {
            adapter["type_key"]: adapter["capabilities"]
            for adapter in admin_client.get(f"{API}/adapters/").json()
        }
        modes = ["read_only", "upload_only", "move_rename", "move_rename_delete"]
        assert adapters["dummy-modes"]["modes"] == modes[:3]
        assert adapters["local"]["modes"] == modes
        assert adapters["local"]["trash_folder"] is True
        assert adapters["onedrive"]["modes"] == modes
        assert adapters["onedrive"]["recycle_bin"] is True
        assert adapters["onedrive"]["trash_folder"] is False
        assert adapters["windows_agent"]["trash_folder"] is False
        assert adapters["windows_agent"]["external_mode"] is True

    def test_owner_without_admin_rights_cannot_change_it(
        self,
        drive: SourceDrive,
        editor: User,
    ) -> None:
        type(drive.account).objects.update(owner=editor)
        assert self.patch(client_of(editor), drive, "upload_only").status_code == 403


# --------------------------------------------------------------------------
# Who may select a source
# --------------------------------------------------------------------------


class TestSelectableDrives:
    def test_admin(self, drive: SourceDrive, admin_user: User) -> None:
        assert ownership.may_select(admin_user, drive)

    def test_owner_of_the_account(self, drive: SourceDrive, editor: User) -> None:
        assert not ownership.may_select(editor, drive)
        type(drive.account).objects.update(owner=editor)
        assert ownership.may_select(editor, drive)

    @pytest.mark.parametrize("through_group", [True, False])
    def test_change_permission(
        self,
        drive: SourceDrive,
        editor: User,
        through_group: bool,  # noqa: FBT001
    ) -> None:
        who: Any = editor
        if through_group:
            who = Group.objects.create(name="Office")
            editor.groups.add(who)
        assign_perm("sources.view_sourceaccount", who, drive.account)
        assert not ownership.may_select(editor, drive)
        assign_perm("sources.change_sourceaccount", who, drive.account)
        assert ownership.may_select(editor, drive)
        # with permissions of its own, those of the account do not count
        SourceDrive.objects.update(inherit_permissions=False)
        assert not ownership.may_select(editor, drive)
        assign_perm("sources.change_sourcedrive", who, drive)
        assert ownership.may_select(editor, drive)


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


class TestApi:
    def patch(self, client: APIClient, target: StoragePath, **data: Any) -> Any:
        return client.patch(f"{API}/storage-paths/{target.pk}/", data, format="json")

    def test_default_is_the_current_location(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        invoices: StoragePath,
    ) -> None:
        data = admin_client.get(f"{API}/storage-paths/").json()
        assert data["drives"] == [
            {"id": drive.pk, "name": "Business", "mode": "read_only"},
        ]
        (entry,) = data["storage_paths"]
        assert entry["id"] == invoices.pk
        assert entry["location"] == "current"
        assert entry["drive"] is None
        assert not StoragePathTarget.objects.exists()

    def test_path_and_location_together(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        invoices: StoragePath,
        update_documents: mock.MagicMock,
        django_capture_on_commit_callbacks,
    ) -> None:
        document = DocumentFactory(storage_path=invoices)
        with django_capture_on_commit_callbacks(execute=True):
            response = self.patch(
                admin_client,
                invoices,
                path="Finance/{{ title }}",
                location="source",
                drive=drive.pk,
            )
        assert response.status_code == 200, response.content
        assert response.json()["path"] == "Finance/{{ title }}"
        assert response.json()["drive_name"] == "Business"
        # one update, after both were saved
        update_documents.assert_called_once()
        assert update_documents.call_args.kwargs["kwargs"] == {
            "document_ids": [document.pk],
        }
        update_documents.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            self.patch(admin_client, invoices, location="source", drive=drive.pk)
        update_documents.assert_not_called()  # nothing changed

    def test_back_to_paperless(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        invoices: StoragePath,
    ) -> None:
        point_to(invoices, drive)
        response = self.patch(admin_client, invoices, location="paperless")
        assert response.json()["location"] == "paperless"
        assert response.json()["drive"] is None

    @pytest.mark.parametrize(
        "data",
        [
            {"location": "source"},
            {"location": "source", "drive": None},
            {"location": "source", "drive": 10**6},
            {"location": "elsewhere"},
            {"path": "{{ unknown_variable.x }}"},
        ],
    )
    def test_invalid(
        self,
        admin_client: APIClient,
        invoices: StoragePath,
        data: dict[str, Any],
    ) -> None:
        assert self.patch(admin_client, invoices, **data).status_code == 400
        assert not StoragePathTarget.objects.exists()

    def test_drive_only_with_a_source(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        invoices: StoragePath,
    ) -> None:
        response = self.patch(
            admin_client,
            invoices,
            location="paperless",
            drive=drive.pk,
        )
        assert response.status_code == 400

    def test_source_of_somebody_else(
        self,
        editor: User,
        drive: SourceDrive,
        invoices: StoragePath,
    ) -> None:
        client = client_of(editor)
        assert client.get(f"{API}/storage-paths/").json()["drives"] == []
        response = self.patch(client, invoices, location="source", drive=drive.pk)
        assert response.status_code == 400
        # already pointing there: neither path nor location can be changed
        point_to(invoices, drive)
        for data in ({"location": "current"}, {"path": "X/{{ title }}"}):
            assert self.patch(client, invoices, **data).status_code == 403
        invoices.refresh_from_db()
        assert invoices.path == "Invoices/{{ title }}"

    def test_upstream_endpoint_protects_the_path(
        self,
        editor: User,
        drive: SourceDrive,
        invoices: StoragePath,
    ) -> None:
        client = client_of(editor)
        url = f"/api/storage_paths/{invoices.pk}/"

        def change(**data: Any) -> int:
            return client.patch(url, data, format="json").status_code

        assert change(path="A/{{ title }}") == 200
        point_to(invoices, drive)
        assert change(path="B/{{ title }}") == 403
        assert change(name="Renamed", path="A/{{ title }}") == 200
        type(drive.account).objects.update(owner=editor)
        assert change(path="B/{{ title }}") == 200
        target = StoragePathTarget.objects.get()
        assert target.drive == drive  # upstream clients keep the location

    def test_new_storage_path_of_an_app(self, admin_client: APIClient) -> None:
        response = admin_client.post(
            "/api/storage_paths/",
            {"name": "New", "path": "New/{{ title }}"},
            format="json",
        )
        assert response.status_code == 201
        assert "location" not in response.json()
        assert not StoragePathTarget.objects.exists()

    def test_permissions_on_the_storage_path(
        self,
        editor: User,
        invoices: StoragePath,
    ) -> None:
        client = client_of(UserFactory(username="nobody"))
        assert client.get(f"{API}/storage-paths/").status_code == 403
        assert self.patch(client, invoices).status_code == 403
        assert APIClient().get(f"{API}/storage-paths/").status_code in {401, 403}
        StoragePath.objects.update(owner=UserFactory(username="other"))
        client = client_of(editor)
        assert client.get(f"{API}/storage-paths/").json()["storage_paths"] == []
        assert self.patch(client, invoices, location="paperless").status_code == 404
        assign_perm("documents.view_storagepath", editor, invoices)
        assert len(client.get(f"{API}/storage-paths/").json()["storage_paths"]) == 1
        url = f"{API}/storage-paths/{invoices.pk}/"
        assert client.get(url).status_code == 200
        assert self.patch(client, invoices, location="paperless").status_code == 403


class TestRemovedSource:
    def test_storage_path_stays_marked(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        invoices: StoragePath,
    ) -> None:
        point_to(invoices, drive)
        drive.account.delete()  # cascades to the drive
        data = admin_client.get(f"{API}/storage-paths/{invoices.pk}/").json()
        assert data["location"] == "source"
        assert data["source_removed"] is True
        assert data["drive_name"] == "Business"
        assert data["path"] == "Invoices/{{ title }}"

    def test_everybody_may_repair_it(
        self,
        editor: User,
        invoices: StoragePath,
    ) -> None:
        point_to(invoices, None)
        response = client_of(editor).patch(
            f"{API}/storage-paths/{invoices.pk}/",
            {"location": "current"},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["source_removed"] is False


# --------------------------------------------------------------------------
# Update
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("business/Invoices/{{ title }}", ("business", "Invoices/{{ title }}")),
        ("/business//{{ title }}", ("business", "{{ title }}")),
        ("{{ correspondent }}/{{ title }}", None),
        ("{% if a %}x{% endif %}/{{ title }}", None),
        ("a{{ x }}/b", None),
        ("business", None),
        ("business/", None),
        ("", None),
    ],
)
def test_split_short_name(path: str, expected: tuple[str, str] | None) -> None:
    assert storage_paths.split_short_name(path) == expected


class TestReview:
    def test_suggestion_and_convert(
        self,
        admin_client: APIClient,
        drive: SourceDrive,
        editor: User,
    ) -> None:
        path = StoragePath.objects.create(name="X", path="business/A/{{ title }}")
        StoragePathTarget.objects.create(storage_path=path, review=Review.CANDIDATE)
        url = f"{API}/storage-paths/{path.pk}/"
        data = admin_client.get(url).json()
        assert data["review"] == "candidate"
        assert data["suggested_drive"] == drive.pk
        assert data["suggested_path"] == "A/{{ title }}"
        assert client_of(editor).get(url).json()["suggested_drive"] is None
        response = admin_client.patch(
            url,
            {"path": "A/{{ title }}", "location": "source", "drive": drive.pk},
            format="json",
        )
        assert response.json()["review"] == ""
        assert response.json()["suggested_drive"] is None

    def test_dismiss(self, admin_client: APIClient, drive: SourceDrive) -> None:
        path = StoragePath.objects.create(name="X", path="business/A/{{ title }}")
        StoragePathTarget.objects.create(storage_path=path, review=Review.CANDIDATE)
        response = admin_client.patch(
            f"{API}/storage-paths/{path.pk}/",
            {},
            format="json",
        )
        assert response.json()["review"] == ""
        assert response.json()["path"] == "business/A/{{ title }}"
        assert response.json()["location"] == "current"


BEFORE = [
    ("sources", "0011_convert_shared_documents"),
    ("sources_windows_agent", "0001_initial"),
]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("env", "modes", "paths"),
    [
        pytest.param(
            {},
            {"od": "read_only", "nas": "read_only", "pc": "read_only"},
            {
                "fixed": ("od/A/{{ title }}", "current", "candidate"),
                "computed": ("{{ correspondent }}/{{ title }}", None, None),
                "other": ("Archive/{{ title }}", None, None),
            },
            id="off",
        ),
        pytest.param(
            {"PAPERLESS_SOURCES_ONEDRIVE_UPLOAD": "true"},
            {"od": "read_only", "nas": "read_only", "pc": "read_only"},
            {"fixed": ("od/A/{{ title }}", "current", "candidate")},
            id="only-onedrive",
        ),
        pytest.param(
            {"PAPERLESS_SOURCES_UPLOAD_ENABLED": "true"},
            {
                "od": "read_only",
                "nas": "read_only",
                "pc": "upload_only",
                "pc2": "read_only",
            },
            {
                "fixed": ("A/{{ title }}", "source", "converted"),
                "computed": ("{{ correspondent }}/{{ title }}", None, None),
                "other": ("Archive/{{ title }}", None, None),
            },
            id="uploads",
        ),
        pytest.param(
            {
                "PAPERLESS_SOURCES_UPLOAD_ENABLED": "true",
                "PAPERLESS_SOURCES_ONEDRIVE_UPLOAD": "true",
            },
            {
                "od": "upload_only",
                "nas": "read_only",
                "pc": "upload_only",
                "pc2": "read_only",
            },
            {"fixed": ("A/{{ title }}", "source", "converted")},
            id="all-uploads",
        ),
    ],
)
def test_update_sets_modes_and_locations(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    modes: dict[str, str],
    paths: dict[str, tuple[str, str | None, str | None]],
) -> None:
    for name in (
        "PAPERLESS_SOURCES_UPLOAD_ENABLED",
        "PAPERLESS_SOURCES_ONEDRIVE_UPLOAD",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    executor.migrate(BEFORE)
    try:
        executor = MigrationExecutor(connection)
        apps = executor.loader.project_state(
            [*BEFORE, *(leaf for leaf in leaves if leaf[0] == "documents")],
        ).apps
        drives = {}
        for short_name, adapter in (
            ("od", "onedrive"),
            ("nas", "local"),
            ("pc", "windows_agent"),
            ("pc2", "windows_agent"),
        ):
            account = apps.get_model("sources", "SourceAccount").objects.create(
                adapter_type=adapter,
                name=short_name,
            )
            drives[short_name] = apps.get_model(
                "sources",
                "SourceDrive",
            ).objects.create(
                account=account,
                external_id=short_name,
                name=short_name,
                short_name=short_name,
            )
            if adapter == "windows_agent":
                device = apps.get_model(
                    "sources_windows_agent",
                    "AgentDevice",
                ).objects.create(account=account, device_id=short_name)
                apps.get_model("sources_windows_agent", "AgentShare").objects.create(
                    device=device,
                    share_id="s",
                    name="s",
                    drive=drives[short_name],
                    uploads_allowed=short_name == "pc",
                )
        old_path = apps.get_model("documents", "StoragePath").objects
        old_path.create(name="fixed", path="od/A/{{ title }}")
        old_path.create(name="computed", path="{{ correspondent }}/{{ title }}")
        old_path.create(name="other", path="Archive/{{ title }}")
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)

    found = dict(SourceDrive.objects.values_list("short_name", "mode"))
    assert {name: found[name] for name in modes} == modes
    for name, (path, location, review) in paths.items():
        storage_path = StoragePath.objects.get(name=name)
        target = storage_paths.target_of(storage_path)
        assert storage_path.path == path
        assert (target.location if target else None) == location
        assert (target.review if target else None) == review
        if location == "source":
            assert target.drive.short_name == "od"
            assert target.original_path == "od/A/{{ title }}"


def test_obsolete_variables_are_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAPERLESS_SOURCES_UPLOAD_ENABLED", raising=False)
    monkeypatch.delenv("PAPERLESS_SOURCES_ONEDRIVE_UPLOAD", raising=False)
    monkeypatch.delenv("PAPERLESS_SOURCES_UPLOAD_APPROVAL", raising=False)
    assert checks.obsolete_settings_check() == []
    monkeypatch.setenv("PAPERLESS_SOURCES_UPLOAD_APPROVAL", "manual")
    (warning,) = checks.obsolete_settings_check()
    assert warning.id == "sources.W001"
    assert "UPLOAD_APPROVAL" in warning.msg
