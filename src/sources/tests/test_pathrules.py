"""Path rule engine: syntax, normalization, evaluation and performance."""

from __future__ import annotations

import os
import time

import pytest

from sources.adapters import normalize_path
from sources.models import PathRule
from sources.pathrules import Decision
from sources.pathrules import InvalidRule
from sources.pathrules import Rule
from sources.pathrules import RuleSet
from sources.pathrules import evaluate
from sources.pathrules import glob_to_regex
from sources.pathrules import normalize
from sources.services import add_rule
from sources.services import create_drive
from sources.testing.factories import SourceAccountFactory
from sources.testing.factories import SourceDriveFactory


def coverage_active() -> bool:
    try:
        import coverage
    except ImportError:  # pragma: no cover
        return False
    return coverage.Coverage.current() is not None


def matches(expression: str, path: str, *, case_sensitive: bool = False) -> bool:
    rules = RuleSet.from_specs([("include", expression)], case_sensitive=case_sensitive)
    return rules.is_included(path)


class NativeAdapter:
    """Adapter stand-in understanding paths below /mnt/docs and a web URL."""

    root = "/mnt/docs"
    web = "https://contoso.sharepoint.com/sites/HR/Shared Documents"

    def native_to_source_path(self, native: str) -> str | None:
        for base in (self.root, self.web):
            if native == base or native.startswith(base + "/"):
                return native[len(base) :] or "/"
        if native.startswith("https://contoso.sharepoint.com/"):
            msg = f"{native} is outside the source"
            raise ValueError(msg)
        return None


# (expression, path, expected)
MATCH_TABLE = [
    # extensions, relative = any depth
    ("*.pdf", "/a.pdf", True),
    ("*.pdf", "/Deep/Er/a.pdf", True),
    ("*.pdf", "/a.pdf.txt", False),
    ("*.pdf", "/apdf", False),
    ("*.{jpg,png}", "/Scans/x.png", True),
    ("*.{jpg,png}", "/Scans/x.jpg", True),
    ("*.{jpg,png}", "/Scans/x.gif", False),
    ("*.{jp{e,}g,png}", "/x.jpeg", True),
    ("*.{jp{e,}g,png}", "/x.jpg", True),
    ("*.{jp{e,}g,png}", "/x.jpgg", False),
    # relative folders
    ("Scans/**", "/Scans/a.pdf", True),
    ("Scans/**", "/Home/Scans/2024/a.pdf", True),
    ("Scans/**", "/MyScans/a.pdf", False),
    ("Scans/*.pdf", "/Scans/a.pdf", True),
    ("Scans/*.pdf", "/Home/Scans/a.pdf", True),
    ("Scans/*.pdf", "/Scans/Sub/a.pdf", False),
    ("Camera Roll/", "/Camera Roll/img.jpg", True),
    ("Camera Roll/", "/Pictures/Camera Roll/2024/img.jpg", True),
    ("Camera Roll/", "/Camera Roll", False),
    ("Camera Roll/", "/Camera Roll.jpg", False),
    # name without trailing slash: file or folder of that name
    ("Archive", "/Archive", True),
    ("Archive", "/x/Archive/file.pdf", True),
    ("Archive", "/Archived/file.pdf", False),
    # absolute = anchored at the source root
    ("/Documents/Finance/**", "/Documents/Finance/2024/a.pdf", True),
    ("/Documents/Finance/**", "/Other/Documents/Finance/a.pdf", False),
    ("/Documents/", "/Documents/a.pdf", True),
    ("/Documents/", "/X/Documents/a.pdf", False),
    ("/*.pdf", "/top.pdf", True),
    ("/*.pdf", "/Sub/top.pdf", False),
    ("/", "/anything/at/all.pdf", True),
    # ** forms
    ("**/~$*", "/~$doc.docx", True),
    ("**/~$*", "/Deep/~$doc.docx", True),
    ("**/~$*", "/Deep/doc~$.docx", False),
    ("**/.*", "/.hidden", True),
    ("**/.*", "/Folder/.DS_Store", True),
    ("**/.*", "/.git/config", True),
    ("**/.*", "/Folder/visible.pdf", False),
    ("**", "/x/y.pdf", True),
    ("/a/**/b.pdf", "/a/b.pdf", True),
    ("/a/**/b.pdf", "/a/x/y/b.pdf", True),
    ("/a/**/b.pdf", "/c/a/b.pdf", False),
    ("**/*.{mp4,mov}", "/Videos/Holiday/clip.MOV", True),
    # ?, classes
    ("scan?.pdf", "/scan1.pdf", True),
    ("scan?.pdf", "/scan12.pdf", False),
    ("scan?.pdf", "/scan/.pdf", False),
    ("scan[0-9].pdf", "/scan7.pdf", True),
    ("scan[0-9].pdf", "/scanx.pdf", False),
    ("scan[!0-9].pdf", "/scanx.pdf", True),
    ("scan[!0-9].pdf", "/scan7.pdf", False),
    # special characters are literal
    ("Rechnung (2024)+.pdf", "/Rechnung (2024)+.pdf", True),
    ("a.b", "/axb", False),
    ("Übersicht*", "/Order/Übersicht März.pdf", True),
    ("$money^", "/$money^", True),
]


class TestMatching:
    @pytest.mark.parametrize(
        ("expression", "path", "expected"),
        MATCH_TABLE,
        ids=[f"{e}|{p}" for e, p, _ in MATCH_TABLE],
    )
    def test_table(self, expression: str, path: str, expected: bool) -> None:  # noqa: FBT001
        assert matches(expression, path) is expected

    @pytest.mark.parametrize(
        ("expression", "path"),
        [
            ("*.pdf", "/A.PDF"),
            ("/documents/**", "/Documents/x.pdf"),
            ("camera roll/", "/CAMERA ROLL/x.jpg"),
            ("übersicht*", "/ÜBERSICHT.pdf"),
        ],
    )
    def test_case_insensitive_by_default(self, expression: str, path: str) -> None:
        assert matches(expression, path)
        assert not matches(expression, path, case_sensitive=True)

    def test_case_sensitive_exact(self) -> None:
        assert matches("*.pdf", "/a.pdf", case_sensitive=True)

    @pytest.mark.parametrize(
        "path",
        [
            "Scans\\a.pdf",
            "//Scans//a.pdf",
            "/Scans/./a.pdf",
            "/Scans/x/../a.pdf",
            "/Scans/a.pdf/",
        ],
    )
    def test_paths_are_normalized_before_matching(self, path: str) -> None:
        assert matches("/Scans/*.pdf", path)


class TestEvaluation:
    def test_no_rules_includes_everything(self) -> None:
        decision = RuleSet([]).evaluate("/any.thing")
        assert decision == Decision(included=True, rule=None)
        assert bool(decision)

    def test_only_excludes(self) -> None:
        rules = RuleSet.from_specs([("exclude", "*.tmp")])
        assert rules.is_included("/a.pdf")
        decision = rules.evaluate("/a.tmp")
        assert not decision
        assert decision.rule == Rule("exclude", "*.tmp")

    def test_include_required_when_present(self) -> None:
        rules = RuleSet.from_specs([("include", "*.pdf")])
        assert rules.is_included("/a.pdf")
        decision = rules.evaluate("/a.docx")
        assert decision == Decision(included=False, rule=None)

    def test_reports_matching_include_rule(self) -> None:
        rules = RuleSet.from_specs([("include", "*.docx"), ("include", "Finance/**")])
        assert rules.evaluate("/Finance/a.pdf").rule == Rule("include", "Finance/**")
        assert rules.evaluate("/x.docx").rule == Rule("include", "*.docx")

    @pytest.mark.parametrize(
        "order",
        [
            pytest.param(
                [("include", "Finance/**"), ("exclude", "*.jpg")],
                id="include-first",
            ),
            pytest.param(
                [("exclude", "*.jpg"), ("include", "Finance/**")],
                id="exclude-first",
            ),
        ],
    )
    def test_exclude_always_wins(self, order: list[tuple[str, str]]) -> None:
        rules = RuleSet.from_specs(order)
        decision = rules.evaluate("/Finance/photo.jpg")
        assert not decision.included
        assert decision.rule == Rule("exclude", "*.jpg")
        assert rules.is_included("/Finance/scan.pdf")
        assert not rules.is_included("/Private/scan.pdf")

    def test_photo_example_from_spec(self) -> None:
        rules = RuleSet.from_specs(
            [
                ("include", "*.pdf"),
                ("include", "*.{jpg,jpeg,png}"),
                ("exclude", "Camera Roll/"),
                ("exclude", "Bilder/"),
            ],
        )
        assert rules.is_included("/Scans/2024/scan.jpg")
        assert not rules.is_included("/Bilder/Urlaub/img.jpg")
        assert not rules.is_included("/OneDrive/Camera Roll/IMG_1.jpg")
        assert rules.is_included("/Finanzen/rechnung.pdf")

    def test_unknown_kind_rejected(self) -> None:
        with pytest.raises(InvalidRule):
            RuleSet([Rule("maybe", "*.pdf")])

    def test_regex_is_valid(self) -> None:
        assert glob_to_regex("/") == "/.*"


class TestNormalize:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("  *.pdf  ", "*.pdf"),
            ("/Documents//Finance/./**", "/Documents/Finance/**"),
            ("/Documents/", "/Documents/"),
            ("/", "/"),
            ("Scans\\*.pdf", "Scans/*.pdf"),
            ("\\Documents\\Finance\\", "/Documents/Finance/"),
            ("./Scans/**", "Scans/**"),
            ("Scans//**", "Scans/**"),
            ("Camera Roll/", "Camera Roll/"),
            ("//", "/"),
        ],
    )
    def test_normalization(self, raw: str, expected: str) -> None:
        assert normalize(None, raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "/a/../b",
            "../x",
            "a/../../b",
            "*.{pdf",
            "*.pdf}",
            "scan[0-9.pdf",
            "a[/]b",
            "https://example.com/x",
        ],
    )
    def test_invalid(self, raw: str) -> None:
        with pytest.raises(InvalidRule):
            normalize(None, raw)

    def test_invalid_rule_is_value_error(self) -> None:
        assert issubclass(InvalidRule, ValueError)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("/mnt/docs/Scans/**", "/Scans/**"),
            ("/mnt/docs/Scans/", "/Scans/"),
            ("/mnt/docs", "/"),
            (
                "https://contoso.sharepoint.com/sites/HR/Shared Documents/Policies/**",
                "/Policies/**",
            ),
            ("/Documents/**", "/Documents/**"),
        ],
    )
    def test_native_absolute_paths(self, raw: str, expected: str) -> None:
        assert normalize(None, raw, adapter=NativeAdapter()) == expected

    def test_native_path_outside_source_rejected(self) -> None:
        with pytest.raises(InvalidRule, match="outside"):
            normalize(
                None,
                "https://contoso.sharepoint.com/sites/Other/Docs/**",
                adapter=NativeAdapter(),
            )


@pytest.mark.django_db
class TestWithModels:
    def test_rules_rejected_on_save(self) -> None:
        drive = SourceDriveFactory()
        with pytest.raises(InvalidRule):
            add_rule(drive, kind="include", expression="*.{pdf")
        assert drive.path_rules.count() == 0

    def test_create_drive_stores_original_and_normalized(self) -> None:
        drive = create_drive(
            SourceAccountFactory(),
            external_id="d",
            name="Docs",
            short_name="docs",
            rules=[{"kind": "include", "expression": "\\Documents\\Finance\\"}],
        )
        rule = drive.path_rules.get()
        assert rule.original == "\\Documents\\Finance\\"
        assert rule.expression == "/Documents/Finance/"

    def test_default_rules_are_valid_and_behave(self) -> None:
        drive = create_drive(
            SourceAccountFactory(),
            external_id="d",
            name="D",
            short_name="d",
        )
        rules = RuleSet.from_drive(drive)
        assert rules.is_included("/Finanzen/Rechnung.pdf")
        assert rules.is_included("/Scans/scan.JPG")
        assert rules.is_included("/Verträge/vertrag.docx")
        assert not rules.is_included("/Bilder/Urlaub/img.jpg")
        assert not rules.is_included("/Camera Roll/IMG_0001.jpg")
        assert not rules.is_included("/Videos/clip.mp4")
        assert not rules.is_included("/Scans/IMG_0001.heic")
        assert not rules.is_included("/Docs/~$Vertrag.docx")
        assert not rules.is_included("/Docs/.DS_Store")
        assert not rules.is_included("/Docs/archive.zip")

    def test_evaluate_with_drive_and_case_option(self) -> None:
        drive = SourceDriveFactory(case_sensitive=True)
        add_rule(drive, kind="include", expression="*.pdf")
        exclude = add_rule(drive, kind="exclude", expression="Tmp/")
        assert evaluate(drive, "/a.pdf").included
        assert not evaluate(drive, "/a.PDF").included
        decision = evaluate(drive, "/Tmp/a.pdf")
        assert not decision.included
        assert decision.rule is not None
        assert decision.rule.source == exclude
        assert decision.rule.source.kind == PathRule.Kind.EXCLUDE


class TestPerformance:
    def test_100k_paths_50_rules_well_under_a_second(self) -> None:
        specs = [("include", f"Folder{i}/**") for i in range(20)]
        specs += [("include", "*.{pdf,jpg,png,docx,xlsx}")]
        specs += [("exclude", f"**/Excluded{i}/") for i in range(25)]
        specs += [
            ("exclude", "**/~$*"),
            ("exclude", "**/.*"),
            ("exclude", "Camera Roll/"),
            ("exclude", "**/*.{mp4,mov}"),
        ]
        assert len(specs) == 50
        rules = RuleSet.from_specs(specs)
        paths = [
            normalize_path(
                f"/Folder{i % 40}/Sub{i % 7}/Excluded{i % 30}/file{i}.{('pdf', 'txt', 'mp4')[i % 3]}",
            )
            for i in range(100_000)
        ]
        start = time.perf_counter()
        included = sum(1 for p in paths if rules.is_included(p))
        elapsed = time.perf_counter() - start
        assert 0 < included < len(paths)
        # Typically ~0.5s. Coverage tracing (as in CI) slows every Python line
        # down several times, so the bound is relaxed there; the < 1s goal is
        # checked in runs without coverage.
        # Shared CI runners are noisy; the bound guards against regressions of
        # an order of magnitude, not against a slow machine.
        if coverage_active():
            bound = 10.0
        elif os.environ.get("CI"):
            bound = 3.0
        else:
            bound = 1.0
        assert elapsed < bound, f"{elapsed:.2f}s"


class TestTrashFolder:
    """The Paperless trash folder is never indexed, whatever the rules say."""

    def test_wins_over_the_rules(self) -> None:
        rules = RuleSet(
            [Rule("include", "/**")],
            trash_folder="/Archive/Bin",
            trashed=["/Old bin/a.pdf"],
        )
        assert not rules.is_included("/Archive/Bin/a.pdf")
        assert not rules.is_included("/archive/bin/Sub/a.pdf")
        assert not rules.is_included("/Old bin/a.pdf")
        for path in ("/Archive/Binder/a.pdf", "/Archive/a.pdf", "/Old bin/b.pdf"):
            assert rules.is_included(path)

    @pytest.mark.django_db
    def test_of_a_source(self) -> None:
        drive = SourceDriveFactory(trash_folder="/.paperless-trash")
        assert not evaluate(drive, "/.paperless-trash/a.pdf").included
        assert evaluate(drive, "/a.pdf").included
