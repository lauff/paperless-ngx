from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class SourcesOneDriveConfig(AppConfig):
    """Source adapter for OneDrive and SharePoint via Microsoft Graph."""

    name = "sources_onedrive"
    verbose_name = _("Sources: OneDrive and SharePoint")

    def ready(self) -> None:
        from sources.registry import registry
        from sources_onedrive.adapter import OneDriveAdapter

        registry.register(OneDriveAdapter)
