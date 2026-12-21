"""Resolved settings of the OneDrive/SharePoint adapter.

Read at call time (not import time), so tests can override them with the
``settings`` fixture. The environment variables are documented in
``_fork/GRAPH.md`` and defined in ``paperless/settings/sources.py``.
"""

from __future__ import annotations

from django.conf import settings

GRAPH_URL = "https://graph.microsoft.com/v1.0"
LOGIN_URL = "https://login.microsoftonline.com"
#: Tenant ID of all personal Microsoft accounts (``tid`` claim).
PERSONAL_TENANT_ID = "9188040d-6c67-4c5b-b112-36a304b66dad"

READ_SCOPES = ("Files.Read.All", "Sites.Read.All")
WRITE_SCOPES = ("Files.ReadWrite.All", "Sites.ReadWrite.All")
BASE_SCOPES = ("offline_access", "User.Read", "openid", "profile")


def _get(name: str, default=None):
    value = getattr(settings, f"SOURCES_ONEDRIVE_{name}", default)
    return default if value is None else value


def client_id() -> str:
    return str(_get("CLIENT_ID", ""))


def client_secret() -> str:
    return str(_get("CLIENT_SECRET", ""))


def tenant() -> str:
    return str(_get("TENANT", "common")) or "common"


def upload_enabled() -> bool:
    return bool(_get("UPLOAD", default=False))


def max_retries() -> int:
    return max(1, int(_get("MAX_RETRIES", 5)))


def max_retry_wait() -> float:
    return max(0.0, float(_get("MAX_RETRY_WAIT", 120)))


def max_concurrency() -> int:
    return max(1, int(_get("MAX_CONCURRENCY", 4)))


def timeout() -> float:
    return max(1.0, float(_get("TIMEOUT", 60)))


def configured() -> bool:
    """Whether an app registration is configured at all."""
    return bool(client_id())


def scopes() -> list[str]:
    """Delegated permissions requested at sign-in."""
    data = WRITE_SCOPES if upload_enabled() else READ_SCOPES
    return [*data, *BASE_SCOPES]


def webhook_url() -> str:
    """Public https URL of the webhook endpoint; empty = polling only."""
    return str(_get("WEBHOOK_URL", ""))
