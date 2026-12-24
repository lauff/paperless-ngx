"""Page and file operations are rejected for indexed documents (#51)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import pytest
from rest_framework import serializers

from paperless_testing.factories import DocumentFactory
from sources.models import DocumentLocation
from sources.operations import BLOCKED_OPERATIONS
from sources.operations import indexed_document_ids
from sources.operations import is_blocked_operation
from sources.operations import operation_name
from sources.operations import reject_file_operations
from sources.testing.factories import DocumentLocationFactory

if TYPE_CHECKING:
    from rest_framework.test import APIClient

    from documents.models import Document

pytestmark = pytest.mark.django_db


def indexed_doc(**kwargs: Any) -> Document:
    doc = DocumentFactory(
        filename=None,
        mime_type="application/pdf",
        page_count=3,
        **kwargs,
    )
    DocumentLocationFactory(document=doc)
    return doc


def upstream_doc(**kwargs: Any) -> Document:
    return DocumentFactory(
        mime_type="application/pdf",
        page_count=3,
        **kwargs,
    )


# --------------------------------------------------------------------------
# Unit
# --------------------------------------------------------------------------


class TestIndexedDocumentIds:
    def test_empty(self, django_assert_num_queries) -> None:
        with django_assert_num_queries(0):
            assert indexed_document_ids([]) == []

    def test_only_indexed_documents(self) -> None:
        indexed = indexed_doc()
        upstream = upstream_doc(filename="0000001.pdf")
        assert indexed_document_ids([indexed.pk, upstream.pk]) == [indexed.pk]

    def test_stored_original_with_location_is_not_indexed(self) -> None:
        """A document with a stored original and a location."""
        doc = upstream_doc(filename="0000002.pdf")
        DocumentLocationFactory(document=doc)
        assert indexed_document_ids([doc.pk]) == []

    def test_document_without_location_is_not_indexed(self) -> None:
        doc = upstream_doc(filename=None)
        assert indexed_document_ids([doc.pk]) == []

    def test_any_location_status_counts(self) -> None:
        doc = indexed_doc()
        DocumentLocation.objects.filter(document=doc).update(
            status=DocumentLocation.Status.DELETED,
        )
        assert indexed_document_ids([doc.pk]) == [doc.pk]

    def test_indexed_version_reports_requested_root(self) -> None:
        root = upstream_doc(filename="0000003.pdf")
        version = indexed_doc(root_document=root)
        assert indexed_document_ids([root.pk]) == [root.pk]
        assert indexed_document_ids([version.pk]) == [version.pk]

    def test_version_of_an_indexed_document(self) -> None:
        root = indexed_doc()
        version = upstream_doc(filename=None, root_document=root)
        assert indexed_document_ids([version.pk]) == [version.pk]
        assert indexed_document_ids([root.pk, version.pk]) == [root.pk]


class TestRejectFileOperations:
    @pytest.mark.parametrize("name", sorted(BLOCKED_OPERATIONS))
    def test_blocked_for_indexed(self, name: str) -> None:
        doc = indexed_doc()
        with pytest.raises(serializers.ValidationError) as exc_info:
            reject_file_operations(name, [doc.pk])
        message = str(exc_info.value.detail["documents"][0])
        assert str(doc.pk) in message
        assert "indexed from a source" in message

    @pytest.mark.parametrize("name", sorted(BLOCKED_OPERATIONS))
    def test_allowed_for_upstream(self, name: str) -> None:
        reject_file_operations(name, [upstream_doc(filename="u.pdf").pk])

    @pytest.mark.parametrize(
        "name",
        ["reprocess", "delete", "add_tag", "set_permissions", "run_zone_ocr"],
    )
    def test_other_operations_allowed(
        self,
        name: str,
        django_assert_num_queries,
    ) -> None:
        doc = indexed_doc()
        with django_assert_num_queries(0):
            reject_file_operations(name, [doc.pk])

    def test_root_document_parameter_is_checked(self) -> None:
        target = indexed_doc()
        others = [upstream_doc(filename=f"{i}.pdf").pk for i in range(2)]
        with pytest.raises(serializers.ValidationError):
            reject_file_operations(
                "merge_as_versions",
                others,
                {"root_document_id": target.pk},
            )

    def test_names_all_blocked_documents(self) -> None:
        docs = [indexed_doc(), indexed_doc()]
        with pytest.raises(serializers.ValidationError) as exc_info:
            reject_file_operations("merge", [d.pk for d in docs])
        message = str(exc_info.value.detail["documents"][0])
        assert all(str(d.pk) in message for d in docs)

    def test_operation_name(self) -> None:
        def rotate() -> None: ...

        assert operation_name(rotate) == "rotate"
        assert operation_name("split") == "split"
        assert operation_name(object()) == ""
        assert is_blocked_operation(rotate)
        assert not is_blocked_operation("reprocess")


# --------------------------------------------------------------------------
# API: every operation endpoint
# --------------------------------------------------------------------------


def _operation_requests(
    docs: list[Document],
) -> dict[str, tuple[str, str, dict[str, Any]]]:
    """operation -> (patch target, URL, payload) for each blocked operation."""
    first = docs[0].pk
    ids = [d.pk for d in docs]
    return {
        "rotate": (
            "documents.views.bulk_edit.rotate",
            "/api/documents/rotate/",
            {"documents": [first], "degrees": 90},
        ),
        "merge": (
            "documents.views.bulk_edit.merge",
            "/api/documents/merge/",
            {"documents": ids},
        ),
        "merge_as_versions": (
            "documents.views.bulk_edit.merge_as_versions",
            "/api/documents/merge_as_versions/",
            {"documents": ids, "root_document_id": first},
        ),
        "edit_pdf": (
            "documents.views.bulk_edit.edit_pdf",
            "/api/documents/edit_pdf/",
            {"documents": [first], "operations": [{"page": 1}]},
        ),
        "remove_password": (
            "documents.views.bulk_edit.remove_password",
            "/api/documents/remove_password/",
            {"documents": [first], "password": "secret"},
        ),
        "split": (
            "documents.serialisers.bulk_edit.split",
            "/api/documents/bulk_edit/",
            {"documents": [first], "method": "split", "parameters": {"pages": "1"}},
        ),
        "delete_pages": (
            "documents.serialisers.bulk_edit.delete_pages",
            "/api/documents/bulk_edit/",
            {
                "documents": [first],
                "method": "delete_pages",
                "parameters": {"pages": [1]},
            },
        ),
    }


def _post(
    client: APIClient,
    name: str,
    docs: list[Document],
) -> tuple[Any, mock.MagicMock]:
    """Post the operation; returns the response and the queueing mock."""
    target, url, payload = _operation_requests(docs)[name]
    with (
        mock.patch(target) as operation,
        mock.patch("documents.views.execute_bulk_operation.apply_async") as queue,
    ):
        operation.__name__ = name
        queue.return_value = mock.Mock(id="task-id")
        response = client.post(url, payload, format="json")
    return response, queue


class TestApi:
    def test_every_blocked_operation_has_a_request(self) -> None:
        assert set(_operation_requests([upstream_doc()])) == BLOCKED_OPERATIONS

    @pytest.mark.parametrize("name", sorted(BLOCKED_OPERATIONS))
    def test_rejected_for_indexed_document(
        self,
        admin_client: APIClient,
        name: str,
    ) -> None:
        docs = [indexed_doc(), upstream_doc(filename="other.pdf")]
        response, queue = _post(admin_client, name, docs)
        assert response.status_code == 400, response.content
        assert "indexed from a source" in response.json()["documents"][0]
        queue.assert_not_called()

    @pytest.mark.parametrize("name", sorted(BLOCKED_OPERATIONS))
    def test_allowed_for_upstream_documents(
        self,
        admin_client: APIClient,
        name: str,
    ) -> None:
        docs = [upstream_doc(filename="a.pdf"), upstream_doc(filename="b.pdf")]
        response, queue = _post(admin_client, name, docs)
        assert response.status_code == 200, response.content
        queue.assert_called_once()
        assert queue.call_args.kwargs["kwargs"]["operation"] == name

    def test_permissions_are_checked_first(
        self,
        rest_api_client: APIClient,
        django_user_model,
    ) -> None:
        """Without permission the answer stays 403, nothing is revealed."""
        user = django_user_model.objects.create_user("plain")
        rest_api_client.force_authenticate(user)
        other = django_user_model.objects.create_user("owner")
        doc = indexed_doc(owner=other)
        response, queue = _post(rest_api_client, "rotate", [doc])
        assert response.status_code == 403
        queue.assert_not_called()

    def test_reprocess_still_allowed(self, admin_client: APIClient) -> None:
        doc = indexed_doc()
        with mock.patch(
            "documents.views.execute_bulk_operation.apply_async",
            return_value=mock.Mock(id="task-id"),
        ) as queue:
            response = admin_client.post(
                "/api/documents/reprocess/",
                {"documents": [doc.pk]},
                format="json",
            )
        assert response.status_code == 200
        assert queue.call_args.kwargs["kwargs"]["operation"] == "reprocess"
