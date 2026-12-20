"""Django system checks of the sources app."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.checks import Error
from django.core.checks import register

from sources import conf


def _overlaps(a: Path, b: Path) -> bool:
    a, b = a.resolve(), b.resolve()
    return a == b or a in b.parents or b in a.parents


@register()
def tmp_dir_check(app_configs: Any = None, **kwargs: Any) -> list[Error]:
    """The temp dir must be separate from MEDIA_ROOT and the consumption dir,
    because its content is deleted freely."""
    tmp = conf.tmp_dir()
    errors: list[Error] = []
    for name in ("MEDIA_ROOT", "CONSUMPTION_DIR", "DATA_DIR"):
        other = getattr(settings, name, None)
        if other and _overlaps(tmp, Path(other)):
            errors.append(
                Error(
                    f"PAPERLESS_SOURCES_TMP_DIR ({tmp}) overlaps with {name} ({other}).",
                    hint="Use a separate directory, e.g. the default <SCRATCH_DIR>/sources.",
                    id="sources.E001",
                ),
            )
    return errors
