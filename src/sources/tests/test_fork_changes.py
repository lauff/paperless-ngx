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
