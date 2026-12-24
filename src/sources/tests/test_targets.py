"""Where the file of a document belongs (#46, #187, #191)."""

from __future__ import annotations

import datetime
import uuid
from typing import TYPE_CHECKING
from typing import Any

import pytest

from documents.models import Correspondent
from documents.models import Document
from documents.models import StoragePath
from documents.models import Tag
from paperless_testing.factories import DocumentFactory
from sources import targets
from sources.models import PathRule
from sources.models import SourceAccount
from sources.models import StoragePathTarget
from sources.targets import NotAllowed
from sources.targets import Target
from sources.targets import TargetError
from sources.testing.cloud import Cloud
from sources.testing.cloud import CloudAdapter

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper


@pytest.fixture
def invoices(cloud: Cloud) -> StoragePath:
    return cloud.storage_path(
        "Invoices/{{ correspondent }}/{{ created_year }}/{{ title }}",
    )


def stored(**kwargs: Any) -> Document:
    """A document whose original is stored by paperless."""
    return DocumentFactory(filename=f"{uuid.uuid4().hex}.pdf", **kwargs)


def upload(document: Document) -> Target | None:
    """Target of a new upload, ``None`` if it stays with paperless."""
    wish = targets.wanted(document, new_upload=True)
    return targets.upload_target(document, wish) if wish.path else None


@pytest.mark.django_db
class TestUploadTarget:
    def test_storage_path_with_correspondent_and_date(
        self,
        cloud: Cloud,
        invoices: StoragePath,
    ) -> None:
        document = stored(
            title="Power bill",
            correspondent=Correspondent.objects.create(name="ACME"),
            storage_path=invoices,
            created=datetime.date(2026, 3, 4),
            mime_type="application/pdf",
        )
        target = upload(document)
        assert target.drive == cloud.drive
        assert target.folder == "/Invoices/ACME/2026"
        assert target.name == "Power bill.pdf"
        assert target.display == "/business/Invoices/ACME/2026/Power bill.pdf"

    def test_tags_in_template(self, cloud: Cloud) -> None:
        path = cloud.storage_path("{{ tag_list }}/{{ title }}")
        document = stored(title="T", storage_path=path, mime_type="image/png")
        document.tags.add(Tag.objects.create(name="tax"))
        target = upload(document)
        assert target.folder == "/tax"
        assert target.name == "T.png"

    def test_file_in_drive_root(self, cloud: Cloud) -> None:
        path = cloud.storage_path("{{ title }}")
        document = stored(
            title="scan",
            storage_path=path,
            mime_type="application/pdf",
        )
        target = upload(document)
        assert (target.folder, target.name) == ("/", "scan.pdf")

    def test_default_path_without_storage_path(
        self,
        cloud: Cloud,
        settings: SettingsWrapper,
    ) -> None:
        settings.SOURCES_UPLOAD_DEFAULT_PATH = (
            "business/Scans/{{ created_year }}/{{ title }}"
        )
        document = stored(
            title="letter",
            created=datetime.date(2025, 1, 2),
            mime_type="application/pdf",
        )
        assert upload(document).path == "/Scans/2025/letter.pdf"

    def test_stays_without_storage_path(self, cloud: Cloud) -> None:
        assert upload(stored()) is None

    def test_stays_with_another_location(self, cloud: Cloud) -> None:
        """Even if the path starts with a short name: it is only a folder."""
        plain = StoragePath.objects.create(name="P", path="business/{{ title }}")
        assert upload(stored(storage_path=plain)) is None
        for location in (
            StoragePathTarget.Location.CURRENT,
            StoragePathTarget.Location.PAPERLESS,
        ):
            path = cloud.storage_path(f"business/{location}/x", location)
            assert upload(stored(storage_path=path)) is None

    def test_removed_source(self, cloud: Cloud, invoices: StoragePath) -> None:
        document = stored(storage_path=invoices)
        cloud.drive.delete()
        with pytest.raises(TargetError, match=r"'Business' .* was removed"):
            upload(document)

    def test_read_only(self, cloud: Cloud, invoices: StoragePath) -> None:
        cloud.set_mode("read_only")
        with pytest.raises(TargetError, match="read only"):
            upload(stored(storage_path=invoices))

    def test_missing_write_permission(
        self,
        cloud: Cloud,
        invoices: StoragePath,
        mocker,
    ) -> None:
        mocker.patch.object(CloudAdapter, "needs_sign_in", return_value=True)
        with pytest.raises(TargetError, match="sign in again"):
            upload(stored(storage_path=invoices))

    @pytest.mark.parametrize(
        ("template", "match"),
        [
            ("nowhere/{{ title }}", "no source with the short name 'nowhere'"),
            ("{{ title }}", "no source with the short name 't'"),
            ("business", "needs a file name"),
        ],
    )
    def test_invalid_default_paths(
        self,
        cloud: Cloud,
        settings: SettingsWrapper,
        template: str,
        match: str,
    ) -> None:
        settings.SOURCES_UPLOAD_DEFAULT_PATH = template
        with pytest.raises(TargetError, match=match):
            upload(stored(title="t"))

    def test_inactive_drive(self, cloud: Cloud, invoices: StoragePath) -> None:
        cloud.drive.active = False
        cloud.drive.save()
        with pytest.raises(TargetError, match="inactive"):
            upload(stored(storage_path=invoices))

    def test_drive_without_uploads(
        self,
        cloud: Cloud,
        invoices: StoragePath,
    ) -> None:
        CloudAdapter.allow_upload = False
        with pytest.raises(TargetError, match="does not accept files"):
            upload(stored(storage_path=invoices))

    def test_unknown_adapter(self, cloud: Cloud, invoices: StoragePath) -> None:
        SourceAccount.objects.update(adapter_type="gone")
        with pytest.raises(TargetError, match="not available"):
            upload(stored(storage_path=invoices))

    def test_excluded_by_path_rules(
        self,
        cloud: Cloud,
        invoices: StoragePath,
    ) -> None:
        PathRule.objects.create(
            drive=cloud.drive,
            kind=PathRule.Kind.INCLUDE,
            expression="/Archive/**",
            original="/Archive/**",
        )
        with pytest.raises(TargetError, match="excluded by the path rules"):
            upload(stored(storage_path=invoices, title="x"))

    def test_versions_stay(self, cloud: Cloud, invoices: StoragePath) -> None:
        document = stored(storage_path=invoices)
        DocumentFactory(root_document=document)
        with pytest.raises(NotAllowed, match="several versions"):
            upload(document)


class TestNames:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("Plain name", "Plain name"),
            ('a<b>c:d"e|f?g*h', "a-b-c-d-e-f-g-h"),
            ("a/b\\c", "a-b-c"),
            ("tab\there", "tab-here"),
            (" both ends. . ", "both ends"),
            ("con", "_con"),
            ("LPT1.txt", "_LPT1.txt"),
            ("desktop.ini", "_desktop.ini"),
            ("~$word", "_word"),
            ("...", ""),
            ("Größe", "Größe"),
        ],
    )
    def test_clean_segment(self, name: str, expected: str) -> None:
        assert targets.clean_segment(name) == expected

    def test_long_names_are_cut_between_characters(self) -> None:
        name = targets.clean_segment("ä" * 300)
        assert name == "ä" * 120
        assert len(targets.file_name("ä" * 300, ".pdf").encode()) <= 240

    def test_free_names(self) -> None:
        names = list(targets.free_names("a.b.pdf"))
        assert names[:3] == ["a.b.pdf", "a.b (PPL-1).pdf", "a.b (PPL-2).pdf"]
        assert len(names) == targets.MAX_CONFLICTS + 1

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/A/x.pdf", True),
            ("/A/x (PPL-12).pdf", True),
            ("/A/x (1).pdf", False),
            ("/A/X.pdf", False),
            ("/A/x.PDF", False),
            ("/a/x.pdf", False),
            ("/A/B/x.pdf", False),
        ],
    )
    def test_is_at(self, path: str, expected: bool) -> None:  # noqa: FBT001
        assert targets.is_at(path, Target(None, "/A", "x.pdf")) is expected


class TestTemplates:
    @pytest.mark.parametrize(
        ("template", "expected"),
        [
            ("A/./B//{{ title }}", ("A", "B", "t")),
            ("A/ /{{ title }}", ("A", "t")),
            ("A:1/{{ title }}", ("A-1", "t")),
        ],
    )
    def test_segments(
        self,
        cloud: Cloud,
        template: str,
        expected: tuple[str, ...],
    ) -> None:
        document = stored(title="t", storage_path=cloud.storage_path(template))
        assert targets.wanted(document).segments == expected

    @pytest.mark.parametrize("template", ["../{{ title }}", "{{ title"])
    def test_invalid(self, cloud: Cloud, template: str) -> None:
        document = stored(title="t", storage_path=cloud.storage_path(template))
        with pytest.raises(TargetError, match="could not be rendered"):
            targets.wanted(document)
