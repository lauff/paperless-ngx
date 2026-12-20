"""Handling of change events reported by adapters.

The sync runner (:mod:`sources.sync`) hands every event to an
:class:`EventHandler`. The full handler that creates, updates and removes
document locations is implemented in #34; until then the base class only
counts events, so the sync machinery can be exercised end to end.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sources.adapters import ChangeEvent
    from sources.models import SourceDrive


class EventHandler:
    """Base class. Handlers must be idempotent: a page of events may be
    processed again after an aborted run."""

    def __init__(self, drive: SourceDrive) -> None:
        self.drive = drive

    def handle(self, event: ChangeEvent) -> str:
        """Process one event and return an outcome key for the counters
        (``created``, ``modified``, ``moved``, ``deleted``, ``skipped`` ...)."""
        return event.type.value

    def finish_reset(self, seen_external_ids: set[str]) -> int:
        """Called after a full listing (``reset``). Locations of the drive
        whose external ID was not seen are gone. Returns how many were removed."""
        return 0

    def finish(self) -> None:
        """Called once after all events of a run were handled successfully."""
