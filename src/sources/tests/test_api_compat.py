"""REST API compatibility for mobile apps and AI tools (#60).

Two parts:

* The fork's OpenAPI schema is compared with the schema of the upstream release
  it is based on (``_fork/openapi/upstream.json``). Only additions are allowed,
  see :mod:`sources.tests.openapi_compat`.
* The requests paperless-ai and paperless-gpt send are replayed against an
  indexed document (no stored original, file in a source). Every test checks
  that the source is left exactly as it was.

The request lists were taken from the clients' sources (paperless-gpt
``paperless.go``, paperless-ai ``src/server/paperless/client.ts`` and
``src/server/backend/paperless.ts``); keep them in sync when the clients add
calls. The manual check with a mobile app is in ``_fork/API.md``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from drf_spectacular.generators import SchemaGenerator

from documents import tasks
from documents.bulk_operations import execute_bulk_operation
from documents.models import Correspondent
from documents.models import CustomField
from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import DocumentType
from documents.models import Note
from documents.models import Tag
from documents.search import get_backend
from paperless_testing.factories import CorrespondentFactory
from paperless_testing.factories import DocumentTypeFactory
from paperless_testing.factories import TagFactory
from sources.models import DocumentLocation
from sources.tests.openapi_compat import compare_schemas
from sources.tests.test_access import adapter_registered  # noqa: F401
from sources.tests.test_upstream_reads import Indexed
from sources.tests.test_upstream_reads import body
from sources.tests.test_upstream_reads import indexed  # noqa: F401
from sources.tests.test_upstream_reads import pdf_bytes  # noqa: F401
from sources.tests.test_upstream_reads import tmp_root  # noqa: F401

if TYPE_CHECKING:
    from rest_framework.test import APIClient

BASELINE = Path(__file__).resolve().parents[3] / "_fork" / "openapi" / "upstream.json"


# --------------------------------------------------------------------------
# Schema compared with the upstream release
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def baseline() -> dict:
    return json.loads(BASELINE.read_text())


@pytest.fixture(scope="module")
def fork_schema() -> dict:
    schema = SchemaGenerator().get_schema(request=None, public=True)
    # Same normalisation as the baseline file (lazy strings, tuples).
    return json.loads(json.dumps(schema, default=str))


class TestSchemaAgainstUpstream:
    def test_baseline_is_an_upstream_schema(self, baseline: dict) -> None:
        assert baseline["x-fork-baseline"]["commit"]
        assert "/api/documents/" in baseline["paths"]
        assert not [p for p in baseline["paths"] if p.startswith("/api/sources/")]

    def test_fork_only_adds_to_the_upstream_api(
        self,
        baseline: dict,
        fork_schema: dict,
    ) -> None:
        problems = compare_schemas(baseline, fork_schema)
        assert not problems, (
            "The REST API changed incompatibly compared with upstream "
            f"{baseline['x-fork-baseline']['ref']}:\n  " + "\n  ".join(problems)
        )

    def test_fork_adds_only_sources_paths(
        self,
        baseline: dict,
        fork_schema: dict,
    ) -> None:
        added = set(fork_schema["paths"]) - set(baseline["paths"])
        assert added
        assert all(p.startswith("/api/sources/") for p in added), added


def schema(**paths) -> dict:
    return {"paths": paths, "components": {"schemas": {}}}


def operation(**kwargs) -> dict:
    return {"operationId": "op", "responses": {"200": {"description": "ok"}}} | kwargs


def obj(required: list[str] | None = None, **properties) -> dict:
    result = {"type": "object", "properties": properties}
    if required is not None:
        result["required"] = required
    return result


def json_body(spec: dict) -> dict:
    return {"content": {"application/json": {"schema": spec}}}


class TestCompareSchemas:
    """Unit tests of the compatibility rules themselves."""

    @pytest.fixture
    def old(self) -> dict:
        return {
            "openapi": "3.0.3",
            "paths": {
                "/api/things/": {
                    "get": operation(
                        parameters=[
                            {
                                "in": "query",
                                "name": "page",
                                "schema": {"type": "integer"},
                            },
                        ],
                        responses={
                            "200": json_body({"$ref": "#/components/schemas/Thing"}),
                        },
                    ),
                    "post": operation(
                        requestBody=json_body(
                            {"$ref": "#/components/schemas/ThingRequest"},
                        ),
                    ),
                },
            },
            "components": {
                "schemas": {
                    "Thing": obj(
                        ["id"],
                        id={"type": "integer", "readOnly": True},
                        kind={"$ref": "#/components/schemas/KindEnum"},
                    ),
                    "ThingRequest": obj(["name"], name={"type": "string"}),
                    "KindEnum": {"type": "string", "enum": ["a", "b"]},
                },
            },
        }

    def change(self, old: dict, edit) -> list[str]:
        new = copy.deepcopy(old)
        edit(new)
        return compare_schemas(old, new)

    def test_identical(self, old: dict) -> None:
        assert compare_schemas(old, old) == []

    @pytest.mark.parametrize(
        "edit",
        [
            pytest.param(
                lambda s: s["paths"].update({"/api/new/": {"get": operation()}}),
                id="new path",
            ),
            pytest.param(
                lambda s: s["paths"]["/api/things/"].update(
                    {"delete": operation(operationId="del")},
                ),
                id="new operation",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["Thing"]["properties"].update(
                    {"extra": {"type": "boolean"}},
                ),
                id="new response field",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["ThingRequest"][
                    "properties"
                ].update({"extra": {"type": "boolean"}}),
                id="new optional request field",
            ),
            pytest.param(
                lambda s: s["paths"]["/api/things/"]["get"]["parameters"].append(
                    {"in": "query", "name": "extra", "schema": {"type": "string"}},
                ),
                id="new optional parameter",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["KindEnum"]["enum"].append("c"),
                id="new enum value",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["Thing"]["required"].append(
                    "kind",
                ),
                id="response field now always present",
            ),
            pytest.param(
                lambda s: s["paths"]["/api/things/"]["get"]["responses"].update(
                    {"404": {"description": "gone"}},
                ),
                id="new response code",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["Thing"].update(
                    {"description": "changed docs"},
                ),
                id="documentation",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"].update({"New": obj()}),
                id="new component",
            ),
        ],
    )
    def test_additive_changes_pass(self, old: dict, edit) -> None:
        assert self.change(old, edit) == []

    @pytest.mark.parametrize(
        ("edit", "expected"),
        [
            pytest.param(
                lambda s: s["paths"].pop("/api/things/"),
                "paths./api/things/: path removed",
                id="removed path",
            ),
            pytest.param(
                lambda s: s["paths"]["/api/things/"].pop("post"),
                "paths./api/things/.post: operation removed",
                id="removed operation",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["Thing"]["properties"].pop(
                    "kind",
                ),
                "components.schemas.Thing.properties.kind: entry removed",
                id="removed response field",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["Thing"]["properties"][
                    "id"
                ].update({"type": "string"}),
                "components.schemas.Thing.properties.id.type: changed from "
                "'integer' to 'string'",
                id="changed type",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["Thing"]["properties"][
                    "id"
                ].update({"nullable": True}),
                "components.schemas.Thing.properties.id.nullable: added True",
                id="now nullable",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["ThingRequest"].update(
                    {"required": ["name", "other"]},
                ),
                "components.schemas.ThingRequest.required: newly required ['other']",
                id="new required request field",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["Thing"].update(
                    {"required": []},
                ),
                "components.schemas.Thing.required: no longer required ['id']",
                id="response field may be missing",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["KindEnum"].update(
                    {"enum": ["a"]},
                ),
                "components.schemas.KindEnum.enum: values removed ['b']",
                id="removed enum value",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"].pop("KindEnum"),
                "components.schemas.KindEnum: component removed",
                id="removed component",
            ),
            pytest.param(
                lambda s: s["components"]["schemas"]["Thing"]["properties"][
                    "kind"
                ].update({"$ref": "#/components/schemas/Kind2Enum"}),
                "components.schemas.Thing.properties.kind.$ref: changed from "
                "'#/components/schemas/KindEnum' to '#/components/schemas/Kind2Enum'",
                id="renamed component reference",
            ),
            pytest.param(
                lambda s: s["paths"]["/api/things/"]["get"]["parameters"].clear(),
                "paths./api/things/.get.parameters[query:page]: parameter removed",
                id="removed parameter",
            ),
            pytest.param(
                lambda s: s["paths"]["/api/things/"]["get"]["parameters"].append(
                    {"in": "query", "name": "must", "required": True},
                ),
                "paths./api/things/.get.parameters[query:must]: new required parameter",
                id="new required parameter",
            ),
            pytest.param(
                lambda s: s["paths"]["/api/things/"]["get"]["responses"].pop("200"),
                "paths./api/things/.get.responses.200: entry removed",
                id="removed response code",
            ),
            pytest.param(
                lambda s: s["paths"]["/api/things/"]["get"].update(
                    {"operationId": "renamed"},
                ),
                "paths./api/things/.get: operationId changed from 'op' to 'renamed'",
                id="renamed operation",
            ),
            pytest.param(
                lambda s: s["paths"]["/api/things/"]["post"].pop("requestBody"),
                "paths./api/things/.post.requestBody: removed",
                id="removed request body",
            ),
            pytest.param(
                lambda s: s["paths"]["/api/things/"]["get"].update(
                    {"requestBody": {"required": True}},
                ),
                "paths./api/things/.get.requestBody: new required request body",
                id="new required request body",
            ),
        ],
    )
    def test_breaking_changes_are_reported(
        self,
        old: dict,
        edit,
        expected: str,
    ) -> None:
        assert self.change(old, edit) == [expected]


# --------------------------------------------------------------------------
# Requests of paperless-gpt and paperless-ai on an indexed document
# --------------------------------------------------------------------------


@pytest.fixture
def doc(indexed: Indexed, paperless_dirs) -> Indexed:  # noqa: F811
    """The indexed document as the AI tools find it: OCR text, thumbnail."""
    document = indexed.document
    document.content = "Invoice ACME 2026 total 42 EUR"
    document.save()
    document.thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
    document.thumbnail_path.write_bytes(b"RIFF\x00\x00\x00\x00WEBPthumb")
    return indexed


def results_ids(response) -> list[int]:
    assert response.status_code == 200, response.content
    return [d["id"] for d in response.json()["results"]]


@pytest.mark.django_db
@pytest.mark.usefixtures("adapter_registered")
class TestPaperlessGpt:
    """Calls from paperless-gpt (``paperless.go``)."""

    def test_find_documents_by_tag_and_read_them(
        self,
        admin_client: APIClient,
        doc: Indexed,
    ) -> None:
        tag = TagFactory(name="paperless-gpt")
        doc.document.tags.add(tag)

        response = admin_client.get("/api/tags/", {"page_size": 1000})
        assert tag.pk in results_ids(response)
        response = admin_client.get("/api/tags/", {"name__iexact": "PAPERLESS-GPT"})
        assert results_ids(response) == [tag.pk]
        assert response.json()["results"][0]["document_count"] == 1

        response = admin_client.get(
            "/api/documents/",
            {"tags__name__iexact": "paperless-gpt", "page_size": 25},
        )
        assert results_ids(response) == [doc.document.pk]
        listed = response.json()["results"][0]
        assert listed["content"] == doc.document.content
        assert listed["original_file_name"] == "doc.pdf"

        response = admin_client.get(
            "/api/documents/",
            {
                "content__icontains": "acme",
                "fields": "id,content",
                "ordering": "id",
                "page_size": 10,
                "page": 1,
            },
        )
        assert response.json()["results"] == [
            {"id": doc.document.pk, "content": doc.document.content},
        ]
        response = admin_client.get(
            "/api/documents/",
            {"ordering": "-added", "page_size": 10},
        )
        assert results_ids(response) == [doc.document.pk]
        doc.assert_source_untouched()

    def test_download_and_thumbnail(
        self,
        admin_client: APIClient,
        doc: Indexed,
    ) -> None:
        pk = doc.document.pk
        response = admin_client.get(f"/api/documents/{pk}/download/")
        assert response.status_code == 200
        assert body(response) == doc.content
        response = admin_client.get(f"/api/documents/{pk}/download/?original=true")
        assert response.status_code == 200
        assert body(response) == doc.content
        response = admin_client.get(f"/api/documents/{pk}/thumb/")
        assert response.status_code == 200
        assert b"".join(response.streaming_content).startswith(b"RIFF")
        doc.assert_source_untouched()

    def test_apply_suggestions(self, admin_client: APIClient, doc: Indexed) -> None:
        pk = doc.document.pk
        response = admin_client.get("/api/correspondents/", {"page_size": 9999})
        assert response.status_code == 200
        response = admin_client.post(
            "/api/correspondents/",
            {"name": "ACME"},
            format="json",
        )
        assert response.status_code == 201, response.content
        correspondent = response.json()["id"]
        response = admin_client.post("/api/tags/", {"name": "invoice"}, format="json")
        assert response.status_code == 201, response.content
        tag = response.json()["id"]
        doc_type = DocumentTypeFactory(name="Invoice")
        assert (
            admin_client.get("/api/document_types/", {"page_size": 1000}).status_code
            == 200
        )
        field = CustomField.objects.create(
            name="Amount",
            data_type=CustomField.FieldDataType.MONETARY,
        )
        assert admin_client.get("/api/custom_fields/").status_code == 200

        response = admin_client.patch(
            f"/api/documents/{pk}/",
            {
                "title": "ACME invoice",
                "tags": [tag],
                "correspondent": correspondent,
                "document_type": doc_type.pk,
                "created": "2026-03-01",
                "custom_fields": [{"field": field.pk, "value": "EUR42.00"}],
            },
            format="json",
        )
        assert response.status_code == 200, response.content

        document = Document.objects.get(pk=pk)
        assert document.title == "ACME invoice"
        assert list(document.tags.values_list("pk", flat=True)) == [tag]
        assert document.correspondent_id == correspondent
        assert document.document_type == doc_type
        assert str(document.created) == "2026-03-01"
        assert CustomFieldInstance.objects.get(document=document).value == "EUR42.00"
        # Still the same indexed document: no file in media, location kept.
        assert document.filename is None
        assert DocumentLocation.objects.filter(document=document).count() == 1
        doc.assert_source_untouched()

    def test_ocr_result_as_new_version(
        self,
        admin_client: APIClient,
        doc: Indexed,
        simple_digital_pdf_file: Path,
    ) -> None:
        """paperless-gpt's OCR stores its result with ``update_version``.

        The new version is an upstream document in paperless' own storage;
        the original in the source stays as it is.
        """
        pk = doc.document.pk
        with (
            simple_digital_pdf_file.open("rb") as upload,
            mock.patch.object(tasks.consume_file, "apply_async") as apply_async,
        ):
            apply_async.return_value.id = "task-1"
            response = admin_client.post(
                f"/api/documents/{pk}/update_version/",
                {"document": upload, "version_label": "OCR"},
            )
        assert response.status_code == 200, response.content
        assert response.json() == "task-1"
        kwargs = apply_async.call_args.kwargs["kwargs"]
        assert kwargs["input_doc"].root_document_id == pk

        tasks.consume_file(kwargs["input_doc"], kwargs["overrides"])

        version = Document.objects.get(root_document_id=pk)
        assert version.version_label == "OCR"
        assert version.filename  # stored in paperless' media
        assert version.source_path.is_file()
        assert DocumentLocation.objects.filter(document_id=pk).count() == 1
        doc.assert_source_untouched()

    def test_task_status(self, admin_client: APIClient) -> None:
        response = admin_client.get("/api/tasks/", {"task_id": "unknown"})
        assert response.status_code == 200
        assert response.json()["results"] == []


@pytest.mark.django_db
@pytest.mark.usefixtures("adapter_registered")
class TestPaperlessAi:
    """Calls from paperless-ai (``src/server/paperless/client.ts`` and
    ``src/server/backend/paperless.ts``)."""

    LIST_FIELDS = (
        "id,title,created,modified,added,tags,correspondent,document_type,"
        "storage_path,owner,archive_serial_number,original_file_name,"
        "archived_file_name,mime_type,page_count,custom_fields,notes,versions"
    )

    def test_session_setup(self, admin_client: APIClient) -> None:
        for path in ("/api/ui_settings/", "/api/users/", "/api/statistics/"):
            assert admin_client.get(path).status_code == 200, path

    def test_list_and_filter(self, admin_client: APIClient, doc: Indexed) -> None:
        tag = TagFactory()
        correspondent = CorrespondentFactory()
        doc.document.tags.add(tag)
        doc.document.correspondent = correspondent
        doc.document.save()
        get_backend().add_or_update(doc.document)

        response = admin_client.get(
            "/api/documents/",
            {"fields": self.LIST_FIELDS, "ordering": "-created", "page_size": 100},
        )
        assert results_ids(response) == [doc.document.pk]
        listed = response.json()["results"][0]
        assert set(listed) == set(self.LIST_FIELDS.split(","))
        assert listed["mime_type"] == "application/pdf"

        for query in (
            {"tags__id__in": tag.pk},
            {"tags__id__all": tag.pk},
            {"correspondent__id__in": correspondent.pk},
            {"query": "acme"},
            {"page_size": 1, "fields": "id"},
        ):
            response = admin_client.get("/api/documents/", query)
            assert results_ids(response) == [doc.document.pk], query
        response = admin_client.get("/api/documents/", {"tags__id__none": tag.pk})
        assert results_ids(response) == []

        response = admin_client.post(
            "/api/documents/selection_data/",
            {"documents": [doc.document.pk]},
            format="json",
        )
        assert response.status_code == 200
        assert {t["id"] for t in response.json()["selected_tags"]} == {tag.pk}
        assert admin_client.get("/api/documents/next_asn/").status_code == 200
        doc.assert_source_untouched()

    def test_read_document_metadata_and_file(
        self,
        admin_client: APIClient,
        doc: Indexed,
    ) -> None:
        pk = doc.document.pk
        response = admin_client.get(f"/api/documents/{pk}/")
        assert response.status_code == 200
        assert response.json()["content"] == doc.document.content
        response = admin_client.get(f"/api/documents/{pk}/metadata/")
        assert response.status_code == 200
        assert response.json()["original_checksum"] == doc.document.checksum
        assert response.json()["has_archive_version"] is False
        response = admin_client.get(f"/api/documents/{pk}/download/?original=true")
        assert body(response) == doc.content
        doc.assert_source_untouched()

    def test_apply_metadata(self, admin_client: APIClient, doc: Indexed) -> None:
        pk = doc.document.pk
        tag = admin_client.post(
            "/api/tags/",
            {"name": "ai-processed", "matching_algorithm": 0},
            format="json",
        ).json()["id"]
        correspondent = admin_client.post(
            "/api/correspondents/",
            {"name": "ACME", "matching_algorithm": 0},
            format="json",
        ).json()["id"]
        doc_type = admin_client.post(
            "/api/document_types/",
            {"name": "Invoice", "matching_algorithm": 0},
            format="json",
        ).json()["id"]
        field = admin_client.post(
            "/api/custom_fields/",
            {"name": "Total", "data_type": "string"},
            format="json",
        ).json()["id"]
        response = admin_client.patch(
            f"/api/tags/{tag}/",
            {"owner": None},
            format="json",
        )
        assert response.status_code == 200

        response = admin_client.patch(
            f"/api/documents/{pk}/",
            {
                "title": "Invoice ACME",
                "tags": [tag],
                "correspondent": correspondent,
                "document_type": doc_type,
                "custom_fields": [{"field": field, "value": "42 EUR"}],
                "archive_serial_number": 7,
            },
            format="json",
        )
        assert response.status_code == 200, response.content

        document = Document.objects.get(pk=pk)
        assert document.title == "Invoice ACME"
        assert document.archive_serial_number == 7
        assert document.correspondent == Correspondent.objects.get(pk=correspondent)
        assert document.document_type == DocumentType.objects.get(pk=doc_type)
        assert list(document.tags.all()) == [Tag.objects.get(pk=tag)]
        assert document.filename is None
        doc.assert_source_untouched()

    def test_bulk_edit_and_notes(self, admin_client: APIClient, doc: Indexed) -> None:
        pk = doc.document.pk
        tag = TagFactory()

        def run_now(*, kwargs: dict, headers: dict) -> mock.Mock:
            execute_bulk_operation(**kwargs)
            return mock.Mock(id="bulk-1")

        with (
            mock.patch("documents.bulk_operations.bulk_update_documents"),
            mock.patch(
                "documents.views.execute_bulk_operation.apply_async",
                side_effect=run_now,
            ),
        ):
            response = admin_client.post(
                "/api/documents/bulk_edit/",
                {
                    "documents": [pk],
                    "method": "add_tag",
                    "parameters": {"tag": tag.pk},
                },
                format="json",
            )
        assert response.status_code == 200, response.content
        assert doc.document.tags.filter(pk=tag.pk).exists()

        response = admin_client.post(
            f"/api/documents/{pk}/notes/",
            {"note": "Checked by AI"},
            format="json",
        )
        assert response.status_code == 200, response.content
        assert Note.objects.get(document_id=pk).note == "Checked by AI"
        doc.assert_source_untouched()

    def test_delete_moves_to_trash_and_keeps_the_original(
        self,
        admin_client: APIClient,
        doc: Indexed,
    ) -> None:
        pk = doc.document.pk
        response = admin_client.delete(f"/api/documents/{pk}/")
        assert response.status_code == 204
        assert Document.deleted_objects.filter(pk=pk).exists()
        response = admin_client.post(
            "/api/trash/",
            {"action": "empty", "documents": [pk]},
            format="json",
        )
        assert response.status_code == 200, response.content
        assert not Document.global_objects.filter(pk=pk).exists()
        doc.assert_source_untouched()
