from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class SourcesWindowsAgentConfig(AppConfig):
    """Source adapter for folders shared by the paperless Windows agent."""

    name = "sources_windows_agent"
    verbose_name = _("Sources: Windows agent")

    def ready(self) -> None:
        from sources.registry import registry
        from sources_windows_agent.adapter import WindowsAgentAdapter

        registry.register(WindowsAgentAdapter)

        from django.db.models.signals import post_delete

        from sources.models import SourceDrive
        from sources_windows_agent.models import AgentDevice
        from sources_windows_agent.signals import device_deleted
        from sources_windows_agent.signals import drive_deleted

        post_delete.connect(
            drive_deleted,
            sender=SourceDrive,
            dispatch_uid="sources_windows_agent.drive_deleted",
        )
        post_delete.connect(
            device_deleted,
            sender=AgentDevice,
            dispatch_uid="sources_windows_agent.device_deleted",
        )
