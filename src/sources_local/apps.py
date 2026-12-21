from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class SourcesLocalConfig(AppConfig):
    """Source adapter for local folders and read-only mounts."""

    name = "sources_local"
    verbose_name = _("Sources: local folder")

    def ready(self) -> None:
        from sources.registry import registry
        from sources_local.adapter import LocalFolderAdapter

        registry.register(LocalFolderAdapter)
