"""Automatic and fixed storage paths of documents (#214)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from auditlog.models import LogEntry
from django.contrib.auth.models import Permission
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from guardian.shortcuts import assign_perm

from documents.bulk_operations import execute_bulk_operation
from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.data_models import DocumentSource
from documents.models import CustomField
from documents.models import Document
from documents.models import MatchingModel
from documents.models import StoragePath
from documents.models import Workflow
from documents.models import WorkflowAction
from documents.models import WorkflowTrigger
from documents.tasks import consume_file
from paperless_testing.factories import CorrespondentFactory
from paperless_testing.factories import CustomFieldFactory
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import TagFactory
from paperless_testing.factories import UserFactory
from sources import storage_assignment
from sources import storage_rules
from sources import tasks
from sources.models import StoragePathAssignment
from sources.models import StoragePathRule
from sources.tests.test_storage_rules import ALWAYS
from sources.tests.test_storage_rules import LEARNED
from sources.tests.test_storage_rules import FakeClassifier
from sources.tests.test_storage_rules import make_path
from sources.tests.test_storage_rules import text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.contrib.auth.models import User
    from rest_framework.test import APIClient

    from paperless_testing.dirs import PaperlessDirs
    from sources.testing.cloud import Cloud

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("paperless_dirs"),
]

SAMPLES = Path(__file__).resolve().parents[2] / "documents" / "tests" / "samples"
API = "/api/sources"
Trigger = WorkflowTrigger.WorkflowTriggerType


@pytest.fixture
def later() -> Iterator[mock.Mock]:
    """Documents that need the classifier are left to this task."""
    with mock.patch.object(tasks.assign_storage_paths, "delay") as delay:
        yield delay


@pytest.fixture
def tax() -> StoragePath:
    return make_path("Tax", {"title": text("tax")})


@pytest.fixture
def house() -> StoragePath:
    return make_path("House", {"title": text("house")})


def patch(client: APIClient, document: Document, **values: Any) -> Document:
    response = client.patch(f"/api/documents/{document.pk}/", values, format="json")
    assert response.status_code == 200, response.content
    return Document.objects.get(pk=document.pk)


def reload(client: APIClient, user: User) -> None:
    """Forget the cached permissions of the user."""
    client.force_authenticate(user=type(user).objects.get(pk=user.pk))


def state(document: Document) -> tuple[str | None, bool]:
    document = Document.objects.get(pk=document.pk)
    path = document.storage_path
    return (path.name if path else None, storage_assignment.is_automatic(document))


def make_workflow(trigger_type: int, **action: Any) -> Workflow:
    workflow = Workflow.objects.create(name=f"W{Workflow.objects.count()}")
    workflow.triggers.add(WorkflowTrigger.objects.create(type=trigger_type))
    workflow.actions.add(WorkflowAction.objects.create(**action))
    return workflow


@pytest.mark.usefixtures("tax", "house")
class TestEveryChange:
    def test_title(self, admin_client: APIClient) -> None:
        document = DocumentFactory(title="x")
        patch(admin_client, document, title="tax")
        assert state(document) == ("Tax", True)
        patch(admin_client, document, title="house")
        assert state(document) == ("House", True)

    def test_no_rule_applies(self, admin_client: APIClient) -> None:
        document = DocumentFactory(title="x")
        patch(admin_client, document, title="y")
        assert state(document) == (None, True)
        patch(admin_client, document, title="tax")
        patch(admin_client, document, title="y")
        assert state(document) == ("Tax", True)
        patch(admin_client, document, title="house")
        assert state(document) == ("House", True)

    def test_other_values(self, admin_client: APIClient) -> None:
        correspondent, tag = CorrespondentFactory(), TagFactory()
        field = CustomFieldFactory(data_type=CustomField.FieldDataType.STRING)
        make_path(
            "Correspondent",
            {"correspondents": {"match": "any", "ids": [correspondent.pk]}},
        )
        make_path("Tag", {"tags": {"any": [tag.pk]}})
        make_path("Field", {"custom_fields": f'[{field.pk}, "exact", "a"]'})
        document = DocumentFactory(title="x")
        patch(
            admin_client,
            document,
            custom_fields=[{"field": field.pk, "value": "a"}],
        )
        assert state(document) == ("Field", True)
        patch(admin_client, document, tags=[tag.pk])
        assert state(document) == ("Tag", True)
        patch(admin_client, document, correspondent=correspondent.pk)
        assert state(document) == ("Correspondent", True)

    @pytest.mark.parametrize("operation", ["add_tag", "modify_tags"])
    def test_bulk_edit(self, admin_user: User, operation: str) -> None:
        tag = TagFactory()
        make_path("Tag", {"tags": {"any": [tag.pk]}})
        documents = DocumentFactory.create_batch(2, title="x")
        execute_bulk_operation(
            operation,
            [document.pk for document in documents],
            {"tag": tag.pk}
            if operation == "add_tag"
            else {"add_tags": [tag.pk], "remove_tags": []},
            admin_user.pk,
        )
        assert [state(document) for document in documents] == [("Tag", True)] * 2

    def test_history_and_modified(self, admin_client: APIClient) -> None:
        document = DocumentFactory(title="x")
        before = document.modified
        patch(admin_client, document, title="tax")
        entry = LogEntry.objects.get_for_object(document).first()
        assert entry.additional_data["reason"] == "Storage path rule"
        assert set(entry.changes) == {"storage_path"}
        document.refresh_from_db()
        assert document.modified > before

    def test_broken_rule_does_not_break_the_edit(
        self,
        admin_client: APIClient,
    ) -> None:
        document = DocumentFactory(title="x")
        with mock.patch(
            "sources.storage_assignment.Rules",
            side_effect=RuntimeError("broken"),
        ):
            patch(admin_client, document, title="tax")
        assert state(document) == (None, True)

    def test_files_move(self, cloud: Cloud, admin_client: APIClient) -> None:
        path = cloud.storage_path("Bills/{{ title }}")
        storage_rules.change(
            path,
            {"enabled": True, "filter": {"title": text("bill")}},
        )
        document = cloud.indexed("/x.pdf", title="x")
        cloud.work()
        assert cloud.paths == ["/x.pdf"]
        patch(admin_client, document, title="bill")
        cloud.work()
        assert cloud.paths == ["/Bills/bill.pdf"]


@pytest.mark.usefixtures("tax", "house")
class TestInbox:
    def test_waits_for_the_tag(self, admin_client: APIClient) -> None:
        inbox = TagFactory(is_inbox_tag=True)
        document = DocumentFactory(title="x")
        document.tags.add(inbox)
        patch(admin_client, document, title="tax")
        assert state(document) == (None, True)
        shown = admin_client.get(f"{API}/documents/{document.pk}/storage-path/").json()
        assert shown["waiting"] is True
        assert shown["result_name"] == "Tax"
        assert shown["storage_path"] is None
        patch(admin_client, document, tags=[])
        assert state(document) == ("Tax", True)

    def test_set_by_hand_meanwhile(
        self,
        admin_client: APIClient,
        house: StoragePath,
    ) -> None:
        document = DocumentFactory(title="tax")
        document.tags.add(TagFactory(is_inbox_tag=True))
        patch(admin_client, document, storage_path=house.pk)
        assert state(document) == ("House", False)
        patch(admin_client, document, remove_inbox_tags=True)
        assert state(document) == ("House", False)


class TestFixed:
    def test_by_hand(
        self,
        admin_client: APIClient,
        tax: StoragePath,
        house: StoragePath,
    ) -> None:
        document = DocumentFactory(title="tax")
        patch(admin_client, document, storage_path=house.pk)
        assert state(document) == ("House", False)
        patch(admin_client, document, title="tax 2")
        assert state(document) == ("House", False)

    def test_none_by_hand(self, admin_client: APIClient, tax: StoragePath) -> None:
        document = DocumentFactory(title="x")
        patch(admin_client, document, title="tax")
        patch(admin_client, document, storage_path=None)
        assert state(document) == (None, False)
        patch(admin_client, document, title="tax 2")
        assert state(document) == (None, False)

    @pytest.mark.usefixtures("house")
    def test_unchanged_value_does_not_count(
        self,
        admin_client: APIClient,
        tax: StoragePath,
    ) -> None:
        """Apps send every value back."""
        document = DocumentFactory(title="x")
        patch(admin_client, document, title="tax", storage_path=None)
        assert state(document) == ("Tax", True)
        patch(admin_client, document, title="house", storage_path=tax.pk)
        assert state(document) == ("House", True)

    def test_bulk_edit(self, admin_user: User, tax: StoragePath) -> None:
        document = DocumentFactory(title="x")
        execute_bulk_operation(
            "set_storage_path",
            [document.pk],
            {"storage_path": tax.pk},
            admin_user.pk,
        )
        assert state(document) == ("Tax", False)

    def test_workflow(
        self,
        admin_client: APIClient,
        tax: StoragePath,
        house: StoragePath,
    ) -> None:
        make_workflow(Trigger.DOCUMENT_UPDATED, assign_storage_path=house)
        document = DocumentFactory(title="x")
        patch(admin_client, document, title="tax")
        assert state(document) == ("House", False)

    def test_workflow_assigns_the_same_path(
        self,
        admin_client: APIClient,
        tax: StoragePath,
    ) -> None:
        document = DocumentFactory(title="x")
        patch(admin_client, document, title="tax")
        assert state(document) == ("Tax", True)
        make_workflow(Trigger.DOCUMENT_UPDATED, assign_storage_path=tax)
        patch(admin_client, document, title="tax 2")
        assert state(document) == ("Tax", False)

    def test_deleted_storage_path(
        self,
        admin_client: APIClient,
        tax: StoragePath,
        house: StoragePath,
    ) -> None:
        document = DocumentFactory(title="tax")
        patch(admin_client, document, storage_path=house.pk)
        house.delete()
        assert state(document) == (None, True)
        patch(admin_client, document, title="tax 2")
        assert state(document) == ("Tax", True)


class TestWorkflows:
    def test_assignment_starts_no_workflow(
        self,
        admin_client: APIClient,
        tax: StoragePath,
    ) -> None:
        workflow = make_workflow(Trigger.DOCUMENT_UPDATED, assign_title="tax")
        document = DocumentFactory(title="x")
        patch(admin_client, document, title="y")
        # The rules see what the workflow did
        assert state(document) == ("Tax", True)
        assert workflow.runs.filter(document=document).count() == 1


class TestLearned:
    @pytest.fixture
    def path(self) -> StoragePath:
        return make_path("Learned", assignment=LEARNED)

    def test_request_leaves_it_to_a_task(
        self,
        admin_client: APIClient,
        path: StoragePath,
        later: mock.Mock,
    ) -> None:
        document = DocumentFactory(title="x")
        tax = make_path("t", {"title": text("t")})
        later.reset_mock()
        with mock.patch(
            "documents.classifier.load_classifier",
            side_effect=AssertionError,
        ):
            patch(admin_client, document, title="y")
        later.assert_called_once_with([document.pk])
        assert state(document) == (None, True)
        with mock.patch(
            "documents.classifier.load_classifier",
            return_value=FakeClassifier({path: 0.9, -1: 0.1}),
        ):
            tasks.assign_storage_paths([document.pk])
        assert state(document) == ("Learned", True)
        assert StoragePathAssignment.objects.get().assigned_by == LEARNED

        # Stays, so there is nothing to ask the classifier
        later.reset_mock()
        patch(admin_client, document, title="z")
        later.assert_not_called()
        assert state(document) == ("Learned", True)
        storage_rules.reorder([tax.pk, path.pk])
        patch(admin_client, document, title="t")
        assert state(document) == ("t", True)


class TestAddingDocuments:
    def consume(
        self,
        paperless_dirs: PaperlessDirs,
        capture: Any,
        **overrides: Any,
    ) -> Document:
        file = paperless_dirs.scratch_dir / "simple.png"
        file.write_bytes((SAMPLES / "simple.png").read_bytes())
        with (
            capture(execute=True),
            mock.patch("documents.tasks.ProgressManager"),
            mock.patch("documents.consumer.load_classifier", return_value=None),
        ):
            consume_file(
                ConsumableDocument(
                    source=DocumentSource.ApiUpload,
                    original_file=file,
                ),
                DocumentMetadataOverrides(**overrides),
            )
        return Document.objects.get()

    def test_before_and_after_the_workflows(
        self,
        paperless_dirs: PaperlessDirs,
        django_capture_on_commit_callbacks: Any,
        tax: StoragePath,
    ) -> None:
        make_path("Pictures", {"filename": text("simple")})
        seen = []
        workflow = make_workflow(Trigger.DOCUMENT_ADDED, assign_title="tax")

        from documents.signals import handlers

        original = handlers.apply_assignment_to_document

        def look(action: Any, document: Document, *args: Any, **kwargs: Any) -> None:
            seen.append(document.storage_path.name if document.storage_path else None)
            original(action, document, *args, **kwargs)

        with mock.patch.object(handlers, "apply_assignment_to_document", look):
            document = self.consume(paperless_dirs, django_capture_on_commit_callbacks)
        assert workflow.runs.count() == 1
        assert seen == ["Pictures"]
        assert state(document) == ("Tax", True)

    def test_inbox(
        self,
        paperless_dirs: PaperlessDirs,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        make_path("Pictures", {"filename": text("simple")})
        TagFactory(is_inbox_tag=True)
        document = self.consume(paperless_dirs, django_capture_on_commit_callbacks)
        assert state(document) == (None, True)

    def test_uploaded_with_a_path(
        self,
        paperless_dirs: PaperlessDirs,
        django_capture_on_commit_callbacks: Any,
        tax: StoragePath,
    ) -> None:
        make_path("Pictures", {"filename": text("simple")})
        document = self.consume(
            paperless_dirs,
            django_capture_on_commit_callbacks,
            storage_path_id=tax.pk,
        )
        assert state(document) == ("Tax", False)

    @pytest.mark.parametrize("automatic", [True, False])
    def test_made_from_another_document(
        self,
        paperless_dirs: PaperlessDirs,
        django_capture_on_commit_callbacks: Any,
        tax: StoragePath,
        *,
        automatic: bool,
    ) -> None:
        """Split, merge, rotate …"""
        original = DocumentFactory(title="old", storage_path=tax)
        StoragePathAssignment.objects.filter(document=original).update(
            automatic=automatic,
        )
        overrides = DocumentMetadataOverrides.from_document(original)
        original.delete()
        document = self.consume(
            paperless_dirs,
            django_capture_on_commit_callbacks,
            storage_path_id=overrides.storage_path_id,
            storage_path_automatic=overrides.storage_path_automatic,
        )
        assert state(document) == ("Tax", automatic)


class TestDocumentEndpoint:
    def url(self, document: Document) -> str:
        return f"{API}/documents/{document.pk}/storage-path/"

    def test_modes(
        self,
        admin_client: APIClient,
        tax: StoragePath,
        house: StoragePath,
    ) -> None:
        document = DocumentFactory(title="tax", storage_path=house)
        assert admin_client.get(self.url(document)).json() == {
            "mode": "fixed",
            "storage_path": house.pk,
            "assigned_by": "",
            "waiting": False,
            "result": None,
            "result_name": "",
        }
        response = admin_client.post(self.url(document), {"mode": "automatic"})
        assert response.status_code == 200, response.content
        assert response.json() == {
            "mode": "automatic",
            "storage_path": tax.pk,
            "assigned_by": ALWAYS,
            "waiting": False,
            "result": tax.pk,
            "result_name": "Tax",
        }
        response = admin_client.post(self.url(document), {"mode": "fixed"})
        assert response.json()["mode"] == "fixed"
        patch(admin_client, document, title="house")
        assert state(document) == ("Tax", False)

    def test_permissions(self, user_client: APIClient, regular_user: User) -> None:
        document = DocumentFactory(owner=UserFactory())
        url = self.url(document)
        assert user_client.get(url).status_code == 404
        assign_perm("view_document", regular_user, document)
        assert user_client.get(url).status_code == 403
        regular_user.user_permissions.add(
            *Permission.objects.filter(
                codename__in=("view_document", "change_document"),
            ),
        )
        reload(user_client, regular_user)
        assert user_client.get(url).status_code == 200
        assert user_client.post(url, {"mode": "fixed"}).status_code == 403
        assign_perm("change_document", regular_user, document)
        assert user_client.post(url, {"mode": "fixed"}).status_code == 200
        assert user_client.post(url, {"mode": "x"}).status_code == 400


class TestCheckAgain:
    def test_preview_and_start(
        self,
        admin_client: APIClient,
        later: mock.Mock,
        django_capture_on_commit_callbacks: Any,
        house: StoragePath,
    ) -> None:
        changes = DocumentFactory(title="tax")
        waits = DocumentFactory(title="tax 2")
        waits.tags.add(TagFactory(is_inbox_tag=True))
        fixed = DocumentFactory(title="tax 3", storage_path=house)
        stays = DocumentFactory(title="x", storage_path=house)
        DocumentFactory(title="y")
        make_path("Tax", {"title": text("tax")})
        request: dict[str, Any] = {"all": True, "filters": {}}
        url = f"{API}/storage-path-checks/"

        def post(path: str, **values: Any) -> dict[str, Any]:
            with django_capture_on_commit_callbacks(execute=True):
                response = admin_client.post(path, request | values, format="json")
            assert response.status_code == 200, response.content
            return response.json()

        assert post(f"{url}preview/") == {
            "changes": [
                {
                    "document": document.pk,
                    "title": document.title,
                    "old_name": None,
                    "new_name": "Tax",
                    "assigned_by": ALWAYS,
                    "waiting": document is waits,
                }
                for document in (changes, waits)
            ],
            "set_automatic": [],
            "fixed": 2,
            "unchanged": 1,
            "not_permitted": 0,
        }
        plan = post(f"{url}preview/", include_fixed=True)
        assert [change["document"] for change in plan["changes"]] == [
            changes.pk,
            waits.pk,
            fixed.pk,
        ]
        assert plan["set_automatic"] == [fixed.pk, stays.pk]
        assert state(fixed) == ("House", False)

        assert post(url, include_fixed=True) == {"count": 4}
        tasks.assign_storage_paths(*later.call_args.args)
        assert state(changes) == ("Tax", True)
        assert state(waits) == (None, True)
        assert state(fixed) == ("Tax", True)
        assert state(stays) == ("House", True)

    def test_only_changeable_documents(
        self,
        user_client: APIClient,
        regular_user: User,
        tax: StoragePath,
    ) -> None:
        document = DocumentFactory(title="tax", owner=UserFactory(is_superuser=True))
        request = {"documents": [document.pk]}
        url = f"{API}/storage-path-checks/preview/"
        assert user_client.post(url, request, format="json").status_code == 403
        regular_user.user_permissions.add(
            Permission.objects.get(codename="change_document"),
            Permission.objects.get(codename="view_document"),
        )
        assign_perm("view_document", regular_user, document)
        reload(user_client, regular_user)
        plan = user_client.post(url, request, format="json").json()
        assert (plan["changes"], plan["not_permitted"]) == ([], 1)


class TestRuleApi:
    def test_rule_is_saved_and_moves_nothing(self, admin_client: APIClient) -> None:
        path = StoragePath.objects.create(name="a", path="a")
        document = DocumentFactory(title="tax")
        url = f"{API}/storage-paths/{path.pk}/"
        condition = text("tax")
        response = admin_client.patch(
            url,
            {
                "rule": {
                    "enabled": True,
                    "assignment": "always",
                    "filter": {
                        "title": condition,
                        "content": None,
                        "created": {"from": "2024-01-01", "to": None},
                        "custom_fields": None,
                    },
                },
            },
            format="json",
        )
        assert response.status_code == 200, response.content
        assert response.json()["rule"] == {
            "enabled": True,
            "position": 0,
            "assignment": "always",
            "filter": {"title": condition, "created": {"from": "2024-01-01"}},
        }
        assert response.json()["unreachable"] is False
        assert state(document) == (None, True)
        listed = admin_client.get(f"{API}/storage-paths/").json()
        assert listed["storage_paths"][0]["rule"]["filter"]["title"] == condition

    @pytest.mark.parametrize(
        "conditions",
        [
            {"title": {"algorithm": 4, "text": "("}},
            {"title": {"algorithm": 6, "text": "x"}},
            {"title": {"algorithm": 1, "text": ""}},
            {"correspondents": {"match": "any", "ids": []}},
            {"created": {"from": "2024-02-01", "to": "2024-01-01"}},
            {"custom_fields": '[4711, "exact", 1]'},
            {"custom_fields": "nonsense"},
            {"custom_fields": ""},
            {"custom_fields": "[]"},
            {"tags": {}},
            {"tags": {"any": []}},
            {"created": {"from": None}},
        ],
    )
    def test_invalid(
        self,
        admin_client: APIClient,
        conditions: dict[str, Any],
    ) -> None:
        path = StoragePath.objects.create(name="a", path="a")
        response = admin_client.patch(
            f"{API}/storage-paths/{path.pk}/",
            {"rule": {"filter": conditions}},
            format="json",
        )
        assert response.status_code == 400, response.content

    def test_order(self, admin_client: APIClient, regular_user: User) -> None:
        a, b = make_path("a", {"title": text("x")}), make_path("b")
        url = f"{API}/storage-paths/order/"
        order = {"storage_paths": [b.pk, a.pk]}
        assert admin_client.post(url, order, format="json").status_code == 204
        assert storage_rules.unreachable() == {a.pk}
        admin_client.force_authenticate(user=regular_user)
        assert admin_client.post(url, order, format="json").status_code == 403

    def test_upstream_endpoint(self, admin_client: APIClient) -> None:
        response = admin_client.post(
            "/api/storage_paths/",
            {"name": "a", "path": "a", "matching_algorithm": 1, "match": "tax"},
            format="json",
        )
        assert response.status_code == 201, response.content
        rule = StoragePathRule.objects.get()
        assert rule.filter == {"content": text("tax")}
        shown = admin_client.get("/api/storage_paths/").json()["results"][0]
        assert (shown["matching_algorithm"], shown["match"]) == (1, "tax")


@pytest.mark.django_db(transaction=True)
def test_update_keeps_what_is_there() -> None:
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    before = [key for key in executor.loader.graph.nodes if key[0] == "sources"]
    before = [key for key in before if key[1].startswith("0018")]
    executor.migrate(before)
    try:
        executor = MigrationExecutor(connection)
        apps = executor.loader.project_state(
            [*before, *(leaf for leaf in leaves if leaf[0] == "documents")],
        ).apps
        paths = apps.get_model("documents", "StoragePath").objects
        documents = apps.get_model("documents", "Document").objects
        for name, algorithm, match in (
            ("c", MatchingModel.MATCH_AUTO, ""),
            ("b", MatchingModel.MATCH_ANY, "tax"),
            ("a", MatchingModel.MATCH_ANY, ""),
        ):
            paths.create(
                name=name,
                path=name,
                matching_algorithm=algorithm,
                match=match,
            )
        with_path = documents.create(
            title="1",
            checksum="1",
            mime_type="application/pdf",
            storage_path=paths.get(name="c"),
        )
        without = documents.create(
            title="2",
            checksum="2",
            mime_type="application/pdf",
        )
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
    assert list(
        StoragePathRule.objects.values_list(
            "storage_path__name",
            "enabled",
            "assignment",
            "filter",
        ),
    ) == [
        ("a", False, ALWAYS, {}),
        ("b", True, ALWAYS, {"content": text("tax")}),
        ("c", True, LEARNED, {}),
    ]
    assert state(Document.objects.get(pk=with_path.pk)) == ("c", False)
    assert state(Document.objects.get(pk=without.pk)) == (None, True)
