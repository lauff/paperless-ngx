"""preferred_location and friends."""

from __future__ import annotations

import pytest

from paperless_testing.factories import DocumentFactory
from sources.locations import has_locations
from sources.locations import preferred_location
from sources.locations import present_locations
from sources.models import DocumentLocation
from sources.testing.factories import DocumentLocationFactory
from sources.testing.factories import SourceDriveFactory

pytestmark = pytest.mark.django_db


class TestPreferredLocation:
    def test_none_for_upstream_document(self) -> None:
        doc = DocumentFactory()
        assert preferred_location(doc) is None
        assert not has_locations(doc)

    def test_lowest_priority_wins(self) -> None:
        doc = DocumentFactory(filename=None)
        slow = DocumentLocationFactory(document=doc, drive__priority=200)
        fast = DocumentLocationFactory(document=doc, drive__priority=10)
        assert preferred_location(doc) == fast
        assert list(present_locations(doc)) == [fast, slow]
        assert has_locations(doc)

    def test_skips_non_present(self) -> None:
        doc = DocumentFactory(filename=None)
        DocumentLocationFactory(
            document=doc,
            drive__priority=1,
            status=DocumentLocation.Status.UNREACHABLE,
        )
        DocumentLocationFactory(
            document=doc,
            drive__priority=2,
            status=DocumentLocation.Status.DELETED,
        )
        ok = DocumentLocationFactory(document=doc, drive__priority=3)
        assert preferred_location(doc) == ok

    def test_skips_inactive_drives(self) -> None:
        doc = DocumentFactory(filename=None)
        DocumentLocationFactory(document=doc, drive__priority=1, drive__active=False)
        ok = DocumentLocationFactory(document=doc, drive__priority=5)
        assert preferred_location(doc) == ok

    def test_tie_broken_by_drive_then_age(self) -> None:
        doc = DocumentFactory(filename=None)
        drive = SourceDriveFactory(priority=1)
        first = DocumentLocationFactory(document=doc, drive=drive)
        DocumentLocationFactory(document=doc, drive=drive)
        assert preferred_location(doc) == first

    def test_trashed_document_still_has_locations(self) -> None:
        loc = DocumentLocationFactory()
        loc.document.delete()
        assert has_locations(loc.document)
        assert preferred_location(loc.document) is None

    def test_only_unavailable_locations(self) -> None:
        doc = DocumentFactory(filename=None)
        DocumentLocationFactory(document=doc, status=DocumentLocation.Status.DELETED)
        assert preferred_location(doc) is None
        assert has_locations(doc)
