"""Upstream features that read originals work for indexed documents (#37, #42).

The documents here have no stored original (``filename`` is ``None``); their
files live in a dummy source. Every test also checks that the source is left
exactly as it was.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.core import mail
from django.core.management import call_command

from documents.models import Document
from documents.models import ShareLink
from documents.models import Workflow
from documents.models import WorkflowAction
from documents.models import WorkflowActionEmail
from documents.models import WorkflowActionWebhook
from documents.models import WorkflowTrigger
from documents.signals.handlers import run_workflows
from documents.tasks import update_document_content_maybe_archive_file
from documents.zone_ocr import resolve_zone_source
from paperless_testing.factories import DocumentFactory
from sources import access
from sources.access import release_leases
from sources.models import DocumentLocation
from sources.tests.test_access import BackendDummyAdapter
from sources.tests.test_access import _RemoteRaw
from sources.tests.test_access import adapter_registered  # noqa: F401
from sources.tests.test_access import make_external

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from pytest_django.fixtures import Settings
    from rest_framework.test import APIClient


pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("adapter_registered"),
]


@pytest.fixture
def tmp_root(settings: Settings, paperless_dirs) -> Path:
    root = paperless_dirs.data_dir / "sources-tmp"
    settings.SOURCES_TMP_DIR = root
    settings.SOURCES_CACHE_MAX_MB = 0
    return root


@pytest.fixture
def pdf_bytes(simple_digital_pdf_file: Path) -> bytes:
    return simple_digital_pdf_file.read_bytes()


class Indexed:
    """An indexed PDF document with one location in a dummy source."""

    def __init__(self, content: bytes) -> None:
        document = DocumentFactory(
            filename=None,
            title="Invoice",
            mime_type="application/pdf",
            checksum=hashlib.sha256(content).hexdigest(),
            original_filename="doc.pdf",
            content="",
        )
        self.document, self.location, self.backend = make_external(
            content,
            document=document,
        )
        self.location.size = len(content)
        self.location.save()
        self.content = content
        self.before = self.backend.snapshot()

    def assert_source_untouched(self) -> None:
        assert self.backend.snapshot() == self.before

    def make_unavailable(self) -> None:
        self.backend.delete("/Folder/doc.pdf")
        self.before = self.backend.snapshot()


@pytest.fixture
def indexed(tmp_root: Path, pdf_bytes: bytes) -> Iterator[Indexed]:
    yield Indexed(pdf_bytes)
    release_leases()


def leases(tmp_root: Path) -> list[Path]:
    folder = tmp_root / access.LEASES_DIR
    return sorted(folder.rglob("*.*")) if folder.is_dir() else []


def body(response) -> bytes:
    return b"".join(response.streaming_content)


# --------------------------------------------------------------------------
# Download, preview, share links (#42)
# --------------------------------------------------------------------------


class TestDownload:
    def test_download_streams_original(
        self,
        admin_client: APIClient,
        indexed: Indexed,
        tmp_root: Path,
    ) -> None:
        response = admin_client.get(
            f"/api/documents/{indexed.document.pk}/download/",
        )
        assert response.status_code == 200
        assert body(response) == indexed.content
        assert response["Content-Type"] == "application/pdf"
        assert response["Content-Length"] == str(len(indexed.content))
        assert response["Content-Disposition"].startswith("attachment;")
        name = indexed.document.get_public_filename()
        assert f'filename="{name}"' in response["Content-Disposition"]
        indexed.assert_source_untouched()
        assert leases(tmp_root) == [], "downloads stream, no copy is made"

    def test_download_original_requested(
        self,
        admin_client: APIClient,
        indexed: Indexed,
    ) -> None:
        response = admin_client.get(
            f"/api/documents/{indexed.document.pk}/download/?original=true",
        )
        assert response.status_code == 200
        assert body(response) == indexed.content

    def test_download_follow_formatting(
        self,
        admin_client: APIClient,
        indexed: Indexed,
    ) -> None:
        response = admin_client.get(
            f"/api/documents/{indexed.document.pk}/download/?follow_formatting=true",
        )
        assert response.status_code == 200
        name = indexed.document.get_public_filename()
        assert f'filename="{name}"' in response["Content-Disposition"]

    def test_preview_inline(self, admin_client: APIClient, indexed: Indexed) -> None:
        response = admin_client.get(f"/api/documents/{indexed.document.pk}/preview/")
        assert response.status_code == 200
        assert response["Content-Disposition"].startswith("inline;")
        assert body(response) == indexed.content
        assert response.get("ETag") in {None, f'"{indexed.document.checksum}"'}

    def test_archive_is_still_served_locally(
        self,
        admin_client: APIClient,
        indexed: Indexed,
        paperless_dirs,
    ) -> None:
        # update() bypasses the upstream file mover, which would drop the
        # archive filename while the file doesn't exist yet.
        Document.objects.filter(pk=indexed.document.pk).update(
            archive_filename="0000001.pdf",
            archive_checksum="archive",
        )
        doc = Document.objects.get(pk=indexed.document.pk)
        doc.archive_path.parent.mkdir(parents=True, exist_ok=True)
        doc.archive_path.write_bytes(b"%PDF archive")
        response = admin_client.get(f"/api/documents/{doc.pk}/download/")
        assert body(response) == b"%PDF archive"
        assert BackendDummyAdapter.fetch_calls == 0
        response = admin_client.get(f"/api/documents/{doc.pk}/download/?original=true")
        assert body(response) == indexed.content

    def test_unavailable_original_is_404(
        self,
        admin_client: APIClient,
        indexed: Indexed,
    ) -> None:
        indexed.make_unavailable()
        pk = indexed.document.pk
        assert admin_client.get(f"/api/documents/{pk}/download/").status_code == 404
        assert admin_client.get(f"/api/documents/{pk}/preview/").status_code == 404

    def test_falls_back_to_second_location(
        self,
        admin_client: APIClient,
        indexed: Indexed,
    ) -> None:
        indexed.location.drive.priority = 1
        indexed.location.drive.save()
        make_external(indexed.content, document=indexed.document, priority=2)
        indexed.make_unavailable()
        response = admin_client.get(
            f"/api/documents/{indexed.document.pk}/download/",
        )
        assert response.status_code == 200
        assert body(response) == indexed.content

    def test_remote_stream_gets_content_length(
        self,
        admin_client: APIClient,
        indexed: Indexed,
    ) -> None:
        """Remote adapters return non-seekable streams with a known size."""
        content = indexed.content
        with mock.patch.object(
            BackendDummyAdapter,
            "open_stream",
            lambda self, item: io.BufferedReader(_RemoteRaw(content)),
        ):
            response = admin_client.get(
                f"/api/documents/{indexed.document.pk}/download/",
            )
        assert response["Content-Length"] == str(len(content))
        assert body(response) == content

    def test_share_link(self, client, indexed: Indexed) -> None:
        link = ShareLink.objects.create(
            document=indexed.document,
            slug="sharedoriginal",
            file_version=ShareLink.FileVersion.ORIGINAL,
        )
        response = client.get(f"/share/{link.slug}/")
        assert response.status_code == 200
        assert body(response) == indexed.content
        indexed.assert_source_untouched()


class TestShareLinkBundle:
    """#43: share link bundles zip originals like bulk downloads."""

    def test_bundle_contains_original(
        self,
        indexed: Indexed,
        tmp_root: Path,
        paperless_dirs,
    ) -> None:
        from documents.models import ShareLinkBundle
        from documents.tasks import build_share_link_bundle

        bundle = ShareLinkBundle.objects.create(
            slug="bundleoforiginals",
            file_version=ShareLink.FileVersion.ORIGINAL,
        )
        bundle.documents.add(indexed.document)
        build_share_link_bundle.apply(args=[bundle.pk])
        bundle.refresh_from_db()
        assert bundle.status == ShareLinkBundle.Status.READY, bundle.last_error
        with zipfile.ZipFile(bundle.absolute_file_path) as zipf:
            (name,) = zipf.namelist()
            assert zipf.read(name) == indexed.content
        assert leases(tmp_root) == [], "released at the end of the task"
        indexed.assert_source_untouched()


class TestSourceUnreachable:
    """#44: an unreachable source answers 503 with Retry-After, a deleted file
    404; everything stored by paperless stays available."""

    def test_download_and_preview_503(
        self,
        admin_client: APIClient,
        indexed: Indexed,
    ) -> None:
        indexed.backend.available = False
        pk = indexed.document.pk
        for url in (
            f"/api/documents/{pk}/download/",
            f"/api/documents/{pk}/preview/",
            f"/api/documents/{pk}/download/?original=true",
        ):
            response = admin_client.get(url)
            assert response.status_code == 503, url
            assert response["Retry-After"] == str(access.DEFAULT_RETRY_AFTER_SECONDS)
            assert "temporarily unavailable" in response.json()["detail"]

    def test_throttled_retry_after(
        self,
        admin_client: APIClient,
        indexed: Indexed,
    ) -> None:
        from sources.exceptions import Throttled

        def throttled(self, item):
            raise Throttled(42)

        with mock.patch.object(BackendDummyAdapter, "open_stream", throttled):
            response = admin_client.get(
                f"/api/documents/{indexed.document.pk}/download/",
            )
        assert response.status_code == 503
        assert response["Retry-After"] == "42"

    def test_share_link_503(self, client, indexed: Indexed) -> None:
        link = ShareLink.objects.create(
            document=indexed.document,
            slug="unreachable",
            file_version=ShareLink.FileVersion.ORIGINAL,
        )
        indexed.backend.available = False
        response = client.get(f"/share/{link.slug}/")
        assert response.status_code == 503
        assert response["Retry-After"] == str(access.DEFAULT_RETRY_AFTER_SECONDS)

    def test_stored_data_stays_available(
        self,
        admin_client: APIClient,
        indexed: Indexed,
    ) -> None:
        doc = indexed.document
        doc.thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
        doc.thumbnail_path.write_bytes(b"webp")
        indexed.backend.available = False
        assert admin_client.get(f"/api/documents/{doc.pk}/").status_code == 200
        assert admin_client.get(f"/api/documents/{doc.pk}/thumb/").status_code == 200
        response = admin_client.get(f"/api/documents/{doc.pk}/metadata/")
        assert response.status_code == 200
        assert response.json()["original_size"] == len(indexed.content)

    def test_archive_download_needs_no_source(
        self,
        admin_client: APIClient,
        indexed: Indexed,
    ) -> None:
        Document.objects.filter(pk=indexed.document.pk).update(
            archive_filename="0000002.pdf",
            archive_checksum="archive",
        )
        doc = Document.objects.get(pk=indexed.document.pk)
        doc.archive_path.parent.mkdir(parents=True, exist_ok=True)
        doc.archive_path.write_bytes(b"%PDF archive")
        indexed.backend.available = False
        response = admin_client.get(f"/api/documents/{doc.pk}/download/")
        assert response.status_code == 200
        assert body(response) == b"%PDF archive"


# --------------------------------------------------------------------------
# Metadata, bulk download, email (#37)
# --------------------------------------------------------------------------


class TestMetadata:
    def test_metadata_reads_original_and_size_from_location(
        self,
        admin_client: APIClient,
        indexed: Indexed,
        tmp_root: Path,
    ) -> None:
        indexed.location.size = 4711  # proves the size is not measured
        indexed.location.save()
        response = admin_client.get(
            f"/api/documents/{indexed.document.pk}/metadata/",
        )
        assert response.status_code == 200
        data = response.json()
        assert data["original_size"] == 4711
        assert isinstance(data["original_metadata"], list)
        assert data["media_filename"] is None
        assert BackendDummyAdapter.fetch_calls == 1
        assert leases(tmp_root) == [], "the copy is released with the request"
        indexed.assert_source_untouched()

    def test_metadata_with_unavailable_original(
        self,
        admin_client: APIClient,
        indexed: Indexed,
    ) -> None:
        indexed.make_unavailable()
        indexed.location.status = DocumentLocation.Status.DELETED
        indexed.location.save()
        response = admin_client.get(
            f"/api/documents/{indexed.document.pk}/metadata/",
        )
        assert response.status_code == 200
        assert response.json()["original_metadata"] is None
        assert response.json()["original_size"] is None


class TestBulkDownload:
    @pytest.mark.parametrize("content", ["originals", "both", "archive"])
    def test_zip_contains_original(
        self,
        admin_client: APIClient,
        indexed: Indexed,
        content: str,
        tmp_root: Path,
    ) -> None:
        response = admin_client.post(
            "/api/documents/bulk_download/",
            {"documents": [indexed.document.pk], "content": content},
            format="json",
        )
        assert response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(body(response))) as zipf:
            names = zipf.namelist()
            assert len(names) == 1
            assert zipf.read(names[0]) == indexed.content
        assert leases(tmp_root) == []
        indexed.assert_source_untouched()


class TestEmail:
    def test_email_attaches_original(
        self,
        admin_client: APIClient,
        indexed: Indexed,
        settings: Settings,
    ) -> None:
        settings.EMAIL_ENABLED = True
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        response = admin_client.post(
            "/api/documents/email/",
            {
                "documents": [indexed.document.pk],
                "addresses": "someone@example.com",
                "subject": "Doc",
                "message": "Here",
                "use_archive_version": False,
            },
            format="json",
        )
        assert response.status_code == 200, response.content
        (attachment,) = mail.outbox[0].attachments
        assert attachment[0] == indexed.document.get_public_filename()
        assert attachment[1] == indexed.content
        indexed.assert_source_untouched()


# --------------------------------------------------------------------------
# Reprocess, thumbnails, zone OCR (#37 acceptance criteria)
# --------------------------------------------------------------------------


class TestReprocess:
    def test_reprocess_reads_original_from_source(
        self,
        indexed: Indexed,
        tmp_root: Path,
    ) -> None:
        update_document_content_maybe_archive_file(indexed.document.pk)
        doc = Document.objects.get(pk=indexed.document.pk)
        assert "this is a test document" in doc.content.lower()
        assert doc.filename is None, "the original is never stored"
        assert doc.thumbnail_path.is_file()
        indexed.assert_source_untouched()
        assert release_leases() == 1, "one copy for parser, thumbnail and barcodes"
        assert leases(tmp_root) == []
        assert BackendDummyAdapter.fetch_calls == 1

    def test_reprocess_as_task_releases_copy(
        self,
        indexed: Indexed,
        tmp_root: Path,
    ) -> None:
        update_document_content_maybe_archive_file.apply(args=[indexed.document.pk])
        assert leases(tmp_root) == []
        assert "this is a test document" in (
            Document.objects.get(pk=indexed.document.pk).content.lower()
        )

    def test_reprocess_with_unavailable_original_changes_nothing(
        self,
        indexed: Indexed,
    ) -> None:
        indexed.make_unavailable()
        with pytest.raises(FileNotFoundError):
            update_document_content_maybe_archive_file(indexed.document.pk)
        doc = Document.objects.get(pk=indexed.document.pk)
        assert doc.content == ""
        assert doc.archive_filename is None


class TestThumbnails:
    def test_command_regenerates_thumbnail(
        self,
        indexed: Indexed,
        tmp_root: Path,
    ) -> None:
        doc = indexed.document
        assert not doc.thumbnail_path.exists()
        call_command(
            "document_thumbnails",
            "--processes",
            "1",
            "--document",
            str(doc.pk),
            skip_checks=True,
        )
        assert doc.thumbnail_path.is_file()
        assert leases(tmp_root) == []
        indexed.assert_source_untouched()


class TestZoneOcr:
    def test_zone_source_is_leased_original(self, indexed: Indexed) -> None:
        source = resolve_zone_source(indexed.document)
        assert source is not None
        assert source.path.read_bytes() == indexed.content
        assert source.is_image is False
        indexed.assert_source_untouched()

    def test_zone_source_missing(self, indexed: Indexed) -> None:
        indexed.make_unavailable()
        assert resolve_zone_source(indexed.document) is None


# --------------------------------------------------------------------------
# Workflows
# --------------------------------------------------------------------------


def _updated_workflow(action: WorkflowAction) -> Workflow:
    trigger = WorkflowTrigger.objects.create(
        type=WorkflowTrigger.WorkflowTriggerType.DOCUMENT_UPDATED,
    )
    workflow = Workflow.objects.create(name="Workflow", order=0)
    workflow.triggers.add(trigger)
    workflow.actions.add(action)
    return workflow


class TestWorkflows:
    def test_email_action_attaches_original(
        self,
        indexed: Indexed,
        settings: Settings,
    ) -> None:
        settings.EMAIL_ENABLED = True
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        _updated_workflow(
            WorkflowAction.objects.create(
                type=WorkflowAction.WorkflowActionType.EMAIL,
                email=WorkflowActionEmail.objects.create(
                    subject="Doc",
                    body="Body",
                    to="me@example.com",
                    include_document=True,
                ),
            ),
        )
        run_workflows(
            WorkflowTrigger.WorkflowTriggerType.DOCUMENT_UPDATED,
            indexed.document,
        )
        (attachment,) = mail.outbox[0].attachments
        assert attachment[0] == "doc.pdf"
        assert attachment[1] == indexed.content
        indexed.assert_source_untouched()

    def test_webhook_action_includes_original(self, indexed: Indexed) -> None:
        _updated_workflow(
            WorkflowAction.objects.create(
                type=WorkflowAction.WorkflowActionType.WEBHOOK,
                webhook=WorkflowActionWebhook.objects.create(
                    use_params=False,
                    body="x",
                    url="http://paperless-ngx.com",
                    include_document=True,
                ),
            ),
        )
        with mock.patch(
            "documents.workflows.webhooks.send_webhook.apply_async",
        ) as send:
            run_workflows(
                WorkflowTrigger.WorkflowTriggerType.DOCUMENT_UPDATED,
                indexed.document,
            )
        files = send.call_args.kwargs["kwargs"]["files"]
        assert files["file"][1] == indexed.content
        indexed.assert_source_untouched()

    def test_workflow_without_file_does_not_fetch(self, indexed: Indexed) -> None:
        _updated_workflow(
            WorkflowAction.objects.create(
                type=WorkflowAction.WorkflowActionType.WEBHOOK,
                webhook=WorkflowActionWebhook.objects.create(
                    use_params=False,
                    body="x",
                    url="http://paperless-ngx.com",
                    include_document=False,
                ),
            ),
        )
        with mock.patch("documents.workflows.webhooks.send_webhook.apply_async"):
            run_workflows(
                WorkflowTrigger.WorkflowTriggerType.DOCUMENT_UPDATED,
                indexed.document,
            )
        assert BackendDummyAdapter.fetch_calls == 0
