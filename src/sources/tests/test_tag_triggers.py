"""Workflow triggers "Tag Assigned" and "Tag Removed" (#207)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from django.core.management import call_command
from django.db import transaction

from documents.bulk_operations import execute_bulk_operation
from documents.data_models import ConsumableDocument
from documents.data_models import DocumentMetadataOverrides
from documents.data_models import DocumentSource
from documents.models import Document
from documents.models import MatchingModel
from documents.models import Tag
from documents.models import Workflow
from documents.models import WorkflowAction
from documents.models import WorkflowActionEmail
from documents.models import WorkflowRun
from documents.models import WorkflowTrigger
from documents.tasks import apply_ai_suggestions
from documents.tasks import check_scheduled_workflows
from documents.tasks import consume_file
from documents.tasks import run_workflows_for_documents
from documents.tasks import update_document_parent_tags
from paperless_testing.factories import CorrespondentFactory
from paperless_testing.factories import DocumentFactory
from paperless_testing.factories import DocumentTypeFactory
from paperless_testing.factories import TagFactory
from sources.consumer import LocationSpec
from sources.indexer import IndexingHandler
from sources.models import DocumentLocation
from sources.models import TagTrigger
from sources.tag_triggers import TAG_ASSIGNED
from sources.tag_triggers import TAG_REMOVED
from sources.tag_triggers import TagChange
from sources.tag_triggers import run_tag_workflows
from sources.tag_triggers import tag_change_scope
from sources.tasks import start_tag_workflows
from sources.testing.factories import SourceDriveFactory
from sources.workflows import store_source_filter

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from rest_framework.test import APIClient

    from paperless_testing.dirs import PaperlessDirs
    from sources.testing.cloud import Cloud

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("paperless_dirs"),
]

SAMPLES = Path(__file__).resolve().parents[2] / "documents" / "tests" / "samples"
WORKFLOWS = "/api/workflows/"
TRIGGERS = "/api/workflow_triggers/"
Type = WorkflowTrigger.WorkflowTriggerType


def add_trigger(
    workflow: Workflow,
    trigger_type: int,
    *tags: Tag,
    **values: Any,
) -> WorkflowTrigger:
    trigger = WorkflowTrigger.objects.create(type=trigger_type, **values)
    if trigger_type in (TAG_ASSIGNED, TAG_REMOVED):
        TagTrigger.objects.create(trigger=trigger).tags.set(tags)
    workflow.triggers.add(trigger)
    return trigger


def make_workflow(
    trigger_type: int,
    *tags: Tag,
    assign: Tag | None = None,
    remove: Tag | None = None,
    action: dict[str, Any] | None = None,
    order: int = 0,
    **trigger: Any,
) -> Workflow:
    workflow = Workflow.objects.create(
        name=f"Workflow {Workflow.objects.count()}",
        order=order,
    )
    add_trigger(workflow, trigger_type, *tags, **trigger)
    if remove is not None:
        removal = WorkflowAction.objects.create(
            type=WorkflowAction.WorkflowActionType.REMOVAL,
        )
        removal.remove_tags.add(remove)
        workflow.actions.add(removal)
    if assign is not None:
        assignment = WorkflowAction.objects.create()
        assignment.assign_tags.add(assign)
        workflow.actions.add(assignment)
    if action is not None:
        workflow.actions.add(WorkflowAction.objects.create(**action))
    return workflow


def runs(workflow: Workflow) -> list[int]:
    """The documents the workflow ran for."""
    return list(
        WorkflowRun.objects.filter(workflow=workflow)
        .order_by("pk")
        .values_list("document_id", flat=True),
    )


def patch(client: APIClient, document: Document, **values: Any) -> None:
    response = client.patch(
        f"/api/documents/{document.pk}/",
        values,
        format="json",
    )
    assert response.status_code == 200, response.content


class TestEditing:
    def test_only_the_change_counts(self, admin_client: APIClient) -> None:
        tag, other = TagFactory(), TagFactory()
        document = DocumentFactory()
        assigned = make_workflow(TAG_ASSIGNED, tag)
        removed = make_workflow(TAG_REMOVED, tag)

        patch(admin_client, document, tags=[other.pk])
        assert (runs(assigned), runs(removed)) == ([], [])
        patch(admin_client, document, tags=[other.pk, tag.pk])
        assert (runs(assigned), runs(removed)) == ([document.pk], [])
        # Has the tag, but does not get it
        patch(admin_client, document, title="Changed", tags=[tag.pk])
        assert (runs(assigned), runs(removed)) == ([document.pk], [])
        patch(admin_client, document, tags=[])
        assert (runs(assigned), runs(removed)) == ([document.pk], [document.pk])
        patch(admin_client, document, tags=[tag.pk])
        assert runs(assigned) == [document.pk] * 2

    def test_one_of_several_tags_is_enough(self, admin_client: APIClient) -> None:
        a, b = TagFactory(), TagFactory()
        document = DocumentFactory()
        workflow = make_workflow(TAG_ASSIGNED, a, b)
        patch(admin_client, document, tags=[a.pk])
        patch(admin_client, document, tags=[a.pk, b.pk])
        assert runs(workflow) == [document.pk] * 2
        # Both at once are one change
        other = DocumentFactory()
        patch(admin_client, other, tags=[a.pk, b.pk])
        assert runs(workflow) == [document.pk, document.pk, other.pk]

    def test_workflow_does_not_overwrite_the_edit(
        self,
        admin_client: APIClient,
    ) -> None:
        tag = TagFactory()
        document_type = DocumentTypeFactory()
        correspondent = CorrespondentFactory()
        document = DocumentFactory()
        make_workflow(
            TAG_ASSIGNED,
            tag,
            action={"assign_document_type": document_type},
        )
        patch(
            admin_client,
            document,
            title="New title",
            correspondent=correspondent.pk,
            tags=[tag.pk],
        )
        document.refresh_from_db()
        assert document.title == "New title"
        assert document.correspondent == correspondent
        assert document.document_type == document_type

    def test_inbox_tags_removed_on_save(self, admin_client: APIClient) -> None:
        inbox = TagFactory(is_inbox_tag=True)
        document = DocumentFactory()
        document.tags.add(inbox)
        workflow = make_workflow(TAG_REMOVED, inbox)
        patch(admin_client, document, remove_inbox_tags=True)
        assert runs(workflow) == [document.pk]

    def test_nested_tags(self, admin_client: APIClient) -> None:
        parent = TagFactory()
        child = TagFactory(tn_parent=parent)
        document = DocumentFactory()
        assigned = make_workflow(TAG_ASSIGNED, parent)
        removed = make_workflow(TAG_REMOVED, child)
        patch(admin_client, document, tags=[child.pk])
        assert runs(assigned) == [document.pk]
        patch(admin_client, document, tags=[])
        assert runs(removed) == [document.pk]

    def test_result_is_indexed_and_announced(self, admin_client: APIClient) -> None:
        tag = TagFactory()
        document = DocumentFactory(title="Before")
        make_workflow(TAG_ASSIGNED, tag, action={"assign_title": "Zebrafish"})
        with mock.patch(
            "documents.signals.handlers.DocumentsStatusManager",
        ) as manager:
            patch(admin_client, document, tags=[tag.pk])
        assert manager.return_value.__enter__.return_value.send_document_updated.called
        response = admin_client.get("/api/documents/?query=zebrafish")
        assert [found["id"] for found in response.json()["results"]] == [document.pk]

    def test_document_goes_to_the_trash(self, admin_client: APIClient) -> None:
        tag = TagFactory()
        document = DocumentFactory(title="Zebrafish")
        make_workflow(
            TAG_ASSIGNED,
            tag,
            action={"type": WorkflowAction.WorkflowActionType.MOVE_TO_TRASH},
        )
        later = make_workflow(TAG_ASSIGNED, tag, order=1)
        patch(admin_client, document, tags=[tag.pk])
        assert not Document.objects.filter(pk=document.pk).exists()
        assert runs(later) == []
        response = admin_client.get("/api/documents/?query=zebrafish")
        assert response.json()["results"] == []


class TestFilters:
    """All filters of "Document Added", checked after the change."""

    @pytest.mark.parametrize("trigger_type", [TAG_ASSIGNED, TAG_REMOVED])
    @pytest.mark.parametrize(
        "name",
        [
            "correspondent",
            "document_type",
            "filename",
            "content",
            "has_tag",
            "source",
            "source_path",
        ],
    )
    def test_filter(self, cloud: Cloud, trigger_type: int, name: str) -> None:
        tag, other = TagFactory(), TagFactory()
        correspondent, document_type = CorrespondentFactory(), DocumentTypeFactory()
        hit = cloud.indexed(
            "/Taxes/notice.pdf",
            correspondent=correspondent,
            document_type=document_type,
            original_filename="notice.pdf",
        )
        Document.objects.filter(pk=hit.pk).update(content="tax notice")
        hit.tags.add(other)
        miss = DocumentFactory(original_filename="other.pdf", content="letter")
        if trigger_type == TAG_REMOVED:
            hit.tags.add(tag)
            miss.tags.add(tag)

        workflow = make_workflow(trigger_type, tag)
        trigger = workflow.triggers.get()
        match name:
            case "correspondent":
                trigger.filter_has_correspondent = correspondent
            case "document_type":
                trigger.filter_has_any_document_types.add(document_type)
            case "filename":
                trigger.filter_filename = "notice*"
            case "content":
                trigger.match = "tax"
                trigger.matching_algorithm = MatchingModel.MATCH_ANY
            case "has_tag":
                trigger.filter_has_tags.add(other)
            case "source":
                store_source_filter(trigger, {"filter_source_drives": [cloud.drive]})
            case "source_path":
                store_source_filter(trigger, {"filter_source_path": "/Taxes/"})
        trigger.save()

        added = trigger_type == TAG_ASSIGNED
        run_tag_workflows(
            [
                TagChange(
                    document.pk,
                    {tag.pk} if added else set(),
                    set() if added else {tag.pk},
                )
                for document in (hit, miss)
            ],
        )
        assert runs(workflow) == [hit.pk]

    def test_other_source_does_not_match(self, cloud: Cloud) -> None:
        tag = TagFactory()
        document = cloud.indexed("/Taxes/notice.pdf")
        workflow = make_workflow(TAG_ASSIGNED, tag)
        store_source_filter(
            workflow.triggers.get(),
            {"filter_source_drives": [SourceDriveFactory()]},
        )
        run_tag_workflows([TagChange(document.pk, {tag.pk})])
        assert runs(workflow) == []

    def test_filters_belong_to_their_trigger(self) -> None:
        """Another trigger of the workflow does not lend its filters or tags."""
        a, b = TagFactory(), TagFactory()
        document = DocumentFactory(original_filename="x.pdf")
        workflow = make_workflow(TAG_ASSIGNED, a, filter_filename="no*")
        add_trigger(workflow, TAG_ASSIGNED, b)
        run_tag_workflows([TagChange(document.pk, {a.pk})])
        assert runs(workflow) == []
        run_tag_workflows([TagChange(document.pk, {b.pk})])
        assert runs(workflow) == [document.pk]

    def test_disabled_workflow(self) -> None:
        tag, document = TagFactory(), DocumentFactory()
        workflow = make_workflow(TAG_ASSIGNED, tag)
        Workflow.objects.update(enabled=False)
        run_tag_workflows([TagChange(document.pk, {tag.pk})])
        assert runs(workflow) == []

    def test_deleted_tag_never_widens_the_trigger(self) -> None:
        tag, other, document = TagFactory(), TagFactory(), DocumentFactory()
        workflow = make_workflow(TAG_ASSIGNED, tag)
        tag.delete()
        run_tag_workflows([TagChange(document.pk, {other.pk})])
        assert runs(workflow) == []

    def test_order_of_the_workflows(self) -> None:
        tag, document = TagFactory(), DocumentFactory()
        make_workflow(TAG_ASSIGNED, tag, action={"assign_title": "last"}, order=2)
        make_workflow(TAG_ASSIGNED, tag, action={"assign_title": "first"}, order=1)
        run_tag_workflows([TagChange(document.pk, {tag.pk})])
        document.refresh_from_db()
        assert document.title == "last"


class TestBulkEdit:
    @pytest.mark.parametrize(
        ("operation", "parameters"),
        [
            ("add_tag", lambda tag: {"tag": tag.pk}),
            ("modify_tags", lambda tag: {"add_tags": [tag.pk], "remove_tags": []}),
        ],
    )
    def test_assign(self, admin_user: User, operation: str, parameters: Any) -> None:
        tag = TagFactory()
        documents = DocumentFactory.create_batch(3)
        documents[1].tags.add(tag)
        workflow = make_workflow(TAG_ASSIGNED, tag, action={"assign_title": "Done"})
        execute_bulk_operation(
            operation,
            [document.pk for document in documents],
            parameters(tag),
            admin_user.pk,
        )
        assert sorted(runs(workflow)) == [documents[0].pk, documents[2].pk]
        assert Document.objects.filter(title="Done").count() == 2

    @pytest.mark.parametrize(
        ("operation", "parameters"),
        [
            ("remove_tag", lambda tag: {"tag": tag.pk}),
            ("modify_tags", lambda tag: {"add_tags": [], "remove_tags": [tag.pk]}),
        ],
    )
    def test_remove(self, admin_user: User, operation: str, parameters: Any) -> None:
        parent = TagFactory()
        child = TagFactory(tn_parent=parent)
        documents = DocumentFactory.create_batch(2)
        documents[0].add_nested_tags([child])
        by_parent = make_workflow(TAG_REMOVED, parent)
        by_child = make_workflow(TAG_REMOVED, child)
        execute_bulk_operation(
            operation,
            [document.pk for document in documents],
            parameters(parent),
            admin_user.pk,
        )
        assert runs(by_parent) == runs(by_child) == [documents[0].pk]

    def test_same_tag_added_and_removed(self, admin_user: User) -> None:
        tag, document = TagFactory(), DocumentFactory()
        document.tags.add(tag)
        workflow = make_workflow(TAG_ASSIGNED, tag)
        add_trigger(workflow, TAG_REMOVED, tag)
        execute_bulk_operation(
            "modify_tags",
            [document.pk],
            {"add_tags": [tag.pk], "remove_tags": [tag.pk]},
            admin_user.pk,
        )
        assert list(document.tags.all()) == [tag]
        assert runs(workflow) == []

    def test_error_undoes_the_change(self, admin_user: User) -> None:
        tag, document = TagFactory(), DocumentFactory()
        workflow = make_workflow(TAG_ASSIGNED, tag)
        with (
            mock.patch(
                "documents.bulk_operations.bulk_update_documents",
                side_effect=RuntimeError,
            ),
            pytest.raises(RuntimeError),
        ):
            execute_bulk_operation(
                "add_tag",
                [document.pk],
                {"tag": tag.pk},
                admin_user.pk,
            )
        assert runs(workflow) == []


class TestOtherWays:
    """Changes outside of an edit start the workflows in a task."""

    @pytest.fixture
    def delay(self) -> Any:
        with mock.patch.object(start_tag_workflows, "delay") as delay:
            yield delay

    def test_managers(
        self,
        delay: mock.Mock,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        a, b, unused = TagFactory(), TagFactory(), TagFactory()
        document = DocumentFactory()
        make_workflow(TAG_ASSIGNED, a)
        make_workflow(TAG_REMOVED, a, b)
        tags = document.tags
        for change, expected in (
            (lambda: tags.add(a, b, unused), [[a.pk], []]),
            (lambda: tags.add(a), None),
            (lambda: tags.remove(unused), None),
            (lambda: tags.remove(a, unused), [[], [a.pk]]),
            (lambda: tags.clear(), [[], [b.pk]]),
        ):
            delay.reset_mock()
            with django_capture_on_commit_callbacks(execute=True):
                change()
            assert delay.call_args_list == (
                [mock.call([[document.pk, *expected]])] if expected else []
            )

    def test_managers_of_the_tag(
        self,
        delay: mock.Mock,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        tag, document = TagFactory(), DocumentFactory()
        make_workflow(TAG_ASSIGNED, tag)
        make_workflow(TAG_REMOVED, tag)
        with django_capture_on_commit_callbacks(execute=True):
            tag.documents.add(document)
            tag.documents.clear()
        assert delay.call_args_list == [
            mock.call([[document.pk, [tag.pk], []]]),
            mock.call([[document.pk, [], [tag.pk]]]),
        ]

    def test_waits_for_the_commit(
        self,
        delay: mock.Mock,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        tag, document = TagFactory(), DocumentFactory()
        make_workflow(TAG_ASSIGNED, tag)
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                document.tags.add(tag)
            delay.assert_not_called()
        delay.assert_called_once()

    def test_task(self) -> None:
        tag, document = TagFactory(), DocumentFactory()
        assigned = make_workflow(TAG_ASSIGNED, tag)
        removed = make_workflow(TAG_REMOVED, tag)
        start_tag_workflows([[document.pk, [tag.pk], []], [4711, [tag.pk], []]])
        assert (runs(assigned), runs(removed)) == ([document.pk], [])
        start_tag_workflows([[document.pk, [], [tag.pk]]])
        assert (runs(assigned), runs(removed)) == ([document.pk], [document.pk])

    def test_tag_gets_a_parent(self, delay: mock.Mock) -> None:
        parent, child = TagFactory(), TagFactory()
        with_child, without = DocumentFactory(), DocumentFactory()
        with_child.tags.add(child)
        make_workflow(TAG_ASSIGNED, parent)
        with mock.patch("documents.tasks.bulk_update_documents.apply_async"):
            update_document_parent_tags(child, parent)
        delay.assert_called_once_with([[with_child.pk, [parent.pk], []]])
        assert not without.tags.exists()

    def test_retagger_replaces_tags(self) -> None:
        old = TagFactory(match="zebra", matching_algorithm=Tag.MATCH_ANY)
        new = TagFactory(match="letter", matching_algorithm=Tag.MATCH_ANY)
        # Removed and assigned again
        same = TagFactory(match="letter", matching_algorithm=Tag.MATCH_ANY)
        document = DocumentFactory(content="letter")
        document.tags.add(old, same)
        assigned = make_workflow(TAG_ASSIGNED, new)
        removed = make_workflow(TAG_REMOVED, old)
        unchanged = make_workflow(TAG_ASSIGNED, same)
        add_trigger(unchanged, TAG_REMOVED, same)
        call_command("document_retagger", "--tags", "--overwrite", "--no-progress-bar")
        assert set(document.tags.all()) == {new, same}
        assert runs(assigned) == runs(removed) == [document.pk]
        assert runs(unchanged) == []

    def test_deleting_is_no_removal(self, delay: mock.Mock) -> None:
        tag, other = TagFactory(), TagFactory()
        first, second = DocumentFactory(), DocumentFactory()
        first.tags.add(tag, other)
        second.tags.add(tag)
        make_workflow(TAG_REMOVED, tag, other)
        second.delete()
        second.hard_delete()
        tag.delete()
        delay.assert_not_called()

    def test_manual_and_scheduled_workflows(self) -> None:
        tag, document = TagFactory(), DocumentFactory()
        workflow = make_workflow(TAG_ASSIGNED, tag)
        manual = make_workflow(Type.MANUAL, assign=tag)
        run_workflows_for_documents([document.pk], manual.pk)
        assert runs(workflow) == [document.pk]
        document.tags.clear()
        make_workflow(Type.SCHEDULED, assign=tag)
        check_scheduled_workflows()
        assert runs(workflow) == [document.pk] * 2


class TestChains:
    def test_workflow_starts_another(self, admin_client: APIClient) -> None:
        a, b, c = TagFactory(), TagFactory(), TagFactory()
        document = DocumentFactory()
        first = make_workflow(TAG_ASSIGNED, a, assign=b)
        second = make_workflow(TAG_ASSIGNED, b, assign=c)
        third = make_workflow(TAG_ASSIGNED, c, action={"assign_title": "End"})
        patch(admin_client, document, tags=[a.pk])
        assert runs(first) == runs(second) == runs(third) == [document.pk]
        document.refresh_from_db()
        assert document.title == "End"

    def test_loop_ends(self, admin_client: APIClient) -> None:
        tag, document = TagFactory(), DocumentFactory()
        first = make_workflow(TAG_ASSIGNED, tag, remove=tag)
        second = make_workflow(TAG_REMOVED, tag, assign=tag)
        for count in (1, 2):
            document.tags.clear()
            WorkflowRun.objects.all().delete()
            patch(admin_client, document, tags=[tag.pk])
            assert runs(first) == runs(second) == [document.pk], count

    def test_tag_removed_at_the_end_starts_again_next_time(
        self,
        admin_client: APIClient,
    ) -> None:
        tag, document = TagFactory(), DocumentFactory()
        workflow = make_workflow(TAG_ASSIGNED, tag, remove=tag)
        patch(admin_client, document, tags=[tag.pk])
        assert not document.tags.exists()
        patch(admin_client, document, tags=[tag.pk])
        assert runs(workflow) == [document.pk] * 2

    def test_started_by_document_updated(self, admin_client: APIClient) -> None:
        tag, document = TagFactory(), DocumentFactory()
        make_workflow(Type.DOCUMENT_UPDATED, assign=tag)
        workflow = make_workflow(TAG_ASSIGNED, tag)
        patch(admin_client, document, title="Changed")
        assert runs(workflow) == [document.pk]

    def test_updated_workflow_takes_the_tag_away(self, admin_client: APIClient) -> None:
        """What the user did still counts, it is a step of its own."""
        tag, document = TagFactory(), DocumentFactory()
        make_workflow(Type.DOCUMENT_UPDATED, remove=tag)
        assigned = make_workflow(TAG_ASSIGNED, tag)
        removed = make_workflow(TAG_REMOVED, tag)
        patch(admin_client, document, tags=[tag.pk])
        assert runs(assigned) == runs(removed) == [document.pk]

    def test_workflow_with_several_triggers_runs_once(
        self,
        admin_client: APIClient,
    ) -> None:
        a, b, document = TagFactory(), TagFactory(), DocumentFactory()
        document.tags.add(b)
        workflow = make_workflow(TAG_ASSIGNED, a)
        add_trigger(workflow, TAG_REMOVED, b)
        add_trigger(workflow, Type.DOCUMENT_UPDATED)
        patch(admin_client, document, tags=[a.pk])
        assert runs(workflow) == [document.pk]

    def test_documents_do_not_affect_each_other(self, admin_user: User) -> None:
        a, b = TagFactory(), TagFactory()
        documents = DocumentFactory.create_batch(2)
        first = make_workflow(TAG_ASSIGNED, a, assign=b)
        second = make_workflow(TAG_ASSIGNED, b)
        pks = [document.pk for document in documents]
        execute_bulk_operation("add_tag", pks, {"tag": a.pk}, admin_user.pk)
        assert sorted(runs(first)) == sorted(runs(second)) == sorted(pks)

    def test_error_does_not_stop_the_others(self, admin_client: APIClient) -> None:
        tag, document = TagFactory(), DocumentFactory()
        broken = make_workflow(TAG_ASSIGNED, tag, action={"assign_title": "x"})
        other = make_workflow(TAG_ASSIGNED, tag, order=1)
        with mock.patch(
            "documents.signals.handlers.apply_assignment_to_document",
            side_effect=RuntimeError("broken"),
        ):
            patch(admin_client, document, tags=[tag.pk])
        assert runs(broken) == []
        assert runs(other) == [document.pk]

    def test_error_discards_the_changes(self) -> None:
        tag, document = TagFactory(), DocumentFactory()
        workflow = make_workflow(TAG_ASSIGNED, tag)
        with pytest.raises(RuntimeError), tag_change_scope():
            document.tags.add(tag)
            raise RuntimeError
        assert runs(workflow) == []

    def test_ai_suggestions_continue_the_chain(
        self,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        tag, suggested, document = TagFactory(), TagFactory(), DocumentFactory()
        ai = make_workflow(
            TAG_ASSIGNED,
            tag,
            suggested,
            action={"type": WorkflowAction.WorkflowActionType.APPLY_AI_SUGGESTIONS},
        )
        other = make_workflow(TAG_ASSIGNED, suggested)
        with (
            mock.patch.object(apply_ai_suggestions, "delay") as delay,
            django_capture_on_commit_callbacks(execute=True),
        ):
            run_tag_workflows([TagChange(document.pk, {tag.pk})])
        arguments = delay.call_args.kwargs
        assert arguments["workflow_chain"] == [ai.pk]

        def suggest(action: WorkflowAction, document: Document) -> list[str]:
            document.tags.add(suggested)
            return ["tags"]

        with (
            mock.patch(
                "documents.workflows.ai.apply_ai_suggestions_to_document",
                side_effect=suggest,
            ),
            mock.patch("documents.tasks.index_document.delay"),
        ):
            apply_ai_suggestions(**arguments)
        assert runs(ai) == [document.pk]
        assert runs(other) == [document.pk]


class TestConsumption:
    """Real files through the consumer."""

    def test_uploaded_document(
        self,
        paperless_dirs: PaperlessDirs,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        upload, inbox = TagFactory(), TagFactory(is_inbox_tag=True)
        matched = TagFactory(match="document", matching_algorithm=Tag.MATCH_ANY)
        by_workflow = TagFactory()
        workflows = [
            make_workflow(TAG_ASSIGNED, tag, order=1)
            for tag in (upload, inbox, matched, by_workflow)
        ]
        make_workflow(Type.DOCUMENT_ADDED, assign=by_workflow)
        file = paperless_dirs.scratch_dir / "simple.png"
        file.write_bytes((SAMPLES / "simple.png").read_bytes())

        stored = []

        def check(*args: Any, **kwargs: Any) -> int:
            document = Document.objects.get()
            stored.append(document.source_path.is_file())
            assert kwargs["attachments"][0].path == document.source_path
            return 1

        workflows[0].actions.add(
            WorkflowAction.objects.create(
                type=WorkflowAction.WorkflowActionType.EMAIL,
                email=WorkflowActionEmail.objects.create(
                    subject="New",
                    body="{{ doc_title }}",
                    to="me@example.com",
                    include_document=True,
                ),
            ),
        )
        with (
            mock.patch("documents.workflows.actions.send_email", side_effect=check),
            mock.patch(
                "documents.workflows.actions.settings.EMAIL_ENABLED",
                new=True,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            consume_file(
                ConsumableDocument(
                    source=DocumentSource.ApiUpload,
                    original_file=file,
                ),
                DocumentMetadataOverrides(tag_ids=[upload.pk]),
            )
        document = Document.objects.get()
        assert [runs(workflow) for workflow in workflows] == [[document.pk]] * 4
        assert stored == [True]

    def test_indexed_file(self, cloud: Cloud) -> None:
        """Filters for the source work, and the email has the original."""
        inbox, hit = TagFactory(is_inbox_tag=True), TagFactory()
        workflow = make_workflow(TAG_ASSIGNED, inbox, assign=hit)
        store_source_filter(
            workflow.triggers.get(),
            {"filter_source_drives": [cloud.drive], "filter_source_path": "/Taxes/"},
        )
        workflow.actions.add(
            WorkflowAction.objects.create(
                type=WorkflowAction.WorkflowActionType.EMAIL,
                email=WorkflowActionEmail.objects.create(
                    subject="New",
                    body="x",
                    to="me@example.com",
                    include_document=True,
                ),
            ),
        )
        content = (SAMPLES / "simple.png").read_bytes()
        external_id = cloud.backend.create("/Taxes/notice.png", content)
        item = cloud.backend.item(cloud.backend.files[external_id])
        sent = []
        with (
            mock.patch(
                "documents.workflows.actions.send_email",
                side_effect=lambda **kwargs: sent.append(
                    kwargs["attachments"][0].path.read_bytes(),
                ),
            ),
            mock.patch(
                "documents.workflows.actions.settings.EMAIL_ENABLED",
                new=True,
            ),
            cloud.capture(execute=True),
        ):
            IndexingHandler(
                cloud.drive,
                dispatch=lambda doc, overrides: consume_file(doc, overrides),
            )._queue(
                item,
                LocationSpec(
                    drive_id=cloud.drive.pk,
                    path=item.path,
                    external_id=external_id,
                ),
            )
        document = DocumentLocation.objects.get(external_id=external_id).document
        assert runs(workflow) == [document.pk]
        assert set(document.tags.all()) == {inbox, hit}
        assert sent == [content]


def trigger_data(tags: list[Tag] | None = None, **values: Any) -> dict[str, Any]:
    data = {"type": TAG_ASSIGNED, "sources": [], **values}
    if tags is not None:
        data["trigger_tags"] = [tag.pk for tag in tags]
    return data


class TestApi:
    def create(self, client: APIClient, **trigger: Any) -> dict[str, Any]:
        response = client.post(
            WORKFLOWS,
            {
                "name": "Workflow",
                "order": 1,
                "triggers": [trigger_data(**trigger)],
                "actions": [{"assign_title": "x"}],
            },
            format="json",
        )
        assert response.status_code == 201, response.content
        return response.json()

    def put(self, client: APIClient, workflow: dict[str, Any]) -> Any:
        return client.put(f"{WORKFLOWS}{workflow['id']}/", workflow, format="json")

    @pytest.mark.parametrize("trigger_type", [TAG_ASSIGNED, TAG_REMOVED])
    def test_create_read_and_save_again(
        self,
        admin_client: APIClient,
        trigger_type: int,
    ) -> None:
        tags = TagFactory.create_batch(2)
        created = self.create(
            admin_client,
            tags=tags,
            type=trigger_type,
            filter_source_path="/Taxes/",
        )
        assert created["triggers"][0]["type"] == trigger_type
        assert set(created["triggers"][0]["trigger_tags"]) == {t.pk for t in tags}
        workflow = admin_client.get(f"{WORKFLOWS}{created['id']}/").json()
        assert workflow == created
        response = self.put(admin_client, workflow)
        assert response.status_code == 200, response.content
        assert response.json() == workflow

    def test_created_workflow_starts(self, admin_client: APIClient) -> None:
        tag, document = TagFactory(), DocumentFactory()
        workflow = self.create(admin_client, tags=[tag])
        patch(admin_client, document, tags=[tag.pk])
        assert runs(Workflow.objects.get(pk=workflow["id"])) == [document.pk]

    def test_tags_are_required(self, admin_client: APIClient) -> None:
        for data in (trigger_data(), trigger_data([])):
            response = admin_client.post(TRIGGERS, data, format="json")
            assert response.status_code == 400
            assert list(response.json()) == ["trigger_tags"]

    @pytest.mark.parametrize(
        "trigger_type",
        [Type.DOCUMENT_ADDED, Type.DOCUMENT_UPDATED, Type.SCHEDULED, Type.MANUAL],
    )
    def test_other_trigger_types(
        self,
        admin_client: APIClient,
        trigger_type: int,
    ) -> None:
        response = admin_client.post(
            TRIGGERS,
            trigger_data([TagFactory()], type=trigger_type),
            format="json",
        )
        assert response.status_code == 400
        response = admin_client.post(
            TRIGGERS,
            trigger_data([], type=trigger_type),
            format="json",
        )
        assert response.status_code == 201, response.content
        assert response.json()["trigger_tags"] == []
        assert not TagTrigger.objects.exists()

    def test_unknown_values(self, admin_client: APIClient) -> None:
        for data, field in (
            (trigger_data([TagFactory()], type=1003), "type"),
            ({**trigger_data(), "trigger_tags": [4711]}, "trigger_tags"),
        ):
            response = admin_client.post(TRIGGERS, data, format="json")
            assert response.status_code == 400
            assert list(response.json()) == [field]

    def test_client_that_does_not_know_the_field(
        self,
        admin_client: APIClient,
    ) -> None:
        tag = TagFactory()
        workflow = self.create(admin_client, tags=[tag])
        del workflow["triggers"][0]["trigger_tags"]
        response = self.put(admin_client, workflow)
        assert response.status_code == 200, response.content
        assert response.json()["triggers"][0]["trigger_tags"] == [tag.pk]

    def test_workflow_can_be_disabled_after_its_tag_was_deleted(
        self,
        admin_client: APIClient,
    ) -> None:
        tag = TagFactory()
        created = self.create(admin_client, tags=[tag])
        # Tags that exist cannot be cleared
        response = self.put(
            admin_client,
            {**created, "triggers": [{**created["triggers"][0], "trigger_tags": []}]},
        )
        assert response.status_code == 400
        tag.delete()
        workflow = admin_client.get(f"{WORKFLOWS}{created['id']}/").json()
        assert workflow["triggers"][0]["trigger_tags"] == []
        response = self.put(admin_client, {**workflow, "enabled": False})
        assert response.status_code == 200, response.content

    def test_change_the_type(self, admin_client: APIClient) -> None:
        workflow = self.create(admin_client, tags=[TagFactory()])
        trigger = workflow["triggers"][0]
        trigger |= {"type": Type.DOCUMENT_ADDED, "trigger_tags": []}
        response = self.put(admin_client, workflow)
        assert response.status_code == 200, response.content
        assert not TagTrigger.objects.exists()

    def test_trigger_endpoint(self, admin_client: APIClient) -> None:
        a, b = TagFactory(), TagFactory()
        created = admin_client.post(TRIGGERS, trigger_data([a]), format="json").json()
        url = f"{TRIGGERS}{created['id']}/"
        patched = admin_client.patch(url, {"trigger_tags": [b.pk]}, format="json")
        assert patched.json()["trigger_tags"] == [b.pk]
        patched = admin_client.patch(url, {"type": TAG_REMOVED}, format="json")
        assert patched.json()["trigger_tags"] == [b.pk]
        assert admin_client.get(url).json() == patched.json()


class TestExport:
    def test_restored_without_starting_workflows(self, tmp_path: Path) -> None:
        tag = TagFactory()
        document = DocumentFactory(filename=None)
        document.tags.add(tag)
        workflow = make_workflow(TAG_ASSIGNED, tag)
        target = tmp_path / "export"
        target.mkdir()
        call_command("document_exporter", target, "--no-progress-bar", "--data-only")
        Workflow.objects.all().delete()
        WorkflowTrigger.objects.all().delete()
        Document.objects.all().delete()
        Tag.objects.all().delete()
        assert not TagTrigger.objects.exists()
        with mock.patch.object(start_tag_workflows, "delay") as delay:
            call_command(
                "document_importer",
                target,
                "--no-progress-bar",
                "--data-only",
            )
        restored = TagTrigger.objects.get()
        assert [t.pk for t in restored.tags.all()] == [tag.pk]
        assert restored.trigger == Workflow.objects.get().triggers.get()
        assert list(Document.objects.get().tags.all()) == [tag]
        delay.assert_not_called()
        assert runs(workflow) == []
