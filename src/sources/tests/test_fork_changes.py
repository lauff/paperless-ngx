"""_fork/tools/fork_changes.py: upstream touch points stay documented."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "_fork" / "tools" / "fork_changes.py"


def load_module():
    spec = importlib.util.spec_from_file_location("fork_changes", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["fork_changes"] = module
    spec.loader.exec_module(module)
    return module


fc = load_module()

DOC_TEMPLATE = """# Upstream
{start}

| File | Markers | Why |
|---|---|---|
{rows}

{end}
"""


def doc(rows: dict[str, int]) -> str:
    lines = "\n".join(f"| `{p}` | {n} | reason |" for p, n in rows.items())
    return DOC_TEMPLATE.format(start=fc.TABLE_START, end=fc.TABLE_END, rows=lines)


def run(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Tiny repo: 'upstream' commit, then a fork commit on top."""
    run(tmp_path, "init", "-q", "-b", "main")
    run(tmp_path, "config", "user.email", "t@example.com")
    run(tmp_path, "config", "user.name", "t")
    (tmp_path / "app.py").write_text("A = 1\n")
    (tmp_path / "other.py").write_text("B = 1\n")
    run(tmp_path, "add", ".")
    run(tmp_path, "commit", "-q", "-m", "upstream")
    run(tmp_path, "branch", "upstream")
    (tmp_path / "app.py").write_text("A = 1\nC = 2  # FORK(sources): reason\n")
    (tmp_path / "_fork").mkdir()
    (tmp_path / "_fork" / "UPSTREAM.md").write_text(doc({"app.py": 1}))
    (tmp_path / "src" / "sources").mkdir(parents=True)
    (tmp_path / "src" / "sources" / "x.py").write_text(
        "# FORK(sources) inside fork-owned code\n",
    )
    run(tmp_path, "add", ".")
    run(tmp_path, "commit", "-q", "-m", "fork")
    return tmp_path


class TestRealRepository:
    def test_current_repository_is_consistent(self) -> None:
        assert fc.check(REPO) == []

    def test_all_documented_files_exist(self) -> None:
        table = fc.parse_table((REPO / fc.DOC).read_text())
        assert table
        for path in table:
            assert (REPO / path).is_file(), path


class TestCheck:
    def test_consistent(self, repo: Path) -> None:
        assert fc.check(repo) == []
        assert fc.check(repo, upstream="upstream") == []

    def test_fork_owned_markers_ignored(self, repo: Path) -> None:
        assert "src/sources/x.py" not in fc.find_markers(repo)

    def test_extra_marker_detected(self, repo: Path) -> None:
        (repo / "app.py").write_text(
            "A = 1\nC = 2  # FORK(sources)\nD = 3  # FORK(sources)\n",
        )
        run(repo, "add", ".")
        assert fc.check(repo) == [f"app.py: {fc.DOC} lists 1 marker(s), found 2"]

    def test_undocumented_marker_detected(self, repo: Path) -> None:
        (repo / "other.py").write_text("B = 1  # FORK(sources)\n")
        run(repo, "add", ".")
        assert fc.check(repo) == [f"other.py: 1 marker(s) but not listed in {fc.DOC}"]

    def test_documented_but_marker_removed(self, repo: Path) -> None:
        (repo / "app.py").write_text("A = 1\n")
        run(repo, "add", ".")
        assert fc.check(repo) == [f"app.py: {fc.DOC} lists 1 marker(s), found 0"]

    def test_unmarked_upstream_change_detected(self, repo: Path) -> None:
        (repo / "other.py").write_text("B = 2\n")
        run(repo, "commit", "-qam", "sneaky")
        problems = fc.check(repo, upstream="upstream")
        assert problems == [
            f"other.py: differs from upstream but is not listed in {fc.DOC}",
        ]

    def test_file_without_markers_can_be_documented(self, repo: Path) -> None:
        (repo / "other.py").write_text("B = 2\n")
        (repo / "_fork" / "UPSTREAM.md").write_text(doc({"app.py": 1, "other.py": 0}))
        run(repo, "commit", "-qam", "documented")
        assert fc.check(repo, upstream="upstream") == []

    def test_missing_table_section(self, repo: Path) -> None:
        (repo / "_fork" / "UPSTREAM.md").write_text("# no table\n")
        with pytest.raises(SystemExit, match="fork-changes"):
            fc.check(repo)

    def test_no_markers_at_all(self, tmp_path: Path) -> None:
        run(tmp_path, "init", "-q")
        (tmp_path / "a.py").write_text("x = 1\n")
        run(tmp_path, "add", ".")
        assert fc.find_markers(tmp_path) == {}


class TestUpstreamBase:
    """Base selection with a release ref and a dev ref."""

    @pytest.fixture
    def layered(self, repo: Path) -> Path:
        # Upstream history: 'release' -> 'updev' (a fix on upstream dev).
        # The fork has merged both, as after an early upstream-dev sync.
        run(repo, "checkout", "-q", "-b", "updev", "upstream")
        (repo / "other.py").write_text("B = 2  # upstream fix\n")
        run(repo, "commit", "-qam", "upstream fix")
        run(repo, "branch", "release", "upstream")
        run(repo, "checkout", "-q", "main")
        run(repo, "merge", "-q", "--no-edit", "updev")
        return repo

    def test_single_release_ref_reports_upstream_dev_fixes(
        self,
        layered: Path,
    ) -> None:
        assert fc.check(layered, upstream="release") == [
            f"other.py: differs from release but is not listed in {fc.DOC}",
        ]

    def test_newest_merge_base_wins(self, layered: Path) -> None:
        assert fc.check(layered, upstream=["release", "updev"]) == []
        assert fc.check(layered, upstream=["updev", "release"]) == []

    def test_upstream_base_picks_descendant(self, layered: Path) -> None:
        updev = subprocess.run(
            ["git", "rev-parse", "updev"],
            cwd=layered,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert fc.upstream_base(layered, ["release", "updev"]) == updev

    def test_diverged_refs_use_first(self, layered: Path) -> None:
        run(layered, "checkout", "-q", "-b", "side", "upstream")
        (layered / "side.py").write_text("S = 1\n")
        run(layered, "add", ".")
        run(layered, "commit", "-qm", "side")
        run(layered, "checkout", "-q", "main")
        run(layered, "merge", "-q", "--no-edit", "side")
        # 'updev' and 'side' are both merged but neither contains the other.
        assert fc.check(layered, upstream=["updev", "side"]) == [
            f"side.py: differs from updev, side but is not listed in {fc.DOC}",
        ]
        assert fc.check(layered, upstream=["side", "updev"]) == [
            f"other.py: differs from side, updev but is not listed in {fc.DOC}",
        ]

    def test_cli_accepts_repeated_upstream(self, layered: Path) -> None:
        args = ["--repo", str(layered), "check"]
        assert fc.main([*args, "--upstream", "release"]) == 1
        assert fc.main([*args, "--upstream", "release", "--upstream", "updev"]) == 0


class TestCli:
    def test_list(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert fc.main(["--repo", str(repo), "list"]) == 0
        out = capsys.readouterr().out
        assert "app.py (1)" in out
        assert "2: C = 2  # FORK(sources): reason" in out

    def test_check_ok_and_failing(
        self,
        repo: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert fc.main(["--repo", str(repo), "check", "--upstream", "upstream"]) == 0
        assert "consistent" in capsys.readouterr().out
        (repo / "other.py").write_text("B = 1  # FORK(sources)\n")
        run(repo, "add", ".")
        assert fc.main(["--repo", str(repo), "check"]) == 1
        assert "ERROR: other.py" in capsys.readouterr().err

    def test_script_runs_standalone(self, repo: Path) -> None:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(repo), "check"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
