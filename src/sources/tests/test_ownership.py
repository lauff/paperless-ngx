"""Owner and permissions of sources, passed on to documents (#179)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from guardian.models import GroupObjectPermission
from guardian.models import UserObjectPermission
from rest_framework import status

from documents.data_models import DocumentMetadataOverrides
from documents.models import Document
from documents.models import Workflow
from documents.models import WorkflowAction
from documents.models import WorkflowTrigger
from documents.permissions import get_permission_grantees
from documents.permissions import set_permissions_for_objects
from documents.tasks import consume_file
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import UserFactory
from sources import ownership
from sources import tasks
from sources.consumer import LocationSpec
from sources.duplicates import store_location
from sources.indexer import IndexingHandler
from sources.models import DocumentLocation
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.registry import registry
from sources.testing.dummy import DummyAdapter
from sources.testing.dummy import DummyBackend
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.contrib.auth.models import User
    from pytest_mock import MockerFixture
    from rest_framework.test import APIClient

    from paperless_testing.dirs import PaperlessDirs
    from sources.adapters import SourceItem

pytestmark = pytest.mark.django_db

SAMPLES = Path(__file__).resolve().parents[2] / "documents" / "tests" / "samples"
API = "/api/sources"


def spec_for(drive: SourceDrive, external_id: str = "f1", **kwargs) -> LocationSpec:
    return LocationSpec(
        drive_id=drive.pk,
        path=kwargs.pop("path", f"/{external_id}.pdf"),
        external_id=external_id,
        **kwargs,
    )


def grants(obj: Any) -> dict[str, dict[str, list[int]]]:
    return get_permission_grantees(type(obj), [obj.pk])[obj.pk]


def users(view: list[int] = (), change: list[int] = ()) -> dict[str, Any]:
    return {
        "view": {"users": list(view), "groups": []},
        "change": {"users": list(change), "groups": []},
    }


@pytest.fixture
def owner() -> User:
    return UserFactory(username="owner")


@pytest.fixture
def second() -> User:
    return UserFactory(username="second")


@pytest.fixture
def reader() -> User:
    return UserFactory(username="reader")


@pytest.fixture
def group() -> Group:
    return Group.objects.create(name="family")


@pytest.fixture
def account(owner: User) -> SourceAccount:
    return SourceAccountFactory(name="Account", owner=owner)


@pytest.fixture
def drive(account: SourceAccount) -> SourceDrive:
    return SourceDriveFactory(account=account, name="Drive")


@pytest.fixture
def index_task(mocker: MockerFixture):
    return mocker.patch("sources.tasks.index_permissions.delay")


class TestSettings:
    def test_drive_inherits_until_it_has_its_own(
        self,
        drive: SourceDrive,
        account: SourceAccount,
        owner: User,
        second: User,
        reader: User,
    ) -> None:
        ownership.save_permissions(
            account,
            owner_id=owner.pk,
            grants=users(view=[reader.pk]),
        )
        assert ownership.document_permissions(drive).owner_id == owner.pk
        assert ownership.document_permissions(drive).grants == users([reader.pk])

        ownership.save_permissions(drive, owner_id=second.pk, grants=users())
        assert ownership.document_permissions(drive).owner_id == second.pk
        assert ownership.document_permissions(drive).grants == users()

        ownership.inherit_permissions(drive)
        drive.refresh_from_db()
        assert drive.owner is None
        assert ownership.document_permissions(drive).owner_id == owner.pk

    def test_explicitly_no_owner(self, drive: SourceDrive) -> None:
        ownership.save_permissions(drive, owner_id=None, grants=users())
        assert ownership.document_permissions(drive).owner_id is None

    def test_unconfirmed_account_passes_nothing_on(
        self,
        drive: SourceDrive,
        account: SourceAccount,
        owner: User,
    ) -> None:
        account.permissions_confirmed = False
        account.save()
        overrides = DocumentMetadataOverrides()
        ownership.set_initial_permissions(overrides, drive)
        assert overrides == DocumentMetadataOverrides()
        # a drive's own setting is a confirmation
        ownership.save_permissions(drive, owner_id=owner.pk, grants=users())
        assert ownership.document_permissions(drive).owner_id == owner.pk

    def test_deleting_the_user_leaves_the_source_without_owner(
        self,
        drive: SourceDrive,
        account: SourceAccount,
        owner: User,
        second: User,
    ) -> None:
        ownership.save_permissions(drive, owner_id=second.pk, grants=users([owner.pk]))
        second.delete()
        owner.delete()
        for source in (account, drive):
            source.refresh_from_db()
            assert source.owner is None
        assert ownership.document_permissions(drive).grants == users()

    def test_grants_are_deleted_with_the_source(
        self,
        drive: SourceDrive,
        account: SourceAccount,
        reader: User,
        group: Group,
    ) -> None:
        for source in (account, drive):
            ownership.save_permissions(
                source,
                owner_id=None,
                grants={
                    "view": {"users": [reader.pk], "groups": [group.pk]},
                    "change": {"users": [], "groups": []},
                },
            )
        assert UserObjectPermission.objects.count() == 2
        account.delete()
        assert not UserObjectPermission.objects.exists()
        assert not GroupObjectPermission.objects.exists()


class TestSharing:
    @pytest.fixture
    def other_drive(self, second: User, reader: User, group: Group) -> SourceDrive:
        account = SourceAccountFactory(name="Other", owner=second)
        ownership.save_permissions(
            account,
            owner_id=second.pk,
            grants={
                "view": {"users": [reader.pk], "groups": []},
                "change": {"users": [], "groups": [group.pk]},
            },
        )
        return SourceDriveFactory(account=account, name="Other")

    def test_second_source_gets_access_and_owner_stays(
        self,
        drive: SourceDrive,
        other_drive: SourceDrive,
        owner: User,
        second: User,
        reader: User,
        group: Group,
        index_task,
        django_capture_on_commit_callbacks,
    ) -> None:
        document = DocumentFactory(owner=owner)
        DocumentLocationFactory(document=document, drive=drive)
        with django_capture_on_commit_callbacks(execute=True):
            store_location(document, spec_for(other_drive))
        document.refresh_from_db()
        assert document.owner == owner
        assert grants(document) == {
            "view": {
                "users": sorted([second.pk, reader.pk]),
                "groups": [group.pk],
            },
            "change": {"users": [second.pk], "groups": [group.pk]},
        }
        index_task.assert_called_once_with([document.pk])

    def test_not_again_for_a_known_file(
        self,
        other_drive: SourceDrive,
        owner: User,
    ) -> None:
        document = DocumentFactory(owner=owner)
        store_location(document, spec_for(other_drive))
        set_permissions_for_objects(
            {
                "view": {"users": [], "groups": []},
                "change": {"users": [], "groups": []},
            },
            Document,
            [document.pk],
        )
        store_location(document, spec_for(other_drive, path="/moved.pdf"))
        assert grants(document) == users()

    def test_document_without_owner_stays_so(self, other_drive: SourceDrive) -> None:
        document = DocumentFactory(owner=None)
        store_location(document, spec_for(other_drive))
        document.refresh_from_db()
        assert document.owner is None

    def test_same_owner_needs_no_permission(
        self,
        drive: SourceDrive,
        owner: User,
        index_task,
        django_capture_on_commit_callbacks,
    ) -> None:
        document = DocumentFactory(owner=owner)
        with django_capture_on_commit_callbacks(execute=True):
            store_location(document, spec_for(drive))
        assert grants(document) == users()
        index_task.assert_not_called()

    def test_kept_when_the_file_is_gone(
        self,
        drive: SourceDrive,
        other_drive: SourceDrive,
        owner: User,
        second: User,
    ) -> None:
        document = DocumentFactory(owner=owner)
        DocumentLocationFactory(document=document, drive=drive)
        location = store_location(document, spec_for(other_drive))
        IndexingHandler(other_drive, adapter=DummyAdapter(other_drive))._remove(
            location,
        )
        assert second.pk in grants(document)["change"]["users"]

    def test_restored_from_the_trash(
        self,
        other_drive: SourceDrive,
        owner: User,
        second: User,
    ) -> None:
        document = DocumentFactory(owner=owner)
        document.delete()
        store_location(document, spec_for(other_drive))
        document = Document.objects.get(pk=document.pk)
        assert document.owner == owner
        assert grants(document)["change"]["users"] == [second.pk]


class OwnershipAdapter(DummyAdapter):
    type_key = "dummy-ownership"
    backends: dict[int, DummyBackend] = {}

    @property
    def backend(self) -> DummyBackend:
        return self.backends.setdefault(self.drive.pk, DummyBackend())


class TestIndexing:
    """Through the indexer and the real consumer."""

    @pytest.fixture(autouse=True)
    def _setup(
        self,
        paperless_dirs: PaperlessDirs,
    ) -> Iterator[None]:
        registry.register(OwnershipAdapter)
        OwnershipAdapter.backends = {}
        yield
        registry.unregister(OwnershipAdapter.type_key)

    @pytest.fixture
    def drives(self, owner: User, second: User) -> list[SourceDrive]:
        return [
            SourceDriveFactory(
                name=user.username,
                account=SourceAccountFactory(
                    name=user.username,
                    owner=user,
                    adapter_type=OwnershipAdapter.type_key,
                ),
            )
            for user in (owner, second)
        ]

    def item(self, drive: SourceDrive, sample: str = "simple.png") -> SourceItem:
        content = (SAMPLES / sample).read_bytes()
        backend = OwnershipAdapter.backends.setdefault(drive.pk, DummyBackend())
        external_id = backend.create(f"/{sample}", content)
        return backend.item(backend.files[external_id])

    def consume(self, drive: SourceDrive, item: SourceItem, **kwargs) -> None:
        IndexingHandler(
            drive,
            dispatch=lambda doc, overrides: consume_file(doc, overrides),
        )._queue(item, spec_for(drive, item.external_id, path=item.path), **kwargs)

    def test_new_document(
        self,
        drives: list[SourceDrive],
        owner: User,
        reader: User,
    ) -> None:
        ownership.save_permissions(
            drives[0].account,
            owner_id=owner.pk,
            grants=users(view=[reader.pk]),
        )
        self.consume(drives[0], self.item(drives[0]))
        document = Document.objects.get()
        assert document.owner == owner
        assert grants(document) == users(view=[reader.pk])

    def test_same_file_of_a_second_user(
        self,
        drives: list[SourceDrive],
        owner: User,
        second: User,
    ) -> None:
        for drive in drives:
            self.consume(drive, self.item(drive))
        document = Document.objects.get()
        assert DocumentLocation.objects.filter(document=document).count() == 2
        assert document.owner == owner
        assert grants(document) == users([second.pk], [second.pk])

    def test_workflow_replaces_the_owner(
        self,
        drives: list[SourceDrive],
        owner: User,
        second: User,
        reader: User,
    ) -> None:
        ownership.save_permissions(
            drives[0].account,
            owner_id=owner.pk,
            grants=users(view=[reader.pk]),
        )
        trigger = WorkflowTrigger.objects.create(
            type=WorkflowTrigger.WorkflowTriggerType.CONSUMPTION,
            filter_path="*",
        )
        assign = WorkflowAction.objects.create(assign_owner=second)
        workflow = Workflow.objects.create(name="w", order=0)
        workflow.triggers.add(trigger)
        workflow.actions.add(assign)
        self.consume(drives[0], self.item(drives[0]))
        document = Document.objects.get()
        assert document.owner == second
        # the source's owner does not get in through the back door
        assert grants(document) == users(view=[reader.pk])

    def test_split_copy_belongs_to_its_source(
        self,
        drives: list[SourceDrive],
        owner: User,
        second: User,
    ) -> None:
        for drive in drives:
            self.consume(drive, self.item(drive))
        old = Document.objects.get()
        location = DocumentLocation.objects.get(drive=drives[1])
        changed = self.item(drives[1], "simple.jpg")
        IndexingHandler(
            drives[1],
            dispatch=lambda doc, overrides: consume_file(doc, overrides),
        )._queue(
            changed,
            spec_for(drives[1], changed.external_id, location_id=location.pk),
            overrides=DocumentMetadataOverrides.from_document(old),
        )
        new = Document.objects.exclude(pk=old.pk).get()
        assert new.owner == second
        assert grants(new) == users()
        old.refresh_from_db()
        assert old.owner == owner

    def test_new_version_keeps_owner_and_permissions(
        self,
        drives: list[SourceDrive],
        reader: User,
    ) -> None:
        self.consume(drives[0], self.item(drives[0]))
        document = Document.objects.get()
        Document.objects.filter(pk=document.pk).update(owner=reader)
        location = DocumentLocation.objects.get()
        changed = self.item(drives[0], "simple.jpg")
        IndexingHandler(
            drives[0],
            dispatch=lambda doc, overrides: consume_file(doc, overrides),
        )._queue(
            changed,
            spec_for(drives[0], changed.external_id, location_id=location.pk),
            root_document_id=document.pk,
        )
        assert Document.objects.filter(root_document=document).count() == 1
        document.refresh_from_db()
        assert document.owner == reader
        assert grants(document) == users()


class TestApply:
    @pytest.fixture
    def documents(
        self,
        drive: SourceDrive,
        owner: User,
        second: User,
    ) -> dict[str, Document]:
        docs = {
            "unowned": DocumentFactory(owner=None),
            "own": DocumentFactory(owner=owner),
            "foreign": DocumentFactory(owner=second),
        }
        for doc in docs.values():
            DocumentLocationFactory(document=doc, drive=drive)
        docs["elsewhere"] = DocumentFactory(owner=None)
        docs["gone"] = DocumentFactory(owner=None)
        DocumentLocationFactory(
            document=docs["gone"],
            drive=drive,
            status=DocumentLocation.Status.DELETED,
        )
        return docs

    def test_by_an_admin(
        self,
        account: SourceAccount,
        drive: SourceDrive,
        documents: dict[str, Document],
        admin_user: User,
        owner: User,
        second: User,
        reader: User,
        index_task,
        django_capture_on_commit_callbacks,
    ) -> None:
        set_permissions_for_objects(
            users(view=[second.pk]),
            Document,
            [documents["own"].pk],
        )
        ownership.save_permissions(
            account,
            owner_id=owner.pk,
            grants=users(view=[reader.pk]),
        )
        with django_capture_on_commit_callbacks(execute=True):
            assert tasks.apply_permissions([drive.pk], admin_user.pk) == 3
        for doc in documents.values():
            doc.refresh_from_db()
        assert documents["unowned"].owner == owner
        assert documents["foreign"].owner == second
        assert documents["elsewhere"].owner is None
        assert documents["gone"].owner is None
        assert grants(documents["unowned"]) == users([reader.pk])
        assert grants(documents["own"]) == users(sorted([second.pk, reader.pk]))
        assert grants(documents["foreign"]) == users(
            sorted([owner.pk, reader.pk]),
            [owner.pk],
        )
        assert grants(documents["elsewhere"]) == users()
        assert len(index_task.call_args.args[0]) == 3

    def test_by_the_owner_leaves_others_alone(
        self,
        drive: SourceDrive,
        documents: dict[str, Document],
        owner: User,
        index_task,
    ) -> None:
        assert tasks.apply_permissions([drive.pk], owner.pk) == 2
        documents["unowned"].refresh_from_db()
        assert documents["unowned"].owner == owner
        assert grants(documents["foreign"]) == users()

    def test_not_for_sources_of_others(
        self,
        drive: SourceDrive,
        documents: dict[str, Document],
        second: User,
    ) -> None:
        assert tasks.apply_permissions([drive.pk], second.pk) == 0
        assert tasks.apply_permissions([drive.pk], 999999) == 0

    def test_nothing_while_unconfirmed(
        self,
        account: SourceAccount,
        drive: SourceDrive,
        documents: dict[str, Document],
        admin_user: User,
    ) -> None:
        SourceAccount.objects.update(permissions_confirmed=False)
        assert tasks.apply_permissions([drive.pk], admin_user.pk) == 0

    def test_index_task(
        self,
        paperless_dirs: PaperlessDirs,
        documents: dict[str, Document],
        second: User,
    ) -> None:
        tasks.index_permissions([documents["own"].pk, 999999])


class TestApi:
    @pytest.fixture
    def foreign_drive(self, second: User) -> SourceDrive:
        return SourceDriveFactory(
            name="Foreign",
            external_id="/secret/path",
            account=SourceAccountFactory(name="Foreign account", owner=second),
        )

    @pytest.fixture
    def client(self, rest_api_client: APIClient, owner: User) -> APIClient:
        rest_api_client.force_authenticate(user=owner)
        return rest_api_client

    @pytest.fixture
    def admin(self, admin_client: APIClient) -> APIClient:
        return admin_client

    @staticmethod
    def url(source: SourceAccount | SourceDrive) -> str:
        kind = "accounts" if isinstance(source, SourceAccount) else "drives"
        return f"{API}/{kind}/{source.pk}/permissions/"

    def test_admin_reads_and_writes(
        self,
        admin: APIClient,
        account: SourceAccount,
        drive: SourceDrive,
        owner: User,
        second: User,
        reader: User,
        group: Group,
    ) -> None:
        account.permissions_confirmed = False
        account.save()
        DocumentLocationFactory(document=DocumentFactory(owner=None), drive=drive)
        DocumentLocationFactory(document=DocumentFactory(owner=second), drive=drive)
        assert admin.get(self.url(account)).json() == {
            "owner": owner.pk,
            "permissions": users(),
            "confirmed": False,
            "can_change_owner": True,
            "can_apply": True,
            "documents": 2,
            "documents_without_owner": 1,
        }
        response = admin.patch(
            self.url(account),
            {
                "owner": second.pk,
                "set_permissions": {
                    "view": {"users": [reader.pk], "groups": [group.pk]},
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["owner"] == second.pk
        assert response.json()["confirmed"] is True
        assert response.json()["permissions"]["view"] == {
            "users": [reader.pk],
            "groups": [group.pk],
        }
        listed = admin.get(f"{API}/drives/").json()[0]
        assert listed["inherit_permissions"] is True
        assert (listed["owner"], listed["owner_name"]) == (second.pk, "second")
        assert admin.get(f"{API}/accounts/").json()[0]["owner_name"] == "second"

    def test_drive_overrides_and_inherits_again(
        self,
        admin: APIClient,
        account: SourceAccount,
        drive: SourceDrive,
        owner: User,
        reader: User,
    ) -> None:
        ownership.save_permissions(
            account,
            owner_id=owner.pk,
            grants=users([reader.pk]),
        )
        # starts from the account's settings
        data = admin.patch(self.url(drive), {"inherit": False}, format="json").json()
        assert data["inherit"] is False
        assert data["owner"] == owner.pk
        assert data["permissions"] == users([reader.pk])
        data = admin.patch(self.url(drive), {"owner": None}, format="json").json()
        assert data["owner"] is None
        assert data["permissions"] == users([reader.pk])
        assert admin.get(self.url(account)).json()["documents"] == 0
        data = admin.patch(self.url(drive), {"inherit": True}, format="json").json()
        assert data["inherit"] is True
        assert data["owner"] == owner.pk

    @pytest.mark.parametrize(
        "data",
        [
            {"owner": 999999},
            {"set_permissions": {"view": {"users": [999999]}}},
            {"set_permissions": {"delete": {"users": []}}},
        ],
    )
    def test_invalid(
        self,
        admin: APIClient,
        account: SourceAccount,
        data: dict[str, Any],
    ) -> None:
        response = admin.patch(self.url(account), data, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_inherit_conflicts(
        self,
        admin: APIClient,
        account: SourceAccount,
        drive: SourceDrive,
    ) -> None:
        for source, data in (
            (account, {"inherit": True}),
            (drive, {"owner": None}),
            (drive, {"inherit": True, "set_permissions": {}}),
        ):
            response = admin.patch(self.url(source), data, format="json")
            assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_being_removed(self, admin: APIClient, drive: SourceDrive) -> None:
        from django.utils import timezone

        SourceDrive.objects.update(removal_requested_at=timezone.now())
        response = admin.patch(self.url(drive), {"inherit": False}, format="json")
        assert response.status_code == status.HTTP_409_CONFLICT

    def test_owner_sees_only_their_own(
        self,
        client: APIClient,
        account: SourceAccount,
        drive: SourceDrive,
        foreign_drive: SourceDrive,
    ) -> None:
        accounts = client.get(f"{API}/accounts/").json()
        drives = client.get(f"{API}/drives/").json()
        assert [a["id"] for a in accounts] == [account.pk]
        assert [d["id"] for d in drives] == [drive.pk]
        assert "external_id" not in drives[0]
        assert "has_credentials" not in accounts[0]
        body = client.get(f"{API}/status/").json()
        assert body["has_sources"] is True
        assert [d["id"] for d in body["drives"]] == [drive.pk]
        for source in (foreign_drive, foreign_drive.account):
            assert client.get(self.url(source)).status_code == 404
            response = client.patch(self.url(source), {}, format="json")
            assert response.status_code == 404

    def test_owner_of_a_single_drive(
        self,
        client: APIClient,
        foreign_drive: SourceDrive,
        owner: User,
    ) -> None:
        sibling = SourceDriveFactory(account=foreign_drive.account, name="Sibling")
        ownership.save_permissions(foreign_drive, owner_id=owner.pk, grants=users())
        assert client.get(f"{API}/accounts/").json() == []
        drives = client.get(f"{API}/drives/").json()
        assert [d["id"] for d in drives] == [foreign_drive.pk]
        assert drives[0]["account_name"] == ""
        body = client.get(f"{API}/status/").json()
        assert body["drives"][0]["account_name"] == ""
        assert client.get(self.url(sibling)).status_code == 404
        # inheriting would hand it back to the owner of the account
        response = client.patch(
            self.url(foreign_drive),
            {"inherit": True},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_owner_of_the_account_manages_a_drive_of_somebody_else(
        self,
        client: APIClient,
        drive: SourceDrive,
        second: User,
        reader: User,
    ) -> None:
        ownership.save_permissions(drive, owner_id=second.pk, grants=users())
        response = client.patch(
            self.url(drive),
            {"set_permissions": users([reader.pk])},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["owner"] == second.pk

    def test_owner_changes_permissions_but_not_the_owner(
        self,
        client: APIClient,
        account: SourceAccount,
        owner: User,
        second: User,
        reader: User,
    ) -> None:
        response = client.patch(
            self.url(account),
            {"owner": owner.pk, "set_permissions": users([reader.pk])},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["can_change_owner"] is False
        for new_owner in (second.pk, None):
            response = client.patch(
                self.url(account),
                {"owner": new_owner},
                format="json",
            )
            assert response.status_code == status.HTTP_403_FORBIDDEN
        account.refresh_from_db()
        assert account.owner == owner

    def test_view_or_change_permission_gives_no_access(
        self,
        client: APIClient,
        foreign_drive: SourceDrive,
        owner: User,
        second: User,
    ) -> None:
        for source in (foreign_drive, foreign_drive.account):
            ownership.save_permissions(
                source,
                owner_id=second.pk,
                grants=users([owner.pk], [owner.pk]),
            )
            assert client.get(self.url(source)).status_code == 404
        assert client.get(f"{API}/status/").json()["has_sources"] is False

    def test_owner_cannot_use_anything_else(
        self,
        client: APIClient,
        account: SourceAccount,
        drive: SourceDrive,
    ) -> None:
        acc, drv = f"{API}/accounts/{account.pk}/", f"{API}/drives/{drive.pk}/"
        requests = [
            ("post", f"{API}/accounts/"),
            ("patch", acc),
            ("put", acc),
            ("delete", acc),
            ("get", f"{acc}removal/"),
            ("get", f"{acc}available-drives/"),
            ("get", f"{acc}folders/"),
            ("post", f"{API}/accounts/connect/"),
            ("post", f"{API}/accounts/admin-consent/"),
            ("post", f"{API}/drives/"),
            ("patch", drv),
            ("put", drv),
            ("delete", drv),
            ("get", f"{drv}removal/"),
            ("post", f"{drv}sync/"),
            ("post", f"{drv}retry-failed/"),
            ("get", f"{drv}problems/"),
            ("get", f"{drv}problems/summary/"),
            ("post", f"{drv}problems/retry/"),
            ("post", f"{drv}problems/ignore/"),
            ("get", f"{drv}rules/"),
            ("put", f"{drv}rules/"),
            ("post", f"{drv}rules/preview/"),
            ("post", f"{API}/drives/preview/"),
            ("get", f"{API}/drives/default-rules/"),
            ("get", f"{API}/rules/"),
            ("post", f"{API}/rules/"),
            ("post", f"{API}/rules/test/"),
            ("get", f"{API}/ignored/"),
            ("post", f"{API}/ignored/"),
            ("get", f"{API}/adapters/"),
            ("get", f"{API}/oauth/callback/"),
            ("get", f"{API}/agent/devices/"),
            ("get", f"{API}/agent/shares/"),
            ("post", f"{API}/agent/pairing-codes/"),
        ]
        for method, url in requests:
            response = getattr(client, method)(url, {}, format="json")
            assert response.status_code == status.HTTP_403_FORBIDDEN, (method, url)

    def test_apply_needs_permission_to_change_documents(
        self,
        client: APIClient,
        account: SourceAccount,
        drive: SourceDrive,
        owner: User,
        mocker: MockerFixture,
        django_capture_on_commit_callbacks,
    ) -> None:
        delay = mocker.patch("sources.views.apply_permissions.delay")
        body = {"apply_to_documents": True}
        response = client.patch(self.url(account), body, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        owner.user_permissions.add(Permission.objects.get(codename="change_document"))
        owner = type(owner).objects.get(pk=owner.pk)  # permission cache
        client.force_authenticate(user=owner)
        with django_capture_on_commit_callbacks(execute=True):
            response = client.patch(self.url(account), body, format="json")
        assert response.status_code == status.HTTP_200_OK
        delay.assert_called_once_with([drive.pk], owner.pk)

    def test_filter_options_hide_sources_of_others(
        self,
        client: APIClient,
        drive: SourceDrive,
        foreign_drive: SourceDrive,
        owner: User,
        second: User,
    ) -> None:
        owner.user_permissions.add(Permission.objects.get(codename="view_document"))
        document = DocumentFactory(owner=second)
        DocumentLocationFactory(document=document, drive=foreign_drive)
        url = f"{API}/filter-options/"
        assert [d["id"] for d in client.get(url).json()] == [drive.pk]
        set_permissions_for_objects(users([owner.pk]), Document, [document.pk])
        ids = {d["id"] for d in client.get(url).json()}
        assert ids == {drive.pk, foreign_drive.pk}
