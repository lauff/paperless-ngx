from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class SourcesOneDriveConfig(AppConfig):
    """Source adapter for OneDrive and SharePoint via Microsoft Graph.

    The adapter itself is added with the Graph issues (#25-#31); this app
    currently only ships the Graph test doubles in ``tests/``.
    """

    name = "sources_onedrive"
    verbose_name = _("Sources: OneDrive and SharePoint")
