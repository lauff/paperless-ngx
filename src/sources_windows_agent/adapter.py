"""The ``windows_agent`` source adapter.

One adapter instance serves one drive, i.e. one enabled share of one paired
PC. Requests go to the agent over its WebSocket (see ``bridge``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any
from typing import BinaryIO

from django.utils.translation import gettext_lazy as _

from sources.adapters import Capabilities
from sources.adapters import ChangeBatch
from sources.adapters import SourceAdapter
from sources.exceptions import SourceUnavailable
from sources_windows_agent.conf import ADAPTER_TYPE
from sources_windows_agent.paths import windows_to_source_path

if TYPE_CHECKING:
    from sources.adapters import SourceItem
    from sources_windows_agent.models import AgentShare


class WindowsAgentAdapter(SourceAdapter):
    type_key = ADAPTER_TYPE
    display_name = _("Windows PC")
    capabilities = Capabilities(stable_ids=True, push_notifications=True)

    def __init__(self, drive: Any) -> None:
        super().__init__(drive)
        self._share: AgentShare | None = getattr(drive, "_agent_share", None)

    @property
    def share(self) -> AgentShare | None:
        if self._share is None:
            from sources_windows_agent.services import share_for_drive

            self._share = share_for_drive(self.drive)
        return self._share

    def changes(self, cursor: str | None) -> ChangeBatch:
        raise SourceUnavailable("The Windows agent connection is not available yet")

    def open_stream(self, item: SourceItem) -> BinaryIO:
        raise SourceUnavailable("The Windows agent connection is not available yet")

    def exists(self, item: SourceItem) -> bool:
        raise SourceUnavailable("The Windows agent connection is not available yet")

    def native_to_source_path(self, native: str) -> str | None:
        """``D:\\Documents\\Scans\\**`` → ``/Scans/**`` for a share rooted at
        ``D:\\Documents`` (case-insensitive, also UNC paths)."""
        share = self.share
        return windows_to_source_path(native, share.native_root if share else "")
