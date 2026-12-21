"""Unique source names (#146)."""

from __future__ import annotations

import pytest

from sources import naming
from sources.models import SourceDrive
from sources.testing.factories import SourceDriveFactory


class TestHelpers:
    @pytest.mark.parametrize(
        ("raw", "clean"),
        [("  Docs ", "Docs"), ("Docs", "Docs"), ("", ""), ("   ", "")],
    )
    def test_clean_name(self, raw: str, clean: str) -> None:
        assert naming.clean_name(raw) == clean

    def test_name_key_ignores_case_and_whitespace(self) -> None:
        assert naming.name_key(" Straße ") == naming.name_key("STRASSE")


@pytest.mark.django_db
class TestNameTaken:
    def test_case_insensitive(self) -> None:
        drive = SourceDriveFactory(name="Büro")
        assert naming.name_taken("BÜRO")
        assert naming.name_taken(" büro ")
        assert not naming.name_taken("Büro 2")
        assert not naming.name_taken("büro", exclude_pk=drive.pk)


@pytest.mark.django_db
class TestUniqueName:
    def test_free_name_is_kept(self) -> None:
        assert naming.unique_name("  Docs ") == "Docs"

    def test_suffix_counts_up(self) -> None:
        SourceDriveFactory(name="Docs")
        SourceDriveFactory(name="docs (2)")
        assert naming.unique_name("Docs") == "Docs (3)"

    def test_exclude_own_drive(self) -> None:
        drive = SourceDriveFactory(name="Docs")
        assert naming.unique_name("Docs", exclude_pk=drive.pk) == "Docs"

    def test_long_name_fits(self) -> None:
        long = "x" * 256
        SourceDriveFactory(name=long)
        result = naming.unique_name(long)
        assert len(result) <= 256
        assert result.endswith(" (2)")

    def test_blank_falls_back(self) -> None:
        assert naming.unique_name("  ") == "Source"


@pytest.mark.django_db
class TestDeduplicate:
    def test_later_duplicates_get_a_suffix(self) -> None:
        first = SourceDriveFactory(name="OneDrive")
        second = SourceDriveFactory(name="onedrive")
        third = SourceDriveFactory(name=" OneDrive ")
        other = SourceDriveFactory(name="Other")
        renamed = naming.deduplicate_names(SourceDrive)
        names = dict(SourceDrive.objects.values_list("pk", "name"))
        assert names[first.pk] == "OneDrive"
        assert names[second.pk] == "onedrive (2)"
        assert names[third.pk] == "OneDrive (3)"
        assert names[other.pk] == "Other"
        assert {pk for pk, _old, _new in renamed} == {second.pk, third.pk}

    def test_suffix_skips_existing_names(self) -> None:
        SourceDriveFactory(name="Docs")
        dup = SourceDriveFactory(name="Docs")
        taken = SourceDriveFactory(name="Docs (2)")
        naming.deduplicate_names(SourceDrive)
        names = dict(SourceDrive.objects.values_list("pk", "name"))
        assert names[dup.pk] == "Docs (3)"
        assert names[taken.pk] == "Docs (2)"
        assert len({n.casefold() for n in names.values()}) == 3

    def test_unique_names_are_untouched(self) -> None:
        SourceDriveFactory(name="A")
        SourceDriveFactory(name="B")
        assert naming.deduplicate_names(SourceDrive) == []
