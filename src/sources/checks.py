"""Django system checks of the sources app."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.checks import Error
from django.core.checks import Warning as CheckWarning
from django.core.checks import register

from sources import conf
from sources import legacy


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


@register()
def obsolete_settings_check(app_configs: Any = None, **kwargs: Any) -> list:
    """Variables that the mode of a source replaced (#187)."""
    return [
        CheckWarning(
            f"{name} has no effect any more.",
            hint=(
                "The update read it once to set the modes of the sources. "
                "Remove it; whether a source accepts files is now set by its "
                "mode on the Sources page."
            ),
            id="sources.W001",
        )
        for name in legacy.obsolete_variables()
    ]


@register()
def source_roots_check(app_configs: Any = None, **kwargs: Any) -> list[Error]:
    """Local source folders must not overlap paperless' own directories:
    paperless writes, moves and deletes files there (#52)."""
    from sources.protection import PAPERLESS_DIRS
    from sources.protection import overlapping_settings
    from sources.protection import source_roots

    errors: list[Error] = []
    for root in source_roots(refresh=True):
        for name, other in overlapping_settings(root, PAPERLESS_DIRS):
            errors.append(
                Error(
                    f"Source folder {root} overlaps with {name} ({other}).",
                    hint=(
                        "Paperless writes and deletes files in its own "
                        "directories. Keep source folders separate, ideally "
                        "mounted read-only."
                    ),
                    id="sources.E002",
                ),
            )
    return errors
