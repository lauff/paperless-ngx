"""OAuth 2.0 for Microsoft accounts (personal and work/school).

Authorization code flow with PKCE against the Microsoft identity platform
(v2.0 endpoints), implemented with ``httpx`` instead of MSAL so the fork
does not add a dependency to upstream's ``pyproject.toml``.

* :func:`start` builds the authorize URL. The caller (the generic connect
  view of the core) generates ``state`` and keeps the returned
  ``session_data`` (PKCE verifier) server-side until the callback.
* :func:`finish` exchanges the code for tokens and returns the account data
  and the credentials to store (encrypted) in ``SourceAccount.credentials``.
* :class:`TokenManager` hands out access tokens, refreshes them with the
  refresh token (which Microsoft rotates) and stores the new tokens. A
  revoked or expired grant raises :class:`~sources.exceptions.AuthExpired`.
* :func:`admin_consent_url` lets a tenant admin grant the permissions for a
  whole organization once.

Tokens never appear in logs or exception messages.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from urllib.parse import urlencode

import httpx

from sources.exceptions import AuthExpired
from sources.exceptions import SourceUnavailable
from sources_onedrive import conf

logger = logging.getLogger("paperless.sources.onedrive")

#: Refresh this many seconds before the access token expires.
EXPIRY_MARGIN = 120

KIND_PERSONAL = "personal"
KIND_BUSINESS = "business"


class OAuthError(ValueError):
    """The sign-in failed (denied, invalid code, misconfiguration).

    The message is safe to show to the user.
    """


class AdminConsentGranted(OAuthError):
    """The callback was an admin consent response; no account was signed in.

    A ``ValueError`` like :class:`OAuthError`, so generic connect views show
    the message instead of creating an account.
    """

    def __init__(self, tenant: str) -> None:
        self.tenant = tenant
        super().__init__(
            f"Admin consent granted for organization {tenant}. "
            "Accounts of this organization can be connected now.",
        )


@dataclass(frozen=True, slots=True)
class AuthStart:
    authorize_url: str
    #: Keep server-side until the callback (contains the PKCE verifier).
    session_data: dict[str, Any]


@dataclass(frozen=True, slots=True)
class AccountInfo:
    """A signed-in Microsoft account, ready to be stored as ``SourceAccount``."""

    name: str
    kind: str
    tenant_id: str
    username: str
    credentials: dict[str, Any] = field(repr=False)


# --------------------------------------------------------------------------
# authorize / callback
# --------------------------------------------------------------------------


def _require_client() -> None:
    if not conf.configured():
        msg = (
            "No Microsoft app registration configured "
            "(PAPERLESS_SOURCES_ONEDRIVE_CLIENT_ID)."
        )
        raise OAuthError(msg)


def authority_tenant(kind: str | None) -> str:
    """Tenant segment of the login URL for an account kind.

    A configured single tenant always wins; otherwise the kind narrows the
    account picker (``consumers`` / ``organizations``).
    """
    configured = conf.tenant()
    if configured not in {"common", "organizations", "consumers"}:
        return configured
    if kind == KIND_PERSONAL and configured == "common":
        return "consumers"
    if kind == KIND_BUSINESS and configured == "common":
        return "organizations"
    return configured


def token_url(tenant: str) -> str:
    return f"{conf.LOGIN_URL}/{tenant}/oauth2/v2.0/token"


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def can_write(credentials: dict[str, Any]) -> bool:
    """Whether a sign-in with these credentials got write permissions."""
    granted = {
        scope.rsplit("/", 1)[-1].casefold()
        for scope in str(credentials.get("scope") or "").split()
    }
    return conf.WRITE_SCOPES[0].casefold() in granted


def may_write(account: Any) -> bool:
    """Whether the stored sign-in of ``account`` has write permissions."""
    try:
        return can_write(account.credentials or {})
    except Exception:  # unreadable credentials need a new sign-in anyway
        return False


def start(
    *,
    redirect_uri: str,
    state: str,
    kind: str | None = None,
    write: bool = False,
) -> AuthStart:
    """Build the authorize URL for a new (or renewed) account."""
    _require_client()
    if kind not in {None, "", KIND_PERSONAL, KIND_BUSINESS}:
        msg = f"Unknown account kind: {kind}"
        raise OAuthError(msg)
    verifier, challenge = _pkce_pair()
    tenant = authority_tenant(kind or None)
    params = {
        "client_id": conf.client_id(),
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": " ".join(conf.scopes(write=write)),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    url = f"{conf.LOGIN_URL}/{tenant}/oauth2/v2.0/authorize?{urlencode(params)}"
    return AuthStart(
        authorize_url=url,
        session_data={
            "code_verifier": verifier,
            "tenant": tenant,
            "kind": kind or "",
            "write": write,
        },
    )


def admin_consent_url(
    *,
    redirect_uri: str,
    state: str,
    tenant: str,
    write: bool = False,
) -> str:
    """URL where a tenant admin grants the app's permissions for everyone."""
    _require_client()
    if not tenant or tenant in {"common", "consumers"}:
        msg = "Admin consent needs an organization (tenant ID or domain)."
        raise OAuthError(msg)
    params = {
        "client_id": conf.client_id(),
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": " ".join(
            f"https://graph.microsoft.com/{s}"
            for s in conf.scopes(write=write)
            if "." in s and s[0].isupper()
        ),
    }
    return f"{conf.LOGIN_URL}/{tenant}/v2.0/adminconsent?{urlencode(params)}"


def decode_id_token(id_token: str) -> dict[str, Any]:
    """Claims of an ID token.

    The token comes straight from the token endpoint over TLS, so its
    signature does not need to be verified (OpenID Connect Core 3.1.3.7).
    """
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError) as exc:
        msg = "The sign-in returned an invalid ID token."
        raise OAuthError(msg) from exc
    if not isinstance(claims, dict):
        msg = "The sign-in returned an invalid ID token."
        raise OAuthError(msg)
    return claims


def _token_request(
    tenant: str,
    data: dict[str, str],
    transport: httpx.BaseTransport | None,
) -> httpx.Response:
    form = {"client_id": conf.client_id(), **data}
    if conf.client_secret():
        form["client_secret"] = conf.client_secret()
    try:
        with httpx.Client(transport=transport, timeout=conf.timeout()) as client:
            return client.post(token_url(tenant), data=form)
    except httpx.TransportError as exc:
        msg = f"Microsoft sign-in is not reachable: {type(exc).__name__}"
        raise SourceUnavailable(msg) from exc


def _error_text(response: httpx.Response) -> tuple[str, str]:
    try:
        body = response.json()
    except ValueError:
        return "http_error", f"HTTP {response.status_code}"
    return str(body.get("error", "error")), str(body.get("error_description", ""))


def _credentials_from(
    body: dict[str, Any],
    *,
    tenant: str,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    previous = previous or {}
    creds = {
        **previous,
        "access_token": body["access_token"],
        "expires_at": int(time.time()) + int(body.get("expires_in", 3600)),
        "scope": body.get("scope", previous.get("scope", "")),
        "token_tenant": tenant,
        "client_id": conf.client_id(),
    }
    # Microsoft rotates refresh tokens; keep the old one if none is returned.
    creds["refresh_token"] = body.get("refresh_token") or previous.get(
        "refresh_token",
        "",
    )
    return creds


def finish(
    *,
    redirect_uri: str,
    params: dict[str, str],
    session_data: dict[str, Any],
    transport: httpx.BaseTransport | None = None,
) -> AccountInfo:
    """Complete the sign-in from the callback query ``params``.

    Raises :class:`OAuthError` (denied, invalid code ...) or
    :class:`AdminConsentGranted` for an admin consent response.
    """
    _require_client()
    if params.get("admin_consent", "").lower() == "true":
        raise AdminConsentGranted(params.get("tenant", ""))
    if params.get("error"):
        description = params.get("error_description", "").split("\n")[0]
        msg = f"Microsoft sign-in failed: {params['error']} {description}".strip()
        raise OAuthError(msg)
    code = params.get("code")
    verifier = session_data.get("code_verifier")
    if not code or not verifier:
        msg = "The sign-in response is incomplete or expired. Please try again."
        raise OAuthError(msg)
    tenant = session_data.get("tenant") or authority_tenant(None)
    response = _token_request(
        tenant,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "scope": " ".join(
                conf.scopes(write=bool(session_data.get("write"))),
            ),
        },
        transport,
    )
    if response.status_code != 200:
        error, description = _error_text(response)
        logger.warning("Microsoft sign-in failed at code exchange: %s", error)
        msg = f"Microsoft sign-in failed: {error} {description.split(chr(10))[0]}"
        raise OAuthError(msg.strip())
    body = response.json()
    if not body.get("refresh_token"):
        msg = "Microsoft did not return a refresh token (offline_access missing)."
        raise OAuthError(msg)
    claims = decode_id_token(body.get("id_token", ""))
    tid = str(claims.get("tid", ""))
    kind = KIND_PERSONAL if tid == conf.PERSONAL_TENANT_ID else KIND_BUSINESS
    username = str(claims.get("preferred_username") or claims.get("email") or "")
    name = str(claims.get("name") or username or "Microsoft account")
    creds = _credentials_from(body, tenant=tenant)
    creds["user_id"] = str(claims.get("oid", ""))
    return AccountInfo(
        name=name,
        kind=kind,
        tenant_id=tid,
        username=username,
        credentials=creds,
    )


# --------------------------------------------------------------------------
# access tokens for API calls
# --------------------------------------------------------------------------

_refresh_locks: dict[Any, threading.Lock] = {}
_refresh_locks_guard = threading.Lock()


def _lock_for(key: Any) -> threading.Lock:
    with _refresh_locks_guard:
        return _refresh_locks.setdefault(key, threading.Lock())


class TokenManager:
    """Access tokens of one account.

    ``account`` is a ``SourceAccount`` (or any object with a ``credentials``
    property and optionally ``save(update_fields=...)``). Refreshed tokens
    are written back to the account immediately, because Microsoft rotates
    refresh tokens.
    """

    def __init__(
        self,
        account: Any,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.account = account
        self.transport = transport

    def _key(self) -> Any:
        return getattr(self.account, "pk", None) or id(self.account)

    def _credentials(self) -> dict[str, Any]:
        try:
            creds = self.account.credentials
        except Exception as exc:  # crypto.CredentialsError and friends
            msg = "Stored Microsoft credentials cannot be read; sign in again."
            raise AuthExpired(msg) from exc
        if not creds.get("refresh_token") and not creds.get("access_token"):
            msg = "The Microsoft account has no stored sign-in; sign in again."
            raise AuthExpired(msg)
        return creds

    def access_token(self) -> str:
        creds = self._credentials()
        if creds.get("access_token") and (
            int(creds.get("expires_at", 0)) - EXPIRY_MARGIN > time.time()
        ):
            return creds["access_token"]
        return self.refresh(stale=creds.get("access_token"))

    def refresh(self, *, stale: str | None = None) -> str:
        """Get a new access token with the refresh token.

        ``stale`` is the token that just failed; if another thread already
        replaced it, the new one is returned without another refresh.
        """
        with _lock_for(self._key()):
            creds = self._credentials()
            current = creds.get("access_token")
            if (
                current
                and current != stale
                and int(creds.get("expires_at", 0)) - EXPIRY_MARGIN > time.time()
            ):
                return current
            if not creds.get("refresh_token"):
                msg = "The Microsoft sign-in has expired; sign in again."
                raise AuthExpired(msg)
            tenant = creds.get("token_tenant") or "common"
            response = _token_request(
                tenant,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": creds["refresh_token"],
                    # never more than the user agreed to
                    "scope": " ".join(conf.scopes(write=can_write(creds))),
                },
                self.transport,
            )
            if response.status_code != 200:
                error, _ = _error_text(response)
                if error in {"invalid_grant", "interaction_required", "invalid_client"}:
                    logger.warning("Microsoft sign-in renewal rejected: %s", error)
                    msg = (
                        "The Microsoft sign-in is no longer valid "
                        f"({error}); sign in again."
                    )
                    raise AuthExpired(msg)
                msg = f"Microsoft token refresh failed: {error}"
                raise SourceUnavailable(msg)
            new = _credentials_from(response.json(), tenant=tenant, previous=creds)
            self.account.credentials = new
            save = getattr(self.account, "save", None)
            if callable(save) and getattr(self.account, "pk", None):
                save(update_fields=["encrypted_credentials", "modified"])
            logger.debug("Refreshed Microsoft access token for %r", self.account)
            return new["access_token"]
