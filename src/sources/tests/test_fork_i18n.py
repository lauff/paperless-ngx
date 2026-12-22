"""_fork/tools/fork_i18n.py: German texts of the fork's UI strings."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "_fork" / "tools" / "fork_i18n.py"


def load_module():
    spec = importlib.util.spec_from_file_location("fork_i18n", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["fork_i18n"] = module
    spec.loader.exec_module(module)
    return module


fi = load_module()

CODE_OPEN = '<x id="START_TAG_CODE" ctype="x-code" equiv-text="&lt;code&gt;"/>'
CODE_CLOSE = '<x id="CLOSE_TAG_CODE" ctype="x-code" equiv-text="&lt;/code&gt;"/>'
INTERP = '<x id="INTERPOLATION" equiv-text="{{ name }}"/>'

EXTRACTED = f"""<?xml version="1.0"?>
<xliff><file><body>
<trans-unit id="sources.a" datatype="html">
  <source>Rules of {INTERP}</source>
</trans-unit>
<trans-unit id="sources.b" datatype="html">
  <source>Use {CODE_OPEN}*.pdf{CODE_CLOSE} &amp; more</source>
</trans-unit>
<trans-unit id="upstream.c" datatype="html"><source>Other</source></trans-unit>
<trans-unit id="1234567" datatype="html"><source>Upstream</source></trans-unit>
</body></file></xliff>
"""


@pytest.fixture
def extracted(tmp_path: Path) -> Path:
    path = tmp_path / "messages.xlf"
    path.write_text(EXTRACTED, encoding="utf-8")
    return path


class TestUnits:
    def test_only_fork_units(self, extracted: Path) -> None:
        assert set(fi.fork_units(extracted)) == {"sources.a", "sources.b"}

    def test_listed_generated_ids_are_included(self, extracted: Path) -> None:
        units = fi.fork_units(extracted, {"1234567": "Text"})
        assert units["1234567"] == "Upstream"
        assert "upstream.c" not in units


class TestTarget:
    def test_placeholders_and_code_tags(self, extracted: Path) -> None:
        units = fi.fork_units(extracted)
        assert fi.to_target(
            "sources.a",
            "Regeln von {INTERPOLATION}",
            units["sources.a"],
        ) == (f"Regeln von {INTERP}")
        target = fi.to_target(
            "sources.b",
            "Nutze <code>*.pdf</code> & mehr",
            units["sources.b"],
        )
        assert target == f"Nutze {CODE_OPEN}*.pdf{CODE_CLOSE} &amp; mehr"

    def test_unknown_placeholder(self, extracted: Path) -> None:
        units = fi.fork_units(extracted)
        with pytest.raises(ValueError, match="not in the source"):
            fi.to_target("sources.a", "{other}", units["sources.a"])

    def test_missing_placeholder(self, extracted: Path) -> None:
        units = fi.fork_units(extracted)
        with pytest.raises(ValueError, match="missing"):
            fi.to_target("sources.a", "Regeln", units["sources.a"])


class TestBuildAndCheck:
    @pytest.fixture
    def paths(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        translations = tmp_path / "de_DE.json"
        output = tmp_path / "messages.de_DE.xlf"
        monkeypatch.setattr(fi, "TRANSLATIONS", translations)
        monkeypatch.setattr(fi, "OUTPUT", output)
        monkeypatch.setattr(fi, "UPSTREAM", tmp_path / "upstream.de_DE.xlf")
        monkeypatch.setattr(fi, "ROOT", tmp_path)
        return translations, output

    def test_build_then_check(self, extracted: Path, paths) -> None:
        translations, output = paths
        translations.write_text(
            json.dumps(
                {
                    "sources.a": "Regeln von {INTERPOLATION}",
                    "sources.b": "Nutze <code>*.pdf</code>",
                },
            ),
            encoding="utf-8",
        )
        assert fi.main(["check", str(extracted)]) == 1  # not built yet
        assert fi.main(["build", str(extracted)]) == 0
        text = output.read_text(encoding="utf-8")
        assert 'target-language="de-DE"' in text
        assert f'<target state="translated">Regeln von {INTERP}</target>' in text
        assert "upstream.c" not in text
        assert fi.main(["check", str(extracted)]) == 0

    def test_check_reports_missing_unused_and_outdated(
        self,
        extracted: Path,
        paths,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        translations, output = paths
        translations.write_text(
            json.dumps({"sources.a": "Regeln", "sources.gone": "Weg"}),
            encoding="utf-8",
        )
        output.write_text("old", encoding="utf-8")
        assert fi.main(["check", str(extracted)]) == 1
        err = capsys.readouterr().err
        assert "missing German text: sources.b" in err
        assert "unused German text: sources.gone" in err
        assert "placeholders" in err
        translations.write_text(
            json.dumps({"sources.a": "{INTERPOLATION}", "sources.b": "<code>x</code>"}),
            encoding="utf-8",
        )
        assert fi.main(["check", str(extracted)]) == 1
        assert "outdated" in capsys.readouterr().err

    def test_check_reports_strings_upstream_translates(
        self,
        extracted: Path,
        paths,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        translations, _ = paths
        translations.write_text(
            json.dumps(
                {
                    "sources.a": "{INTERPOLATION}",
                    "sources.b": "<code>x</code>",
                    "1234567": "Text",
                },
            ),
            encoding="utf-8",
        )
        assert fi.main(["build", str(extracted)]) == 0
        assert fi.main(["check", str(extracted)]) == 0
        fi.UPSTREAM.write_text(EXTRACTED, encoding="utf-8")
        capsys.readouterr()
        assert fi.main(["check", str(extracted)]) == 1
        assert "remove it: 1234567" in capsys.readouterr().err


class TestRepository:
    def test_committed_translations_compile(self) -> None:
        """The committed JSON compiles against the committed xlf sources."""
        translations = json.loads(fi.TRANSLATIONS.read_text(encoding="utf-8"))
        xlf = fi.OUTPUT.read_text(encoding="utf-8")
        units = fi.fork_units_from_text(xlf, translations)
        assert set(units) == set(translations)
        assert xlf == fi.build(units, translations)
