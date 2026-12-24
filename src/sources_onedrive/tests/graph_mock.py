"""In-memory fake of the Microsoft Graph endpoints used by the OneDrive adapter.

Plugs into ``httpx`` as a transport (``GraphMock.transport()``) or into
``pytest-httpx`` (``GraphMock.install(httpx_mock)``). See ``README.md`` in
this folder for usage. Behavior follows the Graph v1.0 documentation where it
matters for the adapter:

* OAuth token endpoint (authorization code and refresh token grants,
  refresh token rotation, ``invalid_grant`` after revocation).
* Bearer token check on every Graph call (401 ``InvalidAuthenticationToken``).
* ``/me``, ``/me/drive``, ``/me/drives``, ``/drives/{id}``, SharePoint sites
  (search, by path) and their document libraries.
* Delta queries with paging (``@odata.nextLink``), ``@odata.deltaLink``,
  ``token=latest``, ``410 resyncRequired`` for expired tokens, deleted items
  with a ``deleted`` facet, **no** ``parentReference.path`` in delta
  responses and only the folder itself reported when a folder is renamed
  or moved (descendants are not repeated) - exactly the cases that force an
  adapter to track items by ID.
* Item metadata, download via 302 redirect to a pre-authenticated URL
  (rejects an ``Authorization`` header like the real one), ``Range``.
* Simple upload and upload sessions with ``conflictBehavior`` (rename / fail
  / replace) and ``Content-Range`` chunks.
* Injected failures: 429 with ``Retry-After``, 503, 401 ... (``inject``).

The fake drive is changed with ``create`` / ``modify`` / ``move`` / ``delete``
the way a user would change files in OneDrive.
"""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import mimetypes
import re
import uuid
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import parse_qs
from urllib.parse import quote
from urllib.parse import unquote
from urllib.parse import urlencode
from urllib.parse import urlsplit

import httpx

from sources.hashing import quickxor_bytes

if TYPE_CHECKING:
    from collections.abc import Callable

GRAPH = "https://graph.microsoft.com/v1.0"
LOGIN = "https://login.microsoftonline.com"
DOWNLOAD_HOST = "download.graph-mock.invalid"
UPLOAD_HOST = "upload.graph-mock.invalid"


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _error(
    status: int,
    code: str,
    message: str = "",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return httpx.Response(
        status,
        json={"error": {"code": code, "message": message or code}},
        headers=headers,
    )


# --------------------------------------------------------------------------
# Fake drive
# --------------------------------------------------------------------------


@dataclass
class FakeItem:
    id: str
    name: str
    parent_id: str | None
    is_folder: bool
    content: bytes = b""
    version: int = 1
    created: datetime = field(default_factory=_now)
    modified: datetime = field(default_factory=_now)
    deleted: bool = False

    @property
    def etag(self) -> str:
        return f'"{{{self.id}}},{self.version}"'

    @property
    def ctag(self) -> str:
        return f'"c:{{{self.id}}},{self.version}"'


class FakeGraphDrive:
    """One OneDrive or SharePoint document library."""

    def __init__(
        self,
        drive_id: str | None = None,
        *,
        drive_type: str = "personal",
        name: str = "OneDrive",
        web_url: str = "https://onedrive.live.com/?id=root",
        owner: str = "Test User",
        page_size: int = 200,
        report_deleted_children: bool = True,
    ) -> None:
        self.id = drive_id or uuid.uuid4().hex[:16].upper()
        self.drive_type = drive_type
        self.name = name
        self.web_url = web_url.rstrip("/")
        self.owner = owner
        self.page_size = page_size
        self.report_deleted_children = report_deleted_children
        self._ids = itertools.count(1)
        self.root = FakeItem(
            id=f"{self.id}!root",
            name="root",
            parent_id=None,
            is_folder=True,
        )
        self.items: dict[str, FakeItem] = {self.root.id: self.root}
        self.seq = 0
        self.log: list[tuple[int, str]] = [(0, self.root.id)]
        self.min_token = 0

    # --- user operations (outside paperless) -------------------------------

    def _new_id(self) -> str:
        return f"{self.id}!{next(self._ids)}"

    def _touch(self, item: FakeItem) -> None:
        self.seq += 1
        self.log.append((self.seq, item.id))

    def _split(self, path: str) -> list[str]:
        return [p for p in path.replace("\\", "/").split("/") if p]

    def find(self, path: str) -> FakeItem | None:
        node = self.root
        for part in self._split(path):
            child = self._child(node.id, part)
            if child is None:
                return None
            node = child
        return node

    def _child(self, parent_id: str, name: str) -> FakeItem | None:
        for item in self.items.values():
            if (
                item.parent_id == parent_id
                and not item.deleted
                and item.name.casefold() == name.casefold()
            ):
                return item
        return None

    def ensure_folder(self, path: str) -> FakeItem:
        node = self.root
        for part in self._split(path):
            child = self._child(node.id, part)
            if child is None:
                child = FakeItem(
                    id=self._new_id(),
                    name=part,
                    parent_id=node.id,
                    is_folder=True,
                )
                self.items[child.id] = child
                self._touch(child)
            elif not child.is_folder:
                msg = f"{part} is a file"
                raise ValueError(msg)
            node = child
        return node

    def create(self, path: str, content: bytes) -> str:
        parts = self._split(path)
        parent = self.ensure_folder("/".join(parts[:-1]))
        if self._child(parent.id, parts[-1]) is not None:
            msg = f"exists: {path}"
            raise FileExistsError(msg)
        item = FakeItem(
            id=self._new_id(),
            name=parts[-1],
            parent_id=parent.id,
            is_folder=False,
            content=content,
        )
        self.items[item.id] = item
        self._touch(item)
        self._touch_ancestors(item)
        return item.id

    def _touch_ancestors(self, item: FakeItem) -> None:
        # Graph reports changed ancestor folders (their cTag/size change) too.
        parent_id = item.parent_id
        while parent_id is not None:
            parent = self.items[parent_id]
            parent.modified = _now()
            self._touch(parent)
            parent_id = parent.parent_id

    def _require(self, path: str) -> FakeItem:
        item = self.find(path)
        if item is None or item is self.root:
            raise FileNotFoundError(path)
        return item

    def modify(self, path: str, content: bytes) -> None:
        item = self._require(path)
        item.content = content
        item.version += 1
        item.modified = _now()
        self._touch(item)
        self._touch_ancestors(item)

    def move(self, old: str, new: str) -> None:
        """Move/rename a file or folder. Descendants of a folder are NOT
        reported again by delta, like in the real Graph."""
        item = self._require(old)
        parts = self._split(new)
        parent = self.ensure_folder("/".join(parts[:-1]))
        if self._child(parent.id, parts[-1]) not in (None, item):
            msg = f"exists: {new}"
            raise FileExistsError(msg)
        item.parent_id = parent.id
        item.name = parts[-1]
        item.version += 1
        self._touch(item)

    def delete(self, path: str) -> None:
        item = self._require(path)
        for victim in self._subtree(item):
            victim.deleted = True
            if victim is item or self.report_deleted_children:
                self._touch(victim)

    def _subtree(self, item: FakeItem) -> list[FakeItem]:
        result = [item]
        for child in [
            i for i in self.items.values() if i.parent_id == item.id and not i.deleted
        ]:
            result.extend(self._subtree(child))
        return result

    def expire_tokens(self) -> None:
        """Invalidate all delta tokens issued so far (next call: 410)."""
        self.min_token = self.seq + 1

    def path_of(self, item: FakeItem) -> str:
        parts: list[str] = []
        node = item
        while node.parent_id is not None:
            parts.append(node.name)
            node = self.items[node.parent_id]
        return "/" + "/".join(reversed(parts))

    def files(self) -> dict[str, bytes]:
        """Current files by path (for assertions)."""
        return {
            self.path_of(i): i.content
            for i in self.items.values()
            if not i.is_folder and not i.deleted
        }

    def is_descendant(self, item: FakeItem, ancestor_id: str) -> bool:
        node: FakeItem | None = item
        while node is not None:
            if node.id == ancestor_id:
                return True
            node = self.items.get(node.parent_id) if node.parent_id else None
        return False

    # --- JSON shapes ----------------------------------------------------------

    def drive_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "driveType": self.drive_type,
            "name": self.name,
            "webUrl": self.web_url,
            "owner": {"user": {"displayName": self.owner}},
            "quota": {
                "total": 1024**4,
                "used": sum(len(i.content) for i in self.items.values()),
            },
        }

    def parent_ref(self, item: FakeItem, *, include_path: bool) -> dict[str, Any]:
        ref: dict[str, Any] = {"driveId": self.id, "driveType": self.drive_type}
        if item.parent_id is not None:
            ref["id"] = item.parent_id
            if include_path:
                parent = self.items[item.parent_id]
                ppath = self.path_of(parent)
                ref["path"] = "/drive/root:" + ("" if ppath == "/" else quote(ppath))
        return ref

    def item_json(
        self,
        item: FakeItem,
        *,
        include_path: bool = True,
        download_url: bool = False,
    ) -> dict[str, Any]:
        if item.deleted:
            return {
                "id": item.id,
                "deleted": {"state": "deleted"},
                "parentReference": {"driveId": self.id, "driveType": self.drive_type},
            }
        data: dict[str, Any] = {
            "id": item.id,
            "name": item.name,
            "eTag": item.etag,
            "cTag": item.ctag,
            "createdDateTime": _iso(item.created),
            "lastModifiedDateTime": _iso(item.modified),
            "webUrl": self.web_url + quote(self.path_of(item)),
            "parentReference": self.parent_ref(item, include_path=include_path),
        }
        if item.parent_id is None:
            data["root"] = {}
            data["name"] = "root"
        if item.is_folder:
            children = [
                i
                for i in self.items.values()
                if i.parent_id == item.id and not i.deleted
            ]
            data["folder"] = {"childCount": len(children)}
            data["size"] = sum(
                len(i.content) for i in self._subtree(item) if not i.is_folder
            )
        else:
            hashes = {"quickXorHash": quickxor_bytes(item.content)}
            if self.drive_type != "personal":
                hashes["sha256Hash"] = hashlib.sha256(item.content).hexdigest().upper()
            else:
                hashes["sha1Hash"] = hashlib.sha1(item.content).hexdigest().upper()
            mime = mimetypes.guess_type(item.name)[0] or "application/octet-stream"
            data["file"] = {"mimeType": mime, "hashes": hashes}
            data["size"] = len(item.content)
            if download_url:
                data["@microsoft.graph.downloadUrl"] = self.download_url(item)
        return data

    def download_url(self, item: FakeItem) -> str:
        sig = hashlib.sha256(f"{item.id}:{item.version}".encode()).hexdigest()[:16]
        return f"https://{DOWNLOAD_HOST}/{self.id}/{quote(item.id)}/{item.version}?sig={sig}"

    # --- delta ----------------------------------------------------------------

    def delta_items(
        self,
        token: int | None,
        scope_id: str,
        upto: int,
    ) -> list[FakeItem]:
        if token is None:
            # full listing: parents before children
            alive = [
                i
                for i in self.items.values()
                if not i.deleted and self.is_descendant(i, scope_id)
            ]
            return sorted(
                alive,
                key=lambda i: (self.path_of(i).count("/") if i.parent_id else 0, i.id),
            )
        latest: dict[str, int] = {}
        for seq, item_id in self.log:
            if token < seq <= upto:
                latest[item_id] = seq
        result = []
        for item_id, _ in sorted(latest.items(), key=lambda kv: kv[1]):
            item = self.items[item_id]
            if item.deleted or self.is_descendant(item, scope_id):
                result.append(item)
        return result


# --------------------------------------------------------------------------
# Accounts, sites and the HTTP layer
# --------------------------------------------------------------------------


@dataclass
class FakeAccount:
    user_id: str
    display_name: str
    upn: str
    tenant_id: str
    drive: FakeGraphDrive
    extra_drives: list[FakeGraphDrive] = field(default_factory=list)
    followed_sites: list[FakeSite] = field(default_factory=list)
    refresh_token: str = field(default_factory=lambda: "rt-" + uuid.uuid4().hex)
    access_tokens: set[str] = field(default_factory=set)
    auth_codes: set[str] = field(default_factory=set)
    revoked: bool = False


@dataclass
class FakeSite:
    id: str
    name: str
    hostname: str
    path: str  # e.g. "/sites/HR"
    drives: list[FakeGraphDrive] = field(default_factory=list)

    def json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "displayName": self.name,
            "webUrl": f"https://{self.hostname}{self.path}",
        }


@dataclass
class Injection:
    status: int
    headers: dict[str, str]
    times: int
    match: Callable[[httpx.Request], bool]
    code: str


@dataclass
class UploadSession:
    drive: FakeGraphDrive
    parent_id: str
    name: str
    conflict: str
    total: int | None = None
    data: bytearray = field(default_factory=bytearray)
    expires: datetime = field(default_factory=lambda: _now() + timedelta(hours=1))


class GraphMock:
    """Routes httpx requests to fake accounts, drives and sites."""

    def __init__(self) -> None:
        self.accounts: list[FakeAccount] = []
        self.sites: list[FakeSite] = []
        self.requests: list[httpx.Request] = []
        self._injections: list[Injection] = []
        #: IDs of files that are checked out or open.
        self.locked: set[str] = set()
        #: Items deleted through Graph.
        self.recycled: list[FakeItem] = []
        self._sessions: dict[str, UploadSession] = {}
        #: Change notification subscriptions by ID (``/subscriptions``).
        self.subscriptions: dict[str, dict[str, Any]] = {}
        #: ``hook(request, response) -> response`` applied to every response,
        #: e.g. to truncate downloads or break connections in tests.
        self.hooks: list[Callable[[httpx.Request, httpx.Response], httpx.Response]] = []
        self.client_id = "test-client-id"
        self.client_secret = "test-client-secret"

    # --- setup ----------------------------------------------------------------

    def add_account(
        self,
        name: str = "Test User",
        *,
        upn: str = "user@example.com",
        kind: str = "personal",
        tenant_id: str | None = None,
        drive: FakeGraphDrive | None = None,
    ) -> FakeAccount:
        tenant = tenant_id or (
            "9188040d-6c67-4c5b-b112-36a304b66dad"
            if kind == "personal"
            else uuid.uuid4().hex
        )
        drive = drive or FakeGraphDrive(
            drive_type="personal" if kind == "personal" else "business",
            name="OneDrive",
            owner=name,
            web_url=(
                "https://onedrive.live.com/?id=root"
                if kind == "personal"
                else f"https://contoso-my.sharepoint.com/personal/{upn.replace('@', '_').replace('.', '_')}/Documents"
            ),
        )
        account = FakeAccount(
            user_id=uuid.uuid4().hex,
            display_name=name,
            upn=upn,
            tenant_id=tenant,
            drive=drive,
        )
        self.accounts.append(account)
        return account

    def add_site(
        self,
        name: str,
        *,
        hostname: str = "contoso.sharepoint.com",
        path: str | None = None,
        libraries: tuple[str, ...] = ("Documents",),
    ) -> FakeSite:
        path = path or f"/sites/{name.replace(' ', '')}"
        site = FakeSite(
            id=f"{hostname},{uuid.uuid4()},{uuid.uuid4()}",
            name=name,
            hostname=hostname,
            path=path,
        )
        for lib in libraries:
            lib_path = "Shared Documents" if lib == "Documents" else lib
            site.drives.append(
                FakeGraphDrive(
                    drive_type="documentLibrary",
                    name=lib,
                    web_url=f"https://{hostname}{path}/{quote(lib_path)}",
                ),
            )
        self.sites.append(site)
        return site

    def issue_auth_code(self, account: FakeAccount) -> str:
        code = "code-" + uuid.uuid4().hex
        account.auth_codes.add(code)
        return code

    def issue_access_token(self, account: FakeAccount) -> str:
        token = "at-" + uuid.uuid4().hex
        account.access_tokens.add(token)
        return token

    def expire_access_tokens(self) -> None:
        for account in self.accounts:
            account.access_tokens.clear()

    def revoke(self, account: FakeAccount) -> None:
        account.revoked = True
        account.access_tokens.clear()

    def inject(
        self,
        status: int,
        *,
        times: int = 1,
        retry_after: float | None = None,
        code: str | None = None,
        match: str | Callable[[httpx.Request], bool] | None = None,
    ) -> None:
        """Make the next ``times`` matching Graph requests fail with ``status``.

        ``match`` is a regex on the URL path or a predicate; default: any
        request to graph.microsoft.com.
        """
        headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}
        if match is None:
            predicate = lambda r: r.url.host == "graph.microsoft.com"  # noqa: E731
        elif isinstance(match, str):
            pattern = re.compile(match)
            predicate = lambda r: bool(pattern.search(r.url.path))  # noqa: E731
        else:
            predicate = match
        default_codes = {
            429: "TooManyRequests",
            503: "serviceNotAvailable",
            401: "InvalidAuthenticationToken",
            500: "generalException",
            504: "gatewayTimeout",
        }
        self._injections.append(
            Injection(
                status,
                headers,
                times,
                predicate,
                code or default_codes.get(status, "error"),
            ),
        )

    # --- integration ----------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(self, **kwargs: Any) -> httpx.Client:
        return httpx.Client(transport=self.transport(), **kwargs)

    def install(self, httpx_mock: Any) -> None:
        """Route every request through this mock when using pytest-httpx."""
        httpx_mock.add_callback(self.handle, is_reusable=True, is_optional=True)

    # --- routing --------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        response = self._handle(request)
        for hook in self.hooks:
            response = hook(request, response)
        return response

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for injection in self._injections:
            if injection.times > 0 and injection.match(request):
                injection.times -= 1
                return _error(
                    injection.status,
                    injection.code,
                    headers=injection.headers,
                )
        host = request.url.host
        if host == "login.microsoftonline.com":
            return self._token(request)
        if host == DOWNLOAD_HOST:
            return self._download(request)
        if host == UPLOAD_HOST:
            return self._upload_chunk(request)
        if host != "graph.microsoft.com":
            return _error(404, "unknownHost", host)
        account = self._authenticate(request)
        if account is None:
            return _error(
                401,
                "InvalidAuthenticationToken",
                "Access token is empty or invalid.",
            )
        path = unquote(request.url.raw_path.decode().split("?")[0])
        if not path.startswith("/v1.0/"):
            return _error(400, "BadRequest", "unsupported API version")
        return self._graph(request, account, path[len("/v1.0") :])

    def _authenticate(self, request: httpx.Request) -> FakeAccount | None:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return None
        token = header[len("Bearer ") :]
        for account in self.accounts:
            if token in account.access_tokens and not account.revoked:
                return account
        return None

    def _token(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or not request.url.path.endswith(
            "/oauth2/v2.0/token",
        ):
            return _error(404, "notFound")
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form.get("client_id") != self.client_id:
            return httpx.Response(
                400,
                json={
                    "error": "invalid_client",
                    "error_description": "AADSTS700016: unknown client",
                },
            )
        grant = form.get("grant_type")
        account: FakeAccount | None = None
        if grant == "authorization_code":
            account = next(
                (a for a in self.accounts if form.get("code") in a.auth_codes),
                None,
            )
            if account is not None:
                account.auth_codes.discard(form["code"])
        elif grant == "refresh_token":
            account = next(
                (
                    a
                    for a in self.accounts
                    if a.refresh_token == form.get("refresh_token")
                ),
                None,
            )
        else:
            return httpx.Response(400, json={"error": "unsupported_grant_type"})
        if account is None or account.revoked:
            return httpx.Response(
                400,
                json={
                    "error": "invalid_grant",
                    "error_description": "AADSTS70000: The provided grant is invalid or has expired.",
                },
            )
        account.refresh_token = "rt-" + uuid.uuid4().hex  # rotation
        id_claims = {
            "oid": account.user_id,
            "tid": account.tenant_id,
            "preferred_username": account.upn,
            "name": account.display_name,
        }
        id_token = (
            "e30."
            + base64.urlsafe_b64encode(json.dumps(id_claims).encode())
            .decode()
            .rstrip("=")
            + ".sig"
        )
        return httpx.Response(
            200,
            json={
                "token_type": "Bearer",
                "scope": form.get("scope", "Files.Read.All offline_access"),
                "expires_in": 3600,
                "access_token": self.issue_access_token(account),
                "refresh_token": account.refresh_token,
                "id_token": id_token,
            },
        )

    def _all_drives(self, account: FakeAccount) -> list[FakeGraphDrive]:
        drives = [account.drive, *account.extra_drives]
        for site in self.sites:
            drives.extend(site.drives)
        return drives

    def _drive(self, account: FakeAccount, drive_id: str) -> FakeGraphDrive | None:
        return next((d for d in self._all_drives(account) if d.id == drive_id), None)

    def _graph(
        self,
        request: httpx.Request,
        account: FakeAccount,
        path: str,
    ) -> httpx.Response:
        method = request.method
        query = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        if path == "/me" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": account.user_id,
                    "displayName": account.display_name,
                    "userPrincipalName": account.upn,
                    "mail": account.upn,
                },
            )
        if path == "/me/drive" and method == "GET":
            return httpx.Response(200, json=account.drive.drive_json())
        if path == "/me/drives" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "value": [
                        d.drive_json() for d in (account.drive, *account.extra_drives)
                    ],
                },
            )
        if path == "/subscriptions" and method == "POST":
            return self._create_subscription(request)
        if m := re.fullmatch(r"/subscriptions/([^/]+)", path):
            return self._subscription(request, m.group(1))
        if path == "/me/followedSites" and method == "GET":
            if account.drive.drive_type == "personal":
                return _error(400, "invalidRequest", "not supported for MSA")
            return httpx.Response(
                200,
                json={"value": [site.json() for site in account.followed_sites]},
            )
        if path == "/sites" and method == "GET":
            term = query.get("search", "").casefold()
            hits = [
                s.json()
                for s in self.sites
                if term in s.name.casefold() or term in ("", "*")
            ]
            return httpx.Response(200, json={"value": hits})
        if m := re.fullmatch(r"/sites/([^/:]+):(/.+?):?", path):
            site = next(
                (
                    s
                    for s in self.sites
                    if s.hostname == m.group(1)
                    and s.path.casefold() == m.group(2).rstrip(":").casefold()
                ),
                None,
            )
            return (
                httpx.Response(200, json=site.json())
                if site
                else _error(404, "itemNotFound", "site not found")
            )
        if m := re.fullmatch(r"/sites/([^/]+)/drives", path):
            site = next((s for s in self.sites if s.id == m.group(1)), None)
            if site is None:
                return _error(404, "itemNotFound", "site not found")
            return httpx.Response(
                200,
                json={"value": [d.drive_json() for d in site.drives]},
            )
        if m := re.fullmatch(r"/me/drive/items/([^/]+)/restore", path):
            return self._restore(request, account.drive, m.group(1))
        m = re.fullmatch(r"/(?:me/drive|drives/(?P<drive>[^/]+))(?P<rest>.*)", path)
        if not m:
            return _error(400, "invalidRequest", f"unsupported path {path}")
        drive = (
            account.drive
            if m.group("drive") is None
            else self._drive(account, m.group("drive"))
        )
        if drive is None:
            return _error(404, "itemNotFound", "drive not found")
        return self._drive_route(request, drive, m.group("rest"), query)

    def _create_subscription(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        missing = [
            k
            for k in ("changeType", "notificationUrl", "resource", "expirationDateTime")
            if not body.get(k)
        ]
        if missing:
            return _error(400, "InvalidRequest", f"missing {missing}")
        if not body["notificationUrl"].startswith("https://"):
            return _error(400, "InvalidRequest", "notificationUrl must be https")
        sub_id = str(uuid.uuid4())
        self.subscriptions[sub_id] = {**body, "id": sub_id}
        return httpx.Response(201, json=self.subscriptions[sub_id])

    def _subscription(self, request: httpx.Request, sub_id: str) -> httpx.Response:
        sub = self.subscriptions.get(sub_id)
        if sub is None:
            return _error(404, "ResourceNotFound", "subscription not found")
        if request.method == "PATCH":
            body = json.loads(request.content or b"{}")
            sub["expirationDateTime"] = body.get(
                "expirationDateTime",
                sub["expirationDateTime"],
            )
            return httpx.Response(200, json=sub)
        if request.method == "DELETE":
            del self.subscriptions[sub_id]
            return httpx.Response(204)
        return httpx.Response(200, json=sub)

    def _resolve(self, drive: FakeGraphDrive, rest: str) -> tuple[FakeItem | None, str]:
        """Resolve ``/root``, ``/root:/a/b:``, ``/items/{id}``, ``/items/{id}:/a:``.

        Returns the addressed item (or ``None``) and the remaining suffix.
        """
        if m := re.fullmatch(r"/root:(?P<path>/[^:]*):?(?P<rest>.*)", rest):
            return drive.find(m.group("path")), m.group("rest")
        if m := re.fullmatch(r"/root(?P<rest>(?:/.*)?)", rest):
            return drive.root, m.group("rest")
        if m := re.fullmatch(
            r"/items/(?P<id>[^/:]+):(?P<path>/[^:]*):?(?P<rest>.*)",
            rest,
        ):
            base = drive.items.get(m.group("id"))
            if base is None or base.deleted:
                return None, m.group("rest")
            return drive.find(drive.path_of(base) + m.group("path")), m.group("rest")
        if m := re.fullmatch(r"/items/(?P<id>[^/:]+)(?P<rest>(?:/.*)?)", rest):
            item = drive.items.get(m.group("id"))
            return (item if item and not item.deleted else None), m.group("rest")
        return None, rest

    def _drive_route(
        self,
        request: httpx.Request,
        drive: FakeGraphDrive,
        rest: str,
        query: dict[str, str],
    ) -> httpx.Response:
        method = request.method
        if rest == "" and method == "GET":
            return httpx.Response(200, json=drive.drive_json())
        # uploads address a (possibly missing) child by path
        if method in {"PUT", "POST"} and (
            m := re.fullmatch(
                r"(?P<base>/root|/items/[^/:]+):(?P<path>/[^:]+):/(?P<op>content|createUploadSession)",
                rest,
            )
        ):
            return self._start_upload(
                request,
                drive,
                m.group("base"),
                m.group("path"),
                m.group("op"),
                query,
            )
        item, suffix = self._resolve(drive, rest)
        if item is None:
            return _error(404, "itemNotFound", "The resource could not be found.")
        if suffix == "" and method == "GET":
            return httpx.Response(200, json=drive.item_json(item, download_url=True))
        if suffix == "" and method in {"PATCH", "DELETE"}:
            return self._change(request, drive, item)
        if suffix == "/children" and method == "POST":
            return self._create_folder(request, drive, item)
        if suffix == "/children" and method == "GET":
            children = [
                c
                for c in drive.items.values()
                if c.parent_id == item.id and not c.deleted
            ]
            return httpx.Response(
                200,
                json={"value": [drive.item_json(c) for c in children]},
            )
        if suffix == "/content" and method == "GET":
            if item.is_folder:
                return _error(400, "invalidRequest", "folders have no content")
            return httpx.Response(302, headers={"Location": drive.download_url(item)})
        if suffix == "/delta" and method == "GET":
            return self._delta(request, drive, item, query)
        return _error(400, "invalidRequest", f"unsupported {method} {rest}")

    def _restore(
        self,
        request: httpx.Request,
        drive: FakeGraphDrive,
        item_id: str,
    ) -> httpx.Response:
        if drive.drive_type != "personal":
            return _error(400, "notSupported", "Only for OneDrive Personal.")
        item = next((i for i in self.recycled if i.id == item_id), None)
        if item is None:
            return _error(404, "itemNotFound", "not in the recycle bin")
        body = json.loads(request.content or b"{}")
        item.parent_id = body["parentReference"]["id"]
        item.name = body["name"]
        item.deleted = False
        item.version += 1
        self.recycled.remove(item)
        drive._touch(item)
        return httpx.Response(200, json={"id": item.id, "name": item.name})

    def _change(
        self,
        request: httpx.Request,
        drive: FakeGraphDrive,
        item: FakeItem,
    ) -> httpx.Response:
        """Rename/move (``PATCH``) or delete an item, with ``If-Match``."""
        if item.id in self.locked:
            return _error(423, "resourceLocked", "The resource is locked.")
        if request.headers.get("If-Match") not in {None, "*", item.etag}:
            return _error(412, "resourceModified", "ETag does not match.")
        if request.method == "DELETE":
            for victim in drive._subtree(item):
                victim.deleted = True
                drive._touch(victim)
            self.recycled.append(item)
            return httpx.Response(204)
        body = json.loads(request.content or b"{}")
        parent_id = body.get("parentReference", {}).get("id", item.parent_id)
        parent = drive.items.get(parent_id)
        if parent is None or parent.deleted:
            return _error(404, "itemNotFound", "parent not found")
        name = body.get("name", item.name)
        if drive._child(parent_id, name) not in (None, item):
            assert body.get("@microsoft.graph.conflictBehavior") == "fail"
            return _error(409, "nameAlreadyExists", "The name already exists.")
        item.parent_id = parent_id
        item.name = name
        item.version += 1
        drive._touch(item)
        return httpx.Response(200, json=drive.item_json(item))

    def _create_folder(
        self,
        request: httpx.Request,
        drive: FakeGraphDrive,
        parent: FakeItem,
    ) -> httpx.Response:
        body = json.loads(request.content)
        assert "folder" in body
        if drive._child(parent.id, body["name"]) is not None:
            return _error(409, "nameAlreadyExists", "The name already exists.")
        path = f"{drive.path_of(parent).rstrip('/')}/{body['name']}"
        return httpx.Response(201, json=drive.item_json(drive.ensure_folder(path)))

    def _delta(
        self,
        request: httpx.Request,
        drive: FakeGraphDrive,
        scope: FakeItem,
        query: dict[str, str],
    ) -> httpx.Response:
        raw_token = query.get("token")
        base = str(request.url).split("?")[0]
        if raw_token == "latest":
            return httpx.Response(
                200,
                json={"value": [], "@odata.deltaLink": f"{base}?token={drive.seq}"},
            )
        token: int | None
        try:
            token = int(raw_token) if raw_token is not None else None
        except ValueError:
            return _error(400, "invalidRequest", "malformed token")
        if token is not None and token < drive.min_token:
            return _error(
                410,
                "resyncRequired",
                "Resync required. Replace any local items with the server's version.",
            )
        upto = int(query.get("upto", drive.seq))
        skip = int(query.get("skip", 0))
        items = drive.delta_items(token, scope.id, upto)
        page = items[skip : skip + drive.page_size]
        body: dict[str, Any] = {
            "value": [drive.item_json(i, include_path=False) for i in page],
        }
        if skip + drive.page_size < len(items):
            params = {"upto": upto, "skip": skip + drive.page_size}
            if token is not None:
                params["token"] = token
            body["@odata.nextLink"] = f"{base}?{urlencode(params)}"
        else:
            body["@odata.deltaLink"] = f"{base}?token={upto}"
        return httpx.Response(200, json=body)

    # --- download -------------------------------------------------------------

    def _download(self, request: httpx.Request) -> httpx.Response:
        if "Authorization" in request.headers:
            return httpx.Response(
                401,
                text="Pre-authenticated URLs must not carry an Authorization header",
            )
        parts = [unquote(p) for p in request.url.path.split("/") if p]
        if len(parts) != 3:
            return httpx.Response(404)
        drive_id, item_id, version = parts
        drive = next(
            (d for a in self.accounts for d in self._all_drives(a) if d.id == drive_id),
            None,
        )
        item = drive.items.get(item_id) if drive else None
        if item is None or item.deleted or str(item.version) != version:
            return httpx.Response(404, text="gone")
        content = item.content
        if rng := request.headers.get("Range"):
            m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng)
            if not m:
                return httpx.Response(416)
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else len(content) - 1
            if start >= len(content):
                return httpx.Response(416)
            chunk = content[start : end + 1]
            return httpx.Response(
                206,
                content=chunk,
                headers={
                    "Content-Range": f"bytes {start}-{start + len(chunk) - 1}/{len(content)}",
                },
            )
        return httpx.Response(
            200,
            content=content,
            headers={"Content-Length": str(len(content))},
        )

    # --- upload ---------------------------------------------------------------

    def _target(
        self,
        drive: FakeGraphDrive,
        base: str,
        path: str,
    ) -> tuple[FakeItem | None, str]:
        if base == "/root":
            full = path
        else:
            parent = drive.items.get(base.rsplit("/", maxsplit=1)[-1])
            if parent is None or parent.deleted:
                return None, ""
            full = drive.path_of(parent).rstrip("/") + path
        parts = drive._split(full)
        folder = drive.ensure_folder("/".join(parts[:-1]))
        return folder, parts[-1]

    def _start_upload(
        self,
        request: httpx.Request,
        drive: FakeGraphDrive,
        base: str,
        path: str,
        op: str,
        query: dict[str, str],
    ) -> httpx.Response:
        folder, name = self._target(drive, base, path)
        if folder is None:
            return _error(404, "itemNotFound", "parent not found")
        if op == "content":
            conflict = query.get("@microsoft.graph.conflictBehavior", "replace")
            return self._store(drive, folder.id, name, request.content, conflict)
        body = json.loads(request.content or b"{}")
        conflict = body.get("item", {}).get(
            "@microsoft.graph.conflictBehavior",
            "replace",
        )
        session_id = uuid.uuid4().hex
        self._sessions[session_id] = UploadSession(drive, folder.id, name, conflict)
        return httpx.Response(
            200,
            json={
                "uploadUrl": f"https://{UPLOAD_HOST}/session/{session_id}",
                "expirationDateTime": _iso(self._sessions[session_id].expires),
                "nextExpectedRanges": ["0-"],
            },
        )

    def _upload_chunk(self, request: httpx.Request) -> httpx.Response:
        session_id = request.url.path.rsplit("/", 1)[-1]
        session = self._sessions.get(session_id)
        if session is None:
            return _error(404, "itemNotFound", "upload session not found")
        if request.method == "DELETE":
            del self._sessions[session_id]
            return httpx.Response(204)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "expirationDateTime": _iso(session.expires),
                    "nextExpectedRanges": [f"{len(session.data)}-"],
                },
            )
        m = re.fullmatch(
            r"bytes (\d+)-(\d+)/(\d+)",
            request.headers.get("Content-Range", ""),
        )
        if not m:
            return _error(400, "invalidRange", "Content-Range required")
        start, end, total = (int(g) for g in m.groups())
        if start != len(session.data) or end - start + 1 != len(request.content):
            return _error(
                416,
                "invalidRange",
                f"expected range starting at {len(session.data)}",
            )
        session.total = total
        session.data.extend(request.content)
        if len(session.data) < total:
            return httpx.Response(
                202,
                json={
                    "expirationDateTime": _iso(session.expires),
                    "nextExpectedRanges": [f"{len(session.data)}-"],
                },
            )
        del self._sessions[session_id]
        response = self._store(
            session.drive,
            session.parent_id,
            session.name,
            bytes(session.data),
            session.conflict,
        )
        if response.status_code == 200:  # pragma: no branch
            response.status_code = 201
        return response

    def _store(
        self,
        drive: FakeGraphDrive,
        parent_id: str,
        name: str,
        content: bytes,
        conflict: str,
    ) -> httpx.Response:
        existing = drive._child(parent_id, name)
        if existing is not None:
            if conflict == "fail":
                return _error(
                    409,
                    "nameAlreadyExists",
                    "The specified item name already exists.",
                )
            if conflict == "rename":
                stem, dot, ext = name.rpartition(".")
                if not dot:
                    stem, ext = name, ""
                for n in itertools.count(1):
                    candidate = f"{stem} {n}.{ext}" if ext else f"{stem} {n}"
                    if drive._child(parent_id, candidate) is None:
                        name = candidate
                        break
                existing = None
        parent_path = drive.path_of(drive.items[parent_id]).rstrip("/")
        if existing is not None:  # replace
            drive.modify(f"{parent_path}/{name}", content)
            item = existing
            status = 200
        else:
            item = drive.items[drive.create(f"{parent_path}/{name}", content)]
            status = 201
        return httpx.Response(status, json=drive.item_json(item))
