"""Workflow triggers limited to sources and source paths (#206)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest
from django.core.management import call_command

from documents.data_models import ConsumableDocument
from documents.data_models import DocumentSource
from documents.matching import document_matches_workflow
from documents.models import Document
from documents.models import Tag
from documents.models import Workflow
from documents.models import WorkflowAction
from documents.models import WorkflowTrigger
from documents.tasks import consume_file
from paperless_testing.factories import DocumentFactory
from sources.consumer import LocationSpec
from sources.filters import path_condition
from sources.filters import path_matches
from sources.indexer import IndexingHandler
from sources.indexer import workflow_path
from sources.models import DocumentLocation
from sources.models import SourceDrive
from sources.models import WorkflowTriggerSourceFilter
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import SourceDriveFactory
from sources.workflows import store_source_filter

if TYPE_CHECKING:
    from rest_framework.test import APIClient

    from paperless_testing.dirs import PaperlessDirs
    from sources.testing.cloud import Cloud

pytestmark = pytest.mark.django_db

SAMPLES = Path(__file__).resolve().parents[2] / "documents" / "tests" / "samples"
WORKFLOWS = "/api/workflows/"
TRIGGERS = "/api/workflow_triggers/"

Type = WorkflowTrigger.WorkflowTriggerType
SUPPORTED = (Type.CONSUMPTION, Type.DOCUMENT_ADDED, Type.DOCUMENT_UPDATED)


def make_workflow(
    trigger_type: int,
    *,
    drives: list[SourceDrive] | None = None,
    path: str | None = None,
    tag: Tag | None = None,
    **trigger: Any,
) -> Workflow:
    workflow = Workflow.objects.create(
        name=f"Workflow {Workflow.objects.count()}",
        order=0,
    )
    instance = WorkflowTrigger.objects.create(type=trigger_type, **trigger)
    store_source_filter(
        instance,
        {"filter_source_drives": drives, "filter_source_path": path},
    )
    workflow.triggers.add(instance)
    if tag is not None:
        action = WorkflowAction.objects.create()
        action.assign_tags.add(tag)
        workflow.actions.add(action)
    return workflow


def file_in(
    trigger_type: int,
    drive: SourceDrive,
    path: str,
) -> ConsumableDocument | Document:
    """What a trigger of this type gets for a file in a source."""
    if trigger_type == Type.CONSUMPTION:
        return ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=SAMPLES / "simple.png",
            original_path=workflow_path(drive, path),
            source_location=LocationSpec(drive_id=drive.pk, path=path).as_dict(),
        )
    document = DocumentFactory(filename=None)
    DocumentLocationFactory(document=document, drive=drive, path=path)
    return document


def file_outside(trigger_type: int) -> ConsumableDocument | Document:
    if trigger_type == Type.CONSUMPTION:
        return ConsumableDocument(
            source=DocumentSource.ConsumeFolder,
            original_file=SAMPLES / "simple.png",
        )
    return DocumentFactory()


@pytest.mark.parametrize("trigger_type", SUPPORTED)
class TestMatching:
    def matches(self, document: Any, workflow: Workflow) -> bool:
        return document_matches_workflow(
            document,
            workflow,
            workflow.triggers.get().type,
        )

    def test_without_the_filter_nothing_changes(self, trigger_type: int) -> None:
        workflow = make_workflow(trigger_type)
        assert not WorkflowTriggerSourceFilter.objects.exists()
        inside = file_in(trigger_type, SourceDriveFactory(), "/a.pdf")
        assert self.matches(inside, workflow)
        assert self.matches(file_outside(trigger_type), workflow)

    def test_source(self, trigger_type: int) -> None:
        a, b, c = SourceDriveFactory(), SourceDriveFactory(), SourceDriveFactory()
        workflow = make_workflow(trigger_type, drives=[a, b])
        assert self.matches(file_in(trigger_type, a, "/x.pdf"), workflow)
        assert self.matches(file_in(trigger_type, b, "/x.pdf"), workflow)
        assert not self.matches(file_in(trigger_type, c, "/x.pdf"), workflow)
        assert not self.matches(file_outside(trigger_type), workflow)

    def test_path_in_any_source(self, trigger_type: int) -> None:
        workflow = make_workflow(trigger_type, path="/Taxes/")
        for drive in (SourceDriveFactory(), SourceDriveFactory()):
            assert self.matches(
                file_in(trigger_type, drive, "/A/taxes/x.pdf"),
                workflow,
            )
            assert not self.matches(
                file_in(trigger_type, drive, "/Post/x.pdf"),
                workflow,
            )
        assert not self.matches(file_outside(trigger_type), workflow)

    def test_source_and_path(self, trigger_type: int) -> None:
        a, b = SourceDriveFactory(), SourceDriveFactory()
        workflow = make_workflow(trigger_type, drives=[a], path="/Taxes/**/*.pdf")
        assert self.matches(file_in(trigger_type, a, "/Taxes/2026/x.pdf"), workflow)
        assert not self.matches(
            file_in(trigger_type, b, "/Taxes/2026/x.pdf"),
            workflow,
        )
        assert not self.matches(file_in(trigger_type, a, "/Post/x.pdf"), workflow)

    def test_combines_with_other_filters(self, trigger_type: int) -> None:
        drive = SourceDriveFactory()
        workflow = make_workflow(trigger_type, drives=[drive], filter_filename="no*")
        document = file_in(trigger_type, drive, "/x.pdf")
        if isinstance(document, Document):
            document.original_filename = "x.pdf"
        assert not self.matches(document, workflow)

    def test_any_trigger_of_a_workflow_is_enough(self, trigger_type: int) -> None:
        a, b = SourceDriveFactory(), SourceDriveFactory()
        workflow = make_workflow(trigger_type, drives=[a])
        other = make_workflow(trigger_type, drives=[b]).triggers.get()
        workflow.triggers.add(other)
        for drive in (a, b):
            assert document_matches_workflow(
                file_in(trigger_type, drive, "/x.pdf"),
                workflow,
                trigger_type,
            )

    def test_removed_source_never_widens_the_trigger(self, trigger_type: int) -> None:
        a, b = SourceDriveFactory(), SourceDriveFactory()
        workflow = make_workflow(trigger_type, drives=[a])
        a.delete()
        assert not self.matches(file_in(trigger_type, b, "/x.pdf"), workflow)
        assert not self.matches(file_outside(trigger_type), workflow)

    def test_invalid_stored_pattern_matches_nothing(self, trigger_type: int) -> None:
        drive = SourceDriveFactory()
        workflow = make_workflow(trigger_type, path="*[a")
        assert not self.matches(file_in(trigger_type, drive, "/a.pdf"), workflow)


class TestDocumentLocations:
    def test_source_and_path_must_fit_the_same_file(self) -> None:
        a, b = SourceDriveFactory(), SourceDriveFactory()
        document = DocumentFactory(filename=None)
        DocumentLocationFactory(document=document, drive=a, path="/Taxes/x.pdf")
        DocumentLocationFactory(document=document, drive=b, path="/Post/x.pdf")
        for drive, expected in ((a, True), (b, False)):
            workflow = make_workflow(Type.DOCUMENT_ADDED, drives=[drive], path="Taxes")
            assert (
                document_matches_workflow(document, workflow, Type.DOCUMENT_ADDED)
                is expected
            )

    def test_source_is_gone_before_the_file_is_consumed(self) -> None:
        drive = SourceDriveFactory()
        file = file_in(Type.CONSUMPTION, drive, "/x.pdf")
        workflow = make_workflow(Type.CONSUMPTION, path="x")
        drive.delete()
        assert not document_matches_workflow(file, workflow, Type.CONSUMPTION)


class TestPathMatches:
    """The same result as the document list's filter for every kind of text."""

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "  ",
            "mz23",
            "MZ23",
            " mz23 ",
            "/mz23/",
            "\\mz23\\",
            "/my-onedrive",
            "/my-onedrive/",
            "/my-onedrive/mz23/",
            "/MY-onedrive/a/b",
            "/my-one",
            "/",
            "//",
            "my-onedrive",
            "/my-onedrive/**/mz23/",
            "/my-*/**/mz23/",
            "/**/mz23/",
            "mz2?/",
            "/mz23/*.pdf",
            "/A/*/mz23/",
            "/A/**/x.{pdf,png}",
            "mz23*",
            "mz[0-9]3-*",
            "*.docx",
            "*",
            "übersicht",
            "U\u0308BERSICHT",
            "/übers*/",
            "100%",
            "a_b",
            "x.y",
            "(1)",
            "[neu]",
        ],
    )
    def test_same_as_the_document_list(self, text: str) -> None:
        mine = SourceDriveFactory(short_name="my-onedrive")
        nas = SourceDriveFactory(short_name="nas")
        for drive in (mine, nas):
            for path in (
                "/mz23/x.pdf",
                "/A/B/mz23/C/x.pdf",
                "/mz23-old/x.pdf",
                "/A/my-onedrive/x.PNG",
                "/Übersicht/a.pdf",
                "/U\u0308bersicht/a.pdf",
                "/100%/a_b/x.y/(1)/[neu].pdf",
                "/1000/acb/xzy/1/n.pdf",
            ):
                DocumentLocationFactory(drive=drive, path=path)
        expected = set(
            DocumentLocation.objects.filter(path_condition(text)).values_list(
                "pk",
                flat=True,
            ),
        )
        assert {
            location.pk
            for location in DocumentLocation.objects.select_related("drive")
            if path_matches(text, location.drive.short_name, location.path)
        } == expected


class TestConsumption:
    """Real files through the indexer, the consumer and upstream's workflows."""

    @pytest.fixture(autouse=True)
    def _dirs(self, paperless_dirs: PaperlessDirs) -> None:
        """Isolated directories."""

    def consume(self, cloud: Cloud, path: str) -> Document:
        content = (SAMPLES / "simple.png").read_bytes()
        external_id = cloud.backend.create(path, content)
        item = cloud.backend.item(cloud.backend.files[external_id])
        with cloud.capture(execute=True):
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
        return DocumentLocation.objects.get(external_id=external_id).document

    @pytest.mark.parametrize("trigger_type", [Type.CONSUMPTION, Type.DOCUMENT_ADDED])
    def test_new_files(self, cloud: Cloud, trigger_type: int) -> None:
        other = SourceDriveFactory()
        tags = {name: Tag.objects.create(name=name) for name in ("hit", "path", "src")}
        make_workflow(
            trigger_type,
            drives=[cloud.drive],
            path="/Taxes/",
            tag=tags["hit"],
        )
        make_workflow(
            trigger_type,
            drives=[cloud.drive],
            path="/Post/",
            tag=tags["path"],
        )
        make_workflow(trigger_type, drives=[other], tag=tags["src"])
        document = self.consume(cloud, "/Taxes/2026/notice.png")
        assert set(document.tags.all()) == {tags["hit"]}

    def test_updated_document(self, cloud: Cloud, admin_client: APIClient) -> None:
        document = cloud.indexed("/Taxes/notice.pdf")
        hit, miss = Tag.objects.create(name="hit"), Tag.objects.create(name="miss")
        make_workflow(
            Type.DOCUMENT_UPDATED,
            drives=[cloud.drive],
            path="/Taxes/",
            tag=hit,
        )
        make_workflow(Type.DOCUMENT_UPDATED, path="/Post/", tag=miss)
        with cloud.capture(execute=True):
            response = admin_client.patch(
                f"/api/documents/{document.pk}/",
                {"title": "New title"},
                format="json",
            )
        assert response.status_code == 200, response.content
        assert set(document.tags.all()) == {hit}


def trigger_data(**kwargs: Any) -> dict[str, Any]:
    return {"type": Type.DOCUMENT_ADDED, "sources": [], **kwargs}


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

    def test_fields_are_null_without_a_filter(self, admin_client: APIClient) -> None:
        trigger = self.create(admin_client)["triggers"][0]
        assert trigger["filter_source_drives"] is None
        assert trigger["filter_source_path"] is None

    @pytest.mark.parametrize("trigger_type", SUPPORTED)
    def test_create_read_and_save_again(
        self,
        admin_client: APIClient,
        trigger_type: int,
    ) -> None:
        drives = sorted(SourceDriveFactory().pk for _ in range(2))
        # A source filter is enough for a "Consumption Started" trigger.
        created = self.create(
            admin_client,
            type=trigger_type,
            filter_source_drives=drives,
            filter_source_path=" /Taxes/** ",
        )
        workflow = admin_client.get(f"{WORKFLOWS}{created['id']}/").json()
        assert workflow["triggers"][0]["filter_source_drives"] == drives
        assert workflow["triggers"][0]["filter_source_path"] == "/Taxes/**"
        response = self.put(admin_client, workflow)
        assert response.status_code == 200, response.content
        assert response.json()["triggers"] == workflow["triggers"]

    def test_consumption_still_needs_a_filter(self, admin_client: APIClient) -> None:
        for extra in ({}, {"filter_source_drives": None, "filter_source_path": ""}):
            response = admin_client.post(
                TRIGGERS,
                trigger_data(type=Type.CONSUMPTION, **extra),
                format="json",
            )
            assert response.status_code == 400

    def test_client_that_does_not_know_the_fields(
        self,
        admin_client: APIClient,
    ) -> None:
        drive = SourceDriveFactory()
        workflow = self.create(
            admin_client,
            filter_source_drives=[drive.pk],
            filter_source_path="Taxes",
        )
        trigger = workflow["triggers"][0]
        del trigger["filter_source_drives"], trigger["filter_source_path"]
        response = self.put(admin_client, workflow)
        assert response.status_code == 200, response.content
        trigger = response.json()["triggers"][0]
        assert trigger["filter_source_drives"] == [drive.pk]
        assert trigger["filter_source_path"] == "Taxes"

    def test_clear(self, admin_client: APIClient) -> None:
        workflow = self.create(
            admin_client,
            filter_source_drives=[SourceDriveFactory().pk],
            filter_source_path="Taxes",
        )
        workflow["triggers"][0]["filter_source_drives"] = None
        trigger = self.put(admin_client, workflow).json()["triggers"][0]
        assert trigger["filter_source_drives"] is None
        assert trigger["filter_source_path"] == "Taxes"
        workflow["triggers"][0]["filter_source_path"] = ""
        trigger = self.put(admin_client, workflow).json()["triggers"][0]
        assert trigger["filter_source_path"] is None
        assert not WorkflowTriggerSourceFilter.objects.exists()

    def test_removed_source_survives_saving_again(
        self,
        admin_client: APIClient,
    ) -> None:
        drive = SourceDriveFactory()
        created = self.create(admin_client, filter_source_drives=[drive.pk])
        drive.delete()
        workflow = admin_client.get(f"{WORKFLOWS}{created['id']}/").json()
        assert workflow["triggers"][0]["filter_source_drives"] == []
        response = self.put(admin_client, workflow)
        assert response.json()["triggers"][0]["filter_source_drives"] == []
        assert WorkflowTriggerSourceFilter.objects.get().only_drives

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("filter_source_path", "*[a"),
            ("filter_source_path", "/../*"),
            ("filter_source_path", "*a" * 11),
            ("filter_source_path", "x" * 256),
            ("filter_source_drives", [4711]),
            ("filter_source_drives", "x"),
        ],
    )
    def test_invalid_values(self, admin_client: APIClient, field, value) -> None:
        response = admin_client.post(
            TRIGGERS,
            trigger_data(**{field: value}),
            format="json",
        )
        assert response.status_code == 400
        assert list(response.json()) == [field]

    @pytest.mark.parametrize("trigger_type", [Type.SCHEDULED, Type.MANUAL])
    def test_other_trigger_types(
        self,
        admin_client: APIClient,
        trigger_type: int,
    ) -> None:
        response = admin_client.post(
            TRIGGERS,
            trigger_data(type=trigger_type, filter_source_path="Taxes"),
            format="json",
        )
        assert response.status_code == 400
        # Neither does a filter get lost by changing the type.
        workflow = self.create(admin_client, filter_source_path="Taxes")
        trigger = workflow["triggers"][0]
        trigger["type"] = trigger_type
        del trigger["filter_source_path"]
        assert self.put(admin_client, workflow).status_code == 400
        trigger["filter_source_path"] = None
        assert self.put(admin_client, workflow).status_code == 200

    def test_trigger_endpoint(self, admin_client: APIClient) -> None:
        drive = SourceDriveFactory()
        created = admin_client.post(
            TRIGGERS,
            trigger_data(filter_source_drives=[drive.pk]),
            format="json",
        ).json()
        assert created["filter_source_drives"] == [drive.pk]
        url = f"{TRIGGERS}{created['id']}/"
        patched = admin_client.patch(
            url,
            {"filter_source_path": "Taxes"},
            format="json",
        ).json()
        assert patched["filter_source_drives"] == [drive.pk]
        assert patched["filter_source_path"] == "Taxes"
        assert admin_client.get(url).json() == patched


class TestExport:
    def test_filter_is_restored(
        self,
        paperless_dirs: PaperlessDirs,
        tmp_path: Path,
    ) -> None:
        drive = SourceDriveFactory()
        make_workflow(Type.DOCUMENT_ADDED, drives=[drive], path="/Taxes/")
        target = tmp_path / "export"
        target.mkdir()
        call_command("document_exporter", target, "--no-progress-bar")
        Workflow.objects.all().delete()
        WorkflowTrigger.objects.all().delete()
        SourceDrive.objects.all().delete()
        assert not WorkflowTriggerSourceFilter.objects.exists()
        call_command("document_importer", target, "--no-progress-bar")
        restored = WorkflowTriggerSourceFilter.objects.get()
        assert restored.only_drives
        assert restored.path == "/Taxes/"
        assert [d.pk for d in restored.drives.all()] == [drive.pk]
        assert restored.trigger == Workflow.objects.get().triggers.get()
