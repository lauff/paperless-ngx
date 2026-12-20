from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class SourcesConfig(AppConfig):
    """Core of the index-only fork: external sources of original documents.

    Everything that lets paperless index documents in place (instead of
    importing them) lives in this app and in the adapter apps
    (``sources_local``, ``sources_onedrive`` ...). Upstream code is only
    touched at a few places, each marked with ``# FORK(sources)``.
    """

    name = "sources"
    verbose_name = _("Sources")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from sources import checks  # noqa: F401
        from sources import signals  # noqa: F401
        from sources.access import cleanup_tmp_dir

        # Remove stale temporary copies left over by a crash. Age-based, so
        # copies in use by another running process survive.
        cleanup_tmp_dir()
