"""Windows paths in path rules (``native_to_source_path``)."""

from __future__ import annotations

import pytest

from sources_windows_agent.paths import is_windows_absolute
from sources_windows_agent.paths import windows_to_source_path

ROOT = "D:\\Documents"


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        ("D:\\Documents", "/"),
        ("D:\\Documents\\", "/"),
        ("D:\\Documents\\Scans\\**", "/Scans/**"),
        ("d:\\documents\\Scans\\*.pdf", "/Scans/*.pdf"),
        ("D:/Documents/Scans/a.pdf", "/Scans/a.pdf"),
        ("D:\\Documents\\\\Scans\\.\\a.pdf", "/Scans/a.pdf"),
        ("D:\\DOCUMENTS\\Übersicht März\\**", "/Übersicht März/**"),
    ],
)
def test_translates_paths_below_the_root(native: str, expected: str) -> None:
    assert windows_to_source_path(native, ROOT) == expected


@pytest.mark.parametrize(
    "native",
    [
        "D:\\Other\\a.pdf",
        "D:\\DocumentsOld\\a.pdf",
        "C:\\Documents\\a.pdf",
        "D:\\Documents\\..\\secret.txt",
        "\\\\server\\share\\a.pdf",
    ],
)
def test_rejects_paths_outside_the_share(native: str) -> None:
    with pytest.raises(ValueError, match=r"outside|must not"):
        windows_to_source_path(native, ROOT)


@pytest.mark.parametrize("native", ["/Scans/**", "*.pdf", "Scans/", "**/*.mp4"])
def test_ignores_non_windows_expressions(native: str) -> None:
    assert windows_to_source_path(native, ROOT) is None


def test_unc_roots() -> None:
    root = "\\\\nas\\docs\\Markus"
    assert windows_to_source_path("\\\\NAS\\docs\\markus\\2024\\*.pdf", root) == (
        "/2024/*.pdf"
    )
    with pytest.raises(ValueError, match="outside"):
        windows_to_source_path("\\\\nas\\docs\\Other\\x.pdf", root)


def test_unknown_root_raises() -> None:
    with pytest.raises(ValueError, match="unknown"):
        windows_to_source_path("D:\\Documents\\a.pdf", "")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("C:\\x", True),
        ("c:/x", True),
        ("\\\\server\\share", True),
        ("//server/share/x", True),
        ("/x", False),
        ("C:x", False),
        ("\\\\server", False),
    ],
)
def test_is_windows_absolute(value: str, expected: bool) -> None:  # noqa: FBT001
    assert is_windows_absolute(value) is expected
