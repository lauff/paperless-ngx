"""create_drive, rules and defaults."""

from __future__ import annotations

import pytest

from sources.models import PathRule
from sources.models import SourceDrive
from sources.models import SyncState
from sources.services import DEFAULT_PATH_RULES
from sources.services import add_rule
from sources.services import create_drive
from sources.services import replace_rules
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory

pytestmark = pytest.mark.django_db


class TestCreateDrive:
    def test_with_default_rules(self) -> None:
        account = SourceAccountFactory()
        drive = create_drive(account, external_id="d", name="Docs", short_name="docs")
        assert SyncState.objects.filter(drive=drive).exists()
        rules = list(drive.path_rules.all())
        assert len(rules) == len(DEFAULT_PATH_RULES)
        assert [r.position for r in rules] == list(range(len(rules)))
        assert {r.kind for r in rules} == {PathRule.Kind.INCLUDE, PathRule.Kind.EXCLUDE}

    def test_with_explicit_rules_in_one_call(self) -> None:
        drive = create_drive(
            SourceAccountFactory(),
            external_id="d",
            name="Docs",
            short_name="docs",
            rules=[
                {"kind": "include", "expression": "  Finance/**  ", "comment": "money"},
                {"kind": "exclude", "expression": "*.tmp"},
            ],
        )
        rules = list(drive.path_rules.all())
        assert [(r.kind, r.expression, r.original) for r in rules] == [
            ("include", "Finance/**", "  Finance/**  "),
            ("exclude", "*.tmp", "*.tmp"),
        ]
        assert rules[0].comment == "money"

    def test_without_rules(self) -> None:
        drive = create_drive(
            SourceAccountFactory(),
            external_id="d",
            name="Docs",
            short_name="docs",
            rules=[],
        )
        assert drive.path_rules.count() == 0

    def test_invalid_rule_rolls_back_everything(self) -> None:
        account = SourceAccountFactory()
        with pytest.raises(ValueError, match="Unknown rule kind"):
            create_drive(
                account,
                external_id="d",
                name="Docs",
                short_name="docs",
                rules=[
                    {"kind": "include", "expression": "*.pdf"},
                    {"kind": "maybe", "expression": "x"},
                ],
            )
        assert not SourceDrive.objects.exists()
        assert not PathRule.objects.exists()

    def test_empty_expression_rejected(self) -> None:
        with pytest.raises(ValueError, match="Empty"):
            create_drive(
                SourceAccountFactory(),
                external_id="d",
                name="Docs",
                short_name="docs",
                rules=[{"kind": "include", "expression": "   "}],
            )
        assert not SourceDrive.objects.exists()


class TestRules:
    def test_add_rule_appends_position(self) -> None:
        drive = SourceDriveFactory()
        first = add_rule(drive, kind="include", expression="*.pdf")
        second = add_rule(drive, kind="exclude", expression="Tmp/")
        assert (first.position, second.position) == (0, 1)

    def test_replace_rules(self) -> None:
        drive = SourceDriveFactory()
        add_rule(drive, kind="include", expression="*.pdf")
        replace_rules(drive, [{"kind": "exclude", "expression": "*.jpg"}])
        assert [(r.kind, r.expression) for r in drive.path_rules.all()] == [
            ("exclude", "*.jpg"),
        ]

    def test_defaults_cover_documents_photos_and_temp_files(self) -> None:
        includes = " ".join(
            r["expression"] for r in DEFAULT_PATH_RULES if r["kind"] == "include"
        )
        excludes = " ".join(
            r["expression"] for r in DEFAULT_PATH_RULES if r["kind"] == "exclude"
        )
        for ext in ("pdf", "jpg", "png", "tif", "docx", "xlsx"):
            assert ext in includes
        for token in (
            "Camera Roll/",
            "Pictures/",
            "Bilder/",
            "Videos/",
            "mp4",
            "heic",
            "~$",
            ".*",
        ):
            assert token in excludes
