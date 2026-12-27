"""Views of the ``/api/sources/`` endpoints (#53).

All endpoints are additive; no upstream endpoint changes. Managing accounts,
drives, rules and ignored files requires an admin (``is_staff`` or
superuser); owners may also see their own accounts and drives and change
their permissions (``sources.ownership``). The status endpoint and the locations of a document are readable
by authenticated users (the latter only with view permission on the
document).

Nothing here moves, renames or deletes files in a source: deleting a drive
or an account only removes paperless' own records, and on request moves the
documents that exist only there to the trash (``sources.removal``).
"""

from __future__ import annotations

import dataclasses
import logging
import math
import secrets
import time
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.translation import gettext as _
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter
from drf_spectacular.utils import extend_schema
from drf_spectacular.utils import extend_schema_view
from drf_spectacular.utils import inline_serializer
from rest_framework import mixins
from rest_framework import serializers
from rest_framework import status
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.exceptions import NotFound
from rest_framework.exceptions import PermissionDenied
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from documents.models import Document
from documents.models import StoragePath
from documents.permissions import has_perms_owner_aware
from documents.permissions import permitted_document_ids
from documents.permissions import permitted_object_ids
from documents.permissions import user_is_unrestricted
from documents.serialisers import DocumentSelectionSerializer
from documents.views import DocumentSelectionMixin
from sources import conf
from sources import deletion
from sources import filename_dates
from sources import fileops
from sources import ignoring
from sources import merging
from sources import ownership
from sources import photo_search
from sources import problems
from sources import removal
from sources import services
from sources import sorting
from sources import splitting
from sources import storage_assignment
from sources import storage_paths
from sources import storage_rules
from sources.adapters import RemovedTo
from sources.exceptions import AuthExpired
from sources.exceptions import ConnectNotSupported
from sources.exceptions import PreviewNotSupported
from sources.exceptions import SourceError
from sources.exceptions import Throttled
from sources.exceptions import UnknownAdapter
from sources.locations import preferred_location
from sources.models import DeletedFile
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.operations import BLOCKED_OPERATIONS
from sources.operations import indexed_document_ids
from sources.preview import PREVIEW_MAX_FILES
from sources.preview import RuleErrors
from sources.preview import preview
from sources.preview import test_path
from sources.registry import registry
from sources.serialisers import AdapterTypeSerializer
from sources.serialisers import AdminConsentSerializer
from sources.serialisers import AuthorizeUrlSerializer
from sources.serialisers import AvailableDriveSerializer
from sources.serialisers import ConnectSerializer
from sources.serialisers import DeletedFileStateSerializer
from sources.serialisers import DocumentSourcesSerializer
from sources.serialisers import DriveFilterOptionSerializer
from sources.serialisers import FileChangeDecisionResultSerializer
from sources.serialisers import FileChangeDecisionSerializer
from sources.serialisers import FileChangeSerializer
from sources.serialisers import FileChangeSummarySerializer
from sources.serialisers import FileDeletionSerializer
from sources.serialisers import FileDeletionSummarySerializer
from sources.serialisers import FilenameDatesPlanSerializer
from sources.serialisers import FilenameDatesRequestSerializer
from sources.serialisers import FilenameDatesResultSerializer
from sources.serialisers import FileOperationStateSerializer
from sources.serialisers import FolderEntrySerializer
from sources.serialisers import FoundPhotosQuerySerializer
from sources.serialisers import FoundPhotosSerializer
from sources.serialisers import IgnoredItemSerializer
from sources.serialisers import IgnoreFilesPlanSerializer
from sources.serialisers import IgnoreFilesResultSerializer
from sources.serialisers import IndexedDocumentsRequestSerializer
from sources.serialisers import IndexedDocumentsSerializer
from sources.serialisers import OwnAccountSerializer
from sources.serialisers import OwnDriveSerializer
from sources.serialisers import PathRuleSerializer
from sources.serialisers import PhotoDecisionResultSerializer
from sources.serialisers import PhotoDecisionSerializer
from sources.serialisers import PhotoSearchSerializer
from sources.serialisers import PreviewRequestSerializer
from sources.serialisers import PreviewSerializer
from sources.serialisers import ProblemGroupSerializer
from sources.serialisers import ProblemSelectionSerializer
from sources.serialisers import ProblemSerializer
from sources.serialisers import RemovalSummarySerializer
from sources.serialisers import RulesReplaceSerializer
from sources.serialisers import RuleTestRequestSerializer
from sources.serialisers import RuleTestResultSerializer
from sources.serialisers import SourceAccountSerializer
from sources.serialisers import SourceDriveSerializer
from sources.serialisers import SourcePermissionsSerializer
from sources.serialisers import SourcesStatusSerializer
from sources.serialisers import StorageMovePlanSerializer
from sources.serialisers import StorageMoveResultSerializer
from sources.serialisers import StoragePathTargetSerializer
from sources.serialisers import StoragePathTargetsSerializer
from sources.serialisers import UnsavedPreviewRequestSerializer
from sources.serialisers import validate_rule_specs
from sources.storage_rule_fields import DocumentStoragePathSerializer
from sources.storage_rule_fields import StoragePathCheckPlanSerializer
from sources.storage_rule_fields import StoragePathCheckRequestSerializer
from sources.storage_rule_fields import StoragePathCheckResultSerializer
from sources.storage_rule_fields import StoragePathOrderSerializer
from sources.tasks import apply_permissions
from sources.tasks import ignore_files

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.contrib.auth.models import User
    from django.db.models import QuerySet
    from rest_framework.request import Request

logger = logging.getLogger("paperless.sources.api")

#: Session key holding pending sign-ins, by OAuth ``state``.
OAUTH_SESSION_KEY = "sources_oauth"
#: Seconds a started sign-in stays valid.
OAUTH_STATE_TTL = 15 * 60


class IsSourcesAdmin(BasePermission):
    """Staff or superuser: may manage accounts, drives and rules."""

    def has_permission(self, request, view) -> bool:
        return ownership.is_sources_admin(request.user)


class IsSourcesAdminOrOwner(IsSourcesAdmin):
    """Admins may do everything; everybody else only :attr:`OWNER_ACTIONS`.

    The querysets of the views limit those to the user's own sources, so
    others answer 404.
    """

    OWNER_ACTIONS = frozenset({"list", "retrieve", "source_permissions"})

    def has_permission(self, request, view) -> bool:
        user = request.user
        return super().has_permission(request, view) or bool(
            user
            and user.is_authenticated
            and user.is_active
            and view.action in self.OWNER_ACTIONS,
        )


class ServiceUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "source_unavailable"


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "conflict"


def source_error_response(exc: SourceError) -> APIException:
    """Map an adapter error to an API error with a stable ``code``."""
    if isinstance(exc, AuthExpired):
        return Conflict(
            detail={
                "detail": _("The account must be signed in again."),
                "code": "reauth_required",
            },
        )
    if isinstance(exc, PreviewNotSupported):
        return ValidationError(
            {
                "detail": _("This source type cannot show a preview."),
                "code": "preview_not_supported",
            },
        )
    if isinstance(exc, ConnectNotSupported):
        return ValidationError(
            {
                "detail": _("This source type has no sign-in."),
                "code": "connect_not_supported",
            },
        )
    if isinstance(exc, Throttled):
        retry_after = max(1, math.ceil(exc.retry_after or 60))
        return ServiceUnavailable(
            detail={
                "detail": _(
                    "The source is throttling requests. Please try again later.",
                ),
                "code": "throttled",
                "retry_after": retry_after,
            },
        )
    if isinstance(exc, UnknownAdapter):
        return ValidationError(
            {
                "detail": _("No adapter is installed for this source type."),
                "code": "unknown_adapter",
            },
        )
    # Adapter messages can carry provider internals; log them, answer generically.
    logger.warning("Source unavailable: %s", exc)
    return ServiceUnavailable(
        detail={
            "detail": _("The source is not available. Please try again later."),
            "code": "source_unavailable",
        },
    )


def _mark_reauth(account: SourceAccount, exc: AuthExpired) -> None:
    SourceAccount.objects.filter(pk=account.pk).update(
        status=SourceAccount.Status.REAUTH_REQUIRED,
        status_message=str(exc),
    )


def _rule_errors_response(exc: RuleErrors, count: int) -> ValidationError:
    return ValidationError(
        {
            "rules": [
                {"expression": [exc.errors[i]]} if i in exc.errors else {}
                for i in range(count)
            ],
        },
    )


def _run_preview(drive: SourceDrive, data: dict[str, Any]) -> Response:
    specs = data.get("rules")
    limit = min(data.get("limit") or PREVIEW_MAX_FILES, PREVIEW_MAX_FILES)
    try:
        result = preview(drive, specs, limit=limit)
    except RuleErrors as exc:
        raise _rule_errors_response(exc, len(specs or [])) from exc
    except AuthExpired as exc:
        if drive.account.pk:
            _mark_reauth(drive.account, exc)
        raise source_error_response(exc) from exc
    except SourceError as exc:
        raise source_error_response(exc) from exc
    return Response(PreviewSerializer(result).data)


# --------------------------------------------------------------------------
# Status and adapters
# --------------------------------------------------------------------------


class SourcesStatusView(APIView):
    """Whether sources are enabled, and the sync status of the drives.

    Admins see every drive, other users only their own.
    """

    permission_classes = (IsAuthenticated,)
    serializer_class = SourcesStatusSerializer

    @extend_schema(responses=SourcesStatusSerializer)
    def get(self, request: Request) -> Response:
        user = request.user
        drives = list(
            ownership.drives_of(user).select_related("account", "sync_state"),
        )
        has_sources = (
            ownership.is_sources_admin(user)
            or bool(drives)
            or ownership.accounts_of(user).exists()
        )
        data = SourcesStatusSerializer(
            {
                "enabled": conf.enabled(),
                "has_sources": has_sources,
                "drives": drives,
                "splitting": (
                    splitting.progress() if ownership.is_sources_admin(user) else None
                ),
            },
        ).data
        if not ownership.is_sources_admin(user):
            own = set(ownership.accounts_of(user).values_list("pk", flat=True))
            for drive in data["drives"]:
                drive["backlog"]["held_for"] = []
                if drive["account"] not in own:
                    drive["account_name"] = ""
        return Response(data)


class DriveFilterOptionsView(APIView):
    """Drives for the document list's source filter (#142).

    Readable by every user who may view documents, unlike the admin-only
    drive endpoints: it holds only names, no paths, IDs or credentials.
    ``document_count`` counts the documents the user may view. Users who may
    not see all documents get only their own drives and those with documents
    they may view, so the names of other users' sources stay private.
    """

    permission_classes = (IsAuthenticated,)

    @extend_schema(responses=DriveFilterOptionSerializer(many=True))
    def get(self, request: Request) -> Response:
        user = request.user
        if not user.has_perm("documents.view_document"):
            raise PermissionDenied
        locations = DocumentLocation.objects.filter(
            document__deleted_at__isnull=True,
        )
        if not user_is_unrestricted(user):
            locations = locations.filter(
                document_id__in=permitted_document_ids(user),
            )
        counts = dict(
            locations.values("drive_id")
            .annotate(count=Count("document_id", distinct=True))
            .values_list("drive_id", "count"),
        )
        drives = SourceDrive.objects.select_related("account")
        if not (user_is_unrestricted(user) or ownership.is_sources_admin(user)):
            drives = drives.filter(
                Q(pk__in=counts) | Q(pk__in=ownership.drives_of(user)),
            )
        for drive in drives:
            drive.document_count = counts.get(drive.pk, 0)
        return Response(DriveFilterOptionSerializer(drives, many=True).data)


class AdapterTypesView(APIView):
    """Installed source types and what they can do."""

    permission_classes = (IsSourcesAdmin,)

    @extend_schema(responses=AdapterTypeSerializer(many=True))
    def get(self, request: Request) -> Response:
        data = [
            {
                "type_key": key,
                "display_name": str(registry.get(key).display_name),
                "capabilities": registry.get(key).capabilities,
            }
            for key in registry.keys()  # noqa: SIM118 - registry is no dict
        ]
        return Response(AdapterTypeSerializer(data, many=True).data)


# --------------------------------------------------------------------------
# Accounts and sign-in
# --------------------------------------------------------------------------


def oauth_redirect_uri(request: Request) -> str:
    """Absolute callback URL; uses ``PAPERLESS_URL`` behind proxies."""
    path = reverse("sources:oauth-callback")
    base = getattr(settings, "PAPERLESS_URL", None)
    if base:
        return base.rstrip("/") + path
    return request.build_absolute_uri(path)


def _pending(request: Request) -> dict[str, dict[str, Any]]:
    pending = request.session.get(OAUTH_SESSION_KEY) or {}
    now = time.time()
    return {
        state: entry
        for state, entry in pending.items()
        if now - entry.get("created", 0) < OAUTH_STATE_TTL
    }


def _remember(request: Request, state: str, entry: dict[str, Any]) -> None:
    pending = _pending(request)
    pending[state] = {**entry, "created": time.time(), "user": request.user.pk}
    request.session[OAUTH_SESSION_KEY] = pending
    request.session.modified = True


def _pop(request: Request, state: str) -> dict[str, Any] | None:
    pending = _pending(request)
    entry = pending.pop(state, None)
    request.session[OAUTH_SESSION_KEY] = pending
    request.session.modified = True
    return entry


def _frontend_redirect(**params: Any) -> HttpResponseRedirect:
    base = getattr(settings, "BASE_URL", "/") or "/"
    query = urlencode({k: v for k, v in params.items() if v is not None})
    return HttpResponseRedirect(f"{base}sources{'?' + query if query else ''}")


DELETE_DOCUMENTS_PARAMETER = OpenApiParameter(
    "delete_documents",
    OpenApiTypes.BOOL,
    required=False,
    description=(
        "Also move the documents that exist only there to the trash. The "
        "removal then runs in the background (202)."
    ),
)


def _delete_documents_requested(request: Request) -> bool:
    """The ``delete_documents`` parameter; a typo is an error, not a "no"."""
    value = request.query_params.get("delete_documents")
    if value is None:
        return False
    if value.lower() in {"true", "1"}:
        return True
    if value.lower() in {"false", "0"}:
        return False
    raise ValidationError({"delete_documents": _("Must be a valid boolean.")})


def _being_removed() -> Conflict:
    return Conflict(
        detail={
            "detail": _("The source is being removed."),
            "code": "removing",
        },
    )


def splitting_conflict() -> Conflict:
    return Conflict(
        detail={
            "detail": _("Documents with several files are being split."),
            "code": "splitting",
        },
    )


def _writes(drives: QuerySet[SourceDrive]) -> bool:
    """Whether one of the sources needs write permissions."""
    return drives.exclude(mode=SourceDrive.Mode.READ_ONLY).exists()


class RemovalMixin:
    """``DELETE`` with ``delete_documents`` and the numbers for it (#163)."""

    def _drive_ids(self, instance) -> list[int]:
        raise NotImplementedError

    def _request_removal(self, instance) -> None:
        raise NotImplementedError

    @extend_schema(responses=RemovalSummarySerializer)
    @action(detail=True, methods=["get"], url_path="removal")
    def removal_summary(self, request: Request, pk: str | None = None) -> Response:
        """How many documents a removal affects."""
        drive_ids = self._drive_ids(self.get_object())
        return Response(
            RemovalSummarySerializer(removal.summary(drive_ids, request.user)).data,
        )

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        delete_documents = _delete_documents_requested(request)
        instance = self.get_object()
        if not instance.removing:
            drive_ids = self._drive_ids(instance)
            if not delete_documents:
                if SourceDrive.objects.filter(
                    pk__in=drive_ids,
                    removal_requested_at__isnull=False,
                ).exists():
                    # would cut off a removal with documents halfway
                    raise _being_removed()
                return super().destroy(request, *args, **kwargs)
            if not removal.may_delete_documents(request.user, drive_ids):
                raise PermissionDenied(
                    _("You may not delete all documents of this source."),
                )
        # Already requested: only make sure that it continues.
        self._request_removal(instance)
        return Response({"status": "removing"}, status=status.HTTP_202_ACCEPTED)

    def perform_update(self, serializer) -> None:
        if serializer.instance.removing:
            raise _being_removed()
        super().perform_update(serializer)


class PermissionsMixin:
    """Owner and permissions of accounts and drives (#179).

    Owners without admin rights see only their own, reduced to
    ``own_serializer_class``, and may change nothing but the permissions.
    """

    permission_classes = (IsSourcesAdminOrOwner,)
    own_serializer_class: type[serializers.BaseSerializer]

    def get_serializer_class(self):
        if getattr(self, "swagger_fake_view", False) or ownership.is_sources_admin(
            self.request.user,
        ):
            return super().get_serializer_class()
        return self.own_serializer_class

    def _affected_drives(self, instance) -> list[int]:
        """Drives whose documents get the permissions of ``instance``."""
        raise NotImplementedError

    def _permissions_response(self, request: Request, instance) -> Response:
        stored = ownership.stored_permissions(instance)
        documents = ownership.documents_to_apply(
            self._affected_drives(instance),
            request.user,
        )
        data = {
            "owner": stored.owner_id,
            "permissions": stored.grants,
            "confirmed": ownership.is_confirmed(instance),
            "can_change_owner": ownership.is_sources_admin(request.user),
            "can_apply": request.user.has_perm("documents.change_document"),
            "documents": documents.count(),
            "documents_without_owner": documents.filter(owner__isnull=True).count(),
        }
        if isinstance(instance, SourceDrive):
            data["inherit"] = instance.inherit_permissions
        # ``owner`` is given as ID, which the related field can't represent
        return Response(data)

    @extend_schema(methods=["get"], responses=SourcePermissionsSerializer)
    @extend_schema(
        methods=["patch"],
        request=SourcePermissionsSerializer,
        responses=SourcePermissionsSerializer,
    )
    @action(detail=True, methods=["get", "patch"], url_path="permissions")
    def source_permissions(self, request: Request, pk: str | None = None) -> Response:
        """Owner, users and groups; ``PATCH`` keeps what is not given."""
        instance = self.get_object()
        if request.method == "PATCH":
            serializer = SourcePermissionsSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            if instance.removing:
                raise _being_removed()
            self._save_permissions(request, instance, serializer.validated_data)
        return self._permissions_response(request, instance)

    def _save_permissions(self, request: Request, instance, data) -> None:
        user = request.user
        is_drive = isinstance(instance, SourceDrive)
        if "inherit" in data and not is_drive:
            raise ValidationError(
                {"inherit": _("Only a source can use the account's permissions.")},
            )
        inherit = is_drive and data.get("inherit", instance.inherit_permissions)
        if inherit and ("owner" in data or "set_permissions" in data):
            raise ValidationError(
                {"inherit": _("This source uses the permissions of its account.")},
            )
        apply = data["apply_to_documents"]
        if apply and not user.has_perm("documents.change_document"):
            raise PermissionDenied(_("You may not change documents."))
        current = ownership.stored_permissions(instance)
        if inherit:
            owner_id = instance.account.owner_id
        elif "owner" in data:
            owner_id = data["owner"].pk if data["owner"] else None
        else:
            owner_id = current.owner_id
        if owner_id != current.owner_id and not ownership.is_sources_admin(user):
            raise PermissionDenied(_("Only an admin can change the owner."))
        with transaction.atomic():
            if inherit:
                ownership.inherit_permissions(instance)
            else:
                grants = {
                    act: {**current.grants[act], **data["set_permissions"].get(act, {})}
                    if "set_permissions" in data
                    else current.grants[act]
                    for act in current.grants
                }
                ownership.save_permissions(
                    instance,
                    owner_id=owner_id,
                    grants=grants,
                )
            if apply:
                drive_ids = self._affected_drives(instance)
                transaction.on_commit(
                    lambda: apply_permissions.delay(drive_ids, user.pk),
                )


@extend_schema_view(
    destroy=extend_schema(
        parameters=[DELETE_DOCUMENTS_PARAMETER],
        responses={204: None, 202: OpenApiTypes.OBJECT},
    ),
)
class SourceAccountViewSet(PermissionsMixin, RemovalMixin, viewsets.ModelViewSet):
    """Connected accounts. Accounts of sign-in types (e.g. Microsoft) are
    created through ``connect/``, others (e.g. local folders) directly."""

    queryset = SourceAccount.objects.all()  # for the schema
    serializer_class = SourceAccountSerializer
    own_serializer_class = OwnAccountSerializer
    pagination_class = None

    def get_queryset(self):
        accounts = ownership.accounts_of(self.request.user)
        return accounts.select_related("owner").order_by("name", "pk")

    def _affected_drives(self, instance: SourceAccount) -> list[int]:
        return list(
            instance.drives.filter(inherit_permissions=True).values_list(
                "pk",
                flat=True,
            ),
        )

    def _drive_ids(self, instance: SourceAccount) -> list[int]:
        return list(instance.drives.values_list("pk", flat=True))

    def _request_removal(self, instance: SourceAccount) -> None:
        removal.request_account_removal(instance)

    def _adapter_cls(self, account: SourceAccount):
        try:
            return registry.get(account.adapter_type)
        except UnknownAdapter as exc:
            raise source_error_response(exc) from exc

    @extend_schema(request=ConnectSerializer, responses=AuthorizeUrlSerializer)
    @action(detail=False, methods=["post"])
    def connect(self, request: Request) -> Response:
        """Start a browser sign-in; the client navigates to ``authorize_url``."""
        serializer = ConnectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        cls = registry.get(data["adapter_type"])
        account = data.get("account")
        kind = data.get("kind") or (account.kind if account else None)
        state = secrets.token_urlsafe(32)
        try:
            start = cls.start_auth(
                redirect_uri=oauth_redirect_uri(request),
                state=state,
                kind=kind,
                write=account is not None
                and _writes(SourceDrive.objects.filter(account=account)),
            )
        except SourceError as exc:
            raise source_error_response(exc) from exc
        _remember(
            request,
            state,
            {
                "purpose": "auth",
                "adapter_type": data["adapter_type"],
                "account": account.pk if account else None,
                "session_data": start.session_data,
            },
        )
        return Response({"authorize_url": start.authorize_url})

    @extend_schema(request=AdminConsentSerializer, responses=AuthorizeUrlSerializer)
    @action(detail=False, methods=["post"], url_path="admin-consent")
    def admin_consent(self, request: Request) -> Response:
        """URL where a tenant admin grants consent for the app."""
        serializer = AdminConsentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        cls = registry.get(data["adapter_type"])
        state = secrets.token_urlsafe(32)
        try:
            url = cls.admin_consent_url(
                redirect_uri=oauth_redirect_uri(request),
                state=state,
                tenant=data["tenant"],
                write=_writes(
                    SourceDrive.objects.filter(
                        account__adapter_type=data["adapter_type"],
                    ),
                ),
            )
        except SourceError as exc:
            raise source_error_response(exc) from exc
        _remember(
            request,
            state,
            {"purpose": "admin_consent", "adapter_type": data["adapter_type"]},
        )
        return Response({"authorize_url": url})

    @extend_schema(
        parameters=[OpenApiParameter("search", OpenApiTypes.STR, required=False)],
        responses=AvailableDriveSerializer(many=True),
    )
    @action(detail=True, methods=["get"], url_path="available-drives")
    def available_drives(self, request: Request, pk: str | None = None) -> Response:
        """Drives and libraries of the account that can be added."""
        account = self.get_object()
        cls = self._adapter_cls(account)
        try:
            drives = cls.list_available_drives(
                account,
                search=request.query_params.get("search") or None,
            )
        except AuthExpired as exc:
            _mark_reauth(account, exc)
            raise source_error_response(exc) from exc
        except SourceError as exc:
            raise source_error_response(exc) from exc
        return Response(AvailableDriveSerializer(drives, many=True).data)

    @extend_schema(
        parameters=[
            OpenApiParameter("drive", OpenApiTypes.STR, required=True),
            OpenApiParameter("path", OpenApiTypes.STR, required=False),
        ],
        responses=FolderEntrySerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def folders(self, request: Request, pk: str | None = None) -> Response:
        """Sub folders of ``path`` in drive ``drive`` (external ID)."""
        account = self.get_object()
        drive_id = request.query_params.get("drive")
        if not drive_id:
            raise ValidationError({"drive": _("This parameter is required.")})
        cls = self._adapter_cls(account)
        try:
            folders = cls.list_folders(
                account,
                drive_id,
                request.query_params.get("path") or "/",
            )
        except AuthExpired as exc:
            _mark_reauth(account, exc)
            raise source_error_response(exc) from exc
        except SourceError as exc:
            raise source_error_response(exc) from exc
        except ValueError as exc:
            raise ValidationError({"path": [str(exc)]}) from exc
        return Response(FolderEntrySerializer(folders, many=True).data)


class OAuthCallbackView(APIView):
    """Redirect target of the sign-in. Finishes it and returns to the UI.

    Only the user who started the sign-in (same session, same user) can
    finish it; the ``state`` is single-use and expires.
    """

    permission_classes = (IsSourcesAdmin,)

    @extend_schema(exclude=True)
    def get(self, request: Request) -> HttpResponseRedirect:
        params = {k: v for k, v in request.query_params.items()}
        state = params.get("state", "")
        entry = _pop(request, state) if state else None
        if entry is None or entry.get("user") != request.user.pk:
            return _frontend_redirect(
                connect_error=_("The sign-in expired or was started elsewhere."),
            )
        if entry["purpose"] == "admin_consent":
            if params.get("error"):
                return _frontend_redirect(
                    connect_error=params.get("error_description") or params["error"],
                )
            return _frontend_redirect(admin_consent="ok")
        if params.get("error"):
            return _frontend_redirect(
                connect_error=params.get("error_description") or params["error"],
            )
        try:
            cls = registry.get(entry["adapter_type"])
            info = cls.finish_auth(
                redirect_uri=oauth_redirect_uri(request),
                params=params,
                session_data=entry.get("session_data") or {},
            )
        except (SourceError, ValueError) as exc:
            logger.warning("Sign-in for %s failed: %s", entry["adapter_type"], exc)
            return _frontend_redirect(connect_error=str(exc) or type(exc).__name__)
        account = self._save_account(request, entry, info)
        return _frontend_redirect(connected=account.pk)

    @staticmethod
    def _save_account(request: Request, entry: dict[str, Any], info) -> SourceAccount:
        with transaction.atomic():
            account = None
            if entry.get("account"):
                account = SourceAccount.objects.filter(
                    pk=entry["account"],
                    adapter_type=entry["adapter_type"],
                    removal_requested_at__isnull=True,
                ).first()
            if account is None:
                account = SourceAccount.objects.filter(
                    adapter_type=entry["adapter_type"],
                    tenant_id=info.tenant_id,
                    username=info.username,
                    removal_requested_at__isnull=True,
                ).first()
            if account is None:
                account = SourceAccount(
                    adapter_type=entry["adapter_type"],
                    owner=request.user,
                    name=info.name,
                )
            elif not account.name:
                account.name = info.name
            account.kind = info.kind or account.kind
            account.tenant_id = info.tenant_id
            account.username = info.username
            account.credentials = info.credentials
            account.status = SourceAccount.Status.OK
            account.status_message = ""
            account.save()
        return account


# --------------------------------------------------------------------------
# Drives and rules
# --------------------------------------------------------------------------


class FileListPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 1000


@extend_schema_view(
    list=extend_schema(
        parameters=[OpenApiParameter("account", OpenApiTypes.INT, required=False)],
    ),
    destroy=extend_schema(
        parameters=[DELETE_DOCUMENTS_PARAMETER],
        responses={204: None, 202: OpenApiTypes.OBJECT},
    ),
)
class SourceDriveViewSet(PermissionsMixin, RemovalMixin, viewsets.ModelViewSet):
    """Indexed drives (sources). Deleting one removes only paperless'
    records (and its documents on request); the files in the source stay
    untouched."""

    queryset = SourceDrive.objects.all()  # for the schema
    serializer_class = SourceDriveSerializer
    own_serializer_class = OwnDriveSerializer
    pagination_class = None

    def _affected_drives(self, instance: SourceDrive) -> list[int]:
        return [instance.pk]

    def get_queryset(self):
        qs = ownership.drives_of(self.request.user).select_related(
            "account__owner",
            "owner",
            "sync_state",
        )
        account = self.request.query_params.get("account")
        if account:
            qs = qs.filter(account_id=account)
        return qs

    def _drive_ids(self, instance: SourceDrive) -> list[int]:
        return [instance.pk]

    def _request_removal(self, instance: SourceDrive) -> None:
        removal.request_drive_removal(instance)

    @extend_schema(request=None, responses={202: OpenApiTypes.OBJECT})
    @action(detail=True, methods=["post"])
    def sync(self, request: Request, pk: str | None = None) -> Response:
        """Queue a sync now."""
        drive = self.get_object()
        if not conf.enabled():
            raise Conflict(
                detail={
                    "detail": _("Syncing sources is switched off."),
                    "code": "disabled",
                },
            )
        if not drive.active:
            raise Conflict(
                detail={"detail": _("The source is inactive."), "code": "inactive"},
            )
        task_id = services.queue_sync(drive)
        return Response({"task_id": task_id}, status=status.HTTP_202_ACCEPTED)

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    @action(detail=True, methods=["post"], url_path="retry-failed")
    def retry_failed(self, request: Request, pk: str | None = None) -> Response:
        """Queue the drive's failed files again (#35)."""
        from sources import backlog

        drive = self.get_object()
        count = backlog.retry_failed(drive)
        if count:
            services.queue_feed()
        return Response({"queued": count})

    @extend_schema(
        parameters=[
            OpenApiParameter("cause", OpenApiTypes.STR, required=False),
            OpenApiParameter("page", OpenApiTypes.INT, required=False),
            OpenApiParameter("page_size", OpenApiTypes.INT, required=False),
        ],
        responses=inline_serializer(
            "PaginatedProblemList",
            {
                "count": serializers.IntegerField(),
                "next": serializers.URLField(allow_null=True),
                "previous": serializers.URLField(allow_null=True),
                "results": ProblemSerializer(many=True),
            },
        ),
    )
    @action(detail=True, methods=["get"])
    def problems(self, request: Request, pk: str | None = None) -> Response:
        """Files that could not be indexed, with cause and error (#175)."""
        items = problems.failed_items(self.get_object())
        cause = request.query_params.get("cause")
        if cause:
            items = items.filter(cause=cause)
        paginator = FileListPagination()
        page = paginator.paginate_queryset(
            items.order_by("path", "pk"),
            request,
            view=self,
        )
        return paginator.get_paginated_response(
            ProblemSerializer(page, many=True).data,
        )

    @extend_schema(responses=ProblemGroupSerializer(many=True))
    @action(detail=True, methods=["get"], url_path="problems/summary")
    def problems_summary(self, request: Request, pk: str | None = None) -> Response:
        """Number of failed files per cause."""
        groups = problems.summary(self.get_object())
        return Response(ProblemGroupSerializer(groups, many=True).data)

    def _selected_problems(self, request: Request):
        serializer = ProblemSelectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return problems.select(self.get_object(), **serializer.validated_data)

    @extend_schema(
        request=ProblemSelectionSerializer,
        responses={200: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=["post"], url_path="problems/retry")
    def problems_retry(self, request: Request, pk: str | None = None) -> Response:
        """Queue the selected failed files again."""
        count = problems.retry(self._selected_problems(request))
        if count:
            services.queue_feed()
        return Response({"queued": count})

    @extend_schema(
        request=ProblemSelectionSerializer,
        responses={200: OpenApiTypes.OBJECT},
    )
    @action(detail=True, methods=["post"], url_path="problems/ignore")
    def problems_ignore(self, request: Request, pk: str | None = None) -> Response:
        """Put the selected failed files on the ignore list."""
        return Response({"ignored": problems.ignore(self._selected_problems(request))})

    @extend_schema(
        methods=["get"],
        responses=PathRuleSerializer(many=True),
    )
    @extend_schema(
        methods=["put"],
        request=RulesReplaceSerializer,
        responses=PathRuleSerializer(many=True),
    )
    @action(detail=True, methods=["get", "put"])
    def rules(self, request: Request, pk: str | None = None) -> Response:
        """The drive's rules; ``PUT`` replaces all of them and queues a sync."""
        drive = self.get_object()
        if request.method == "PUT":
            serializer = RulesReplaceSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            specs = serializer.validated_data["rules"]
            validate_rule_specs(drive, specs)
            with transaction.atomic():
                services.replace_rules(drive, specs)
                services.rules_changed(drive)
        rules = drive.path_rules.all()
        return Response(PathRuleSerializer(rules, many=True).data)

    @extend_schema(request=PreviewRequestSerializer, responses=PreviewSerializer)
    @action(detail=True, methods=["post"], url_path="rules/preview")
    def rules_preview(self, request: Request, pk: str | None = None) -> Response:
        """Dry run: which files the given (or stored) rules include."""
        drive = self.get_object()
        serializer = PreviewRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return _run_preview(drive, serializer.validated_data)

    @extend_schema(request=UnsavedPreviewRequestSerializer, responses=PreviewSerializer)
    @action(detail=False, methods=["post"])
    def preview(self, request: Request) -> Response:
        """Dry run for a drive that is not saved yet (add-source dialog).

        Omit ``rules`` to preview the default rules.
        """
        serializer = UnsavedPreviewRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        if data.get("rules") is None:
            data["rules"] = list(services.DEFAULT_PATH_RULES)
        return _run_preview(serializer.build(), data)

    @extend_schema(responses=OpenApiTypes.OBJECT)
    @action(detail=False, methods=["get"], url_path="default-rules")
    def default_rules(self, request: Request) -> Response:
        """Rules a new source starts with."""
        return Response(
            [
                {
                    "kind": str(rule["kind"]),
                    "expression": rule["expression"],
                    "comment": rule.get("comment", ""),
                }
                for rule in services.DEFAULT_PATH_RULES
            ],
        )


@extend_schema_view(
    list=extend_schema(
        parameters=[OpenApiParameter("drive", OpenApiTypes.INT, required=False)],
    ),
)
class PathRuleViewSet(viewsets.ModelViewSet):
    """Single path rules. Every change queues a sync of the drive."""

    serializer_class = PathRuleSerializer
    permission_classes = (IsSourcesAdmin,)
    pagination_class = None

    def get_queryset(self):
        qs = PathRule.objects.select_related("drive", "drive__account")
        drive = self.request.query_params.get("drive")
        if drive:
            qs = qs.filter(drive_id=drive)
        return qs.order_by("drive_id", "position", "pk")

    def perform_create(self, serializer) -> None:
        with transaction.atomic():
            rule = serializer.save()
            services.rules_changed(rule.drive)

    def perform_update(self, serializer) -> None:
        with transaction.atomic():
            rule = serializer.save()
            services.rules_changed(rule.drive)

    def perform_destroy(self, instance: PathRule) -> None:
        drive = instance.drive
        with transaction.atomic():
            instance.delete()
            services.rules_changed(drive)

    @extend_schema(
        request=RuleTestRequestSerializer,
        responses=RuleTestResultSerializer,
    )
    @action(detail=False, methods=["post"])
    def test(self, request: Request) -> Response:
        """Would this path be indexed, and which rule decided?"""
        serializer = RuleTestRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        specs = serializer.validated_data.get("rules")
        drive = serializer.build_drive()
        try:
            result = test_path(drive, serializer.validated_data["path"], specs)
        except RuleErrors as exc:
            raise _rule_errors_response(exc, len(specs or [])) from exc
        except ValueError as exc:
            raise ValidationError({"path": [str(exc)]}) from exc
        return Response(RuleTestResultSerializer(result).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("drive", OpenApiTypes.INT, required=False),
            OpenApiParameter("reason", OpenApiTypes.STR, required=False),
        ],
    ),
)
class IgnoredItemViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """Files that are not indexed although the rules include them.

    ``DELETE`` re-includes the file (and queues a sync). A file the photo
    heuristic ignored is never ignored by it again.
    """

    serializer_class = IgnoredItemSerializer
    permission_classes = (IsSourcesAdmin,)
    pagination_class = FileListPagination

    def get_queryset(self):
        qs = IgnoredItem.objects.select_related("drive")
        drive = self.request.query_params.get("drive")
        if drive:
            qs = qs.filter(drive_id=drive)
        reason = self.request.query_params.get("reason")
        if reason:
            qs = qs.filter(reason=reason)
        return qs.order_by("drive_id", "path", "pk")

    def perform_create(self, serializer) -> None:
        with transaction.atomic():
            item = serializer.save()
            services.rules_changed(item.drive)

    def perform_destroy(self, instance: IgnoredItem) -> None:
        drive = instance.drive
        with transaction.atomic():
            services.reinclude(instance)
            services.rules_changed(drive)


# --------------------------------------------------------------------------
# Document locations
# --------------------------------------------------------------------------


class DocumentSourcesView(APIView):
    """Where the original of a document lives."""

    permission_classes = (IsAuthenticated,)

    @extend_schema(responses=DocumentSourcesSerializer)
    def get(self, request: Request, document_id: int) -> Response:
        document = get_object_or_404(
            Document.objects.select_related("owner"),
            pk=document_id,
        )
        user = request.user
        if not user.has_perm("documents.view_document") or not (
            user.is_superuser or has_perms_owner_aware(user, "view_document", document)
        ):
            # Same answer as for a missing document: don't leak existence
            if user.has_perm("documents.view_document"):
                raise NotFound
            raise PermissionDenied
        locations = list(
            DocumentLocation.objects.filter(document=document)
            .select_related("drive", "drive__account")
            .order_by("drive__priority", "drive_id", "pk"),
        )
        preferred = preferred_location(document)
        operation = (
            FileOperation.objects.select_related("drive")
            .filter(document=document)
            .first()
        )
        # Same rule as the backend check in sources.operations
        indexed = bool(locations) and not document.filename
        data = DocumentSourcesSerializer(
            {
                "document": document.pk,
                "external": bool(locations),
                "indexed": indexed,
                "blocked_operations": sorted(BLOCKED_OPERATIONS) if indexed else [],
                "locations": locations,
                "file_operation": fileops.state(operation) if operation else None,
                "deleted_file": deletion.state(document.pk),
                "on_delete": deletion.on_delete(document.pk),
            },
            context={"preferred_id": preferred.pk if preferred else None},
        ).data
        return Response(data)


def _changeable_document(request: Request, document_id: int) -> Document:
    document = get_object_or_404(
        Document.objects.select_related("owner"),
        pk=document_id,
    )
    user = request.user
    if not user.has_perm("documents.view_document") or not (
        user.is_superuser or has_perms_owner_aware(user, "view_document", document)
    ):
        if user.has_perm("documents.view_document"):
            raise NotFound
        raise PermissionDenied
    if not user.has_perm("documents.change_document") or not (
        user.is_superuser or has_perms_owner_aware(user, "change_document", document)
    ):
        raise PermissionDenied
    return document


class FileOperationRetryView(APIView):
    """Try to upload, move or rename the file of a document again now.

    E.g. after changing the mode of the source. A document with an inbox tag
    still waits. Requires the right to change the document.
    """

    permission_classes = (IsAuthenticated,)

    @extend_schema(request=None, responses=FileOperationStateSerializer)
    def post(self, request: Request, document_id: int) -> Response:
        document = _changeable_document(request, document_id)
        if not conf.enabled():
            raise Conflict(
                detail={
                    "detail": _("Syncing sources is switched off."),
                    "code": "disabled",
                },
            )
        operation = FileOperation.objects.filter(document=document).first()
        if operation is None or fileops.state(operation) is None:
            raise Conflict(
                detail={
                    "detail": _("Nothing is planned for the file of this document."),
                    "code": "no_file_operation",
                },
            )
        with transaction.atomic():
            fileops.retry(operation)
        operation.refresh_from_db()
        state = fileops.state(operation)
        if state is None:  # the file is where it belongs already
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(FileOperationStateSerializer(state).data)


class DeletedFileRetryView(APIView):
    """Try again to bring back the file of a restored document.

    Requires the right to change the document.
    """

    permission_classes = (IsAuthenticated,)

    @extend_schema(request=None, responses=DeletedFileStateSerializer)
    def post(self, request: Request, document_id: int) -> Response:
        document = _changeable_document(request, document_id)
        rows = DeletedFile.objects.filter(document_id=document.pk)
        if not conf.enabled() or not deletion.retry(rows):
            raise Conflict(
                detail={
                    "detail": _("There is nothing to try again for this document."),
                    "code": "no_deleted_file",
                },
            )
        state = deletion.state(document.pk)
        if state is None:  # it is back already
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(DeletedFileStateSerializer(state).data)


class FileChangeViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Large changes of files that wait for a confirmation (#191)."""

    serializer_class = FileChangeSerializer
    permission_classes = (IsSourcesAdmin,)
    pagination_class = FileListPagination

    def get_queryset(self):
        return (
            fileops.to_confirm()
            .select_related("document", "drive", "old_drive")
            .order_by("drive_id", "folder", "file_name", "pk")
        )

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        page = self.paginate_queryset(self.get_queryset())
        serializer = self.get_serializer(
            page,
            many=True,
            context={
                **self.get_serializer_context(),
                "twins": merging.expected_twins(fileops.plans(page)),
            },
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(responses=FileChangeSummarySerializer)
    @action(detail=False, methods=["get"], pagination_class=None)
    def summary(self, request: Request) -> Response:
        """How much is waiting."""
        operations = fileops.to_confirm()
        waiting = operations.filter(status=FileOperation.Status.CONFIRM).count()
        return Response(
            FileChangeSummarySerializer(
                {
                    "waiting": waiting,
                    "collected": operations.count() - waiting,
                    "merges": len(merging.expected_twins(fileops.plans(operations))),
                    "limit": conf.confirm_file_changes_above(),
                },
            ).data,
        )

    def _selected(self, request: Request) -> QuerySet[FileOperation]:
        serializer = FileChangeDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        operations = fileops.to_confirm()
        if serializer.validated_data["all"]:
            return operations
        return operations.filter(
            document_id__in=serializer.validated_data["documents"],
        )

    @extend_schema(
        request=FileChangeDecisionSerializer,
        responses=FileChangeDecisionResultSerializer,
    )
    @action(detail=False, methods=["post"], pagination_class=None)
    def confirm(self, request: Request) -> Response:
        """Rename or move the selected files."""
        return Response({"count": fileops.confirm(self._selected(request))})

    @extend_schema(
        request=FileChangeDecisionSerializer,
        responses=FileChangeDecisionResultSerializer,
    )
    @action(detail=False, methods=["post"], pagination_class=None)
    def reject(self, request: Request) -> Response:
        """Leave the selected files where they are until their target changes.

        What was changed in Paperless stays.
        """
        return Response({"count": fileops.reject(self._selected(request))})


class ChangeDocumentsMixin(DocumentSelectionMixin):
    """Selected documents, with the same selection as upstream's bulk operations."""

    #: Needed for the request at all.
    required_permission = "documents.change_document"

    def _changeable(
        self,
        user: User,
        documents: QuerySet[Document],
    ) -> QuerySet[Document]:
        """Those of ``documents`` on which the user may do this."""
        return documents.filter(
            pk__in=permitted_document_ids(user, perm="change_document"),
        )

    def _selected_documents(
        self,
        request: Request,
        serializer_class: type[DocumentSelectionSerializer] = (
            DocumentSelectionSerializer
        ),
    ) -> tuple[list[int], list[int], dict[str, Any]]:
        """IDs of those the user may see and of those they may change, and the
        validated request."""
        user = request.user
        if not user.has_perm(self.required_permission):
            raise PermissionDenied
        serializer = serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        ids = Document.objects.filter(
            pk__in=self._resolve_document_ids(
                user=user,
                validated_data=serializer.validated_data,
            ),
        )
        changeable = ids
        if not user_is_unrestricted(user):
            ids = ids.filter(pk__in=permitted_document_ids(user))
            changeable = self._changeable(user, ids)
        if ids.count() > sorting.MAX_DOCUMENTS:
            raise ValidationError(
                {
                    "documents": _("Select at most %(count)s documents.")
                    % {"count": sorting.MAX_DOCUMENTS},
                },
            )
        return (
            list(ids.values_list("pk", flat=True)),
            list(changeable.values_list("pk", flat=True)),
            serializer.validated_data,
        )


@extend_schema_view(
    post=extend_schema(
        operation_id="sources_storage_moves",
        request=DocumentSelectionSerializer,
        responses=StorageMoveResultSerializer,
    ),
)
class StorageMoveView(ChangeDocumentsMixin, APIView):
    """Move documents to their storage path (#195).

    ``POST storage-moves/preview/`` only says what would happen. Takes the same
    selection as upstream's bulk operations.
    """

    permission_classes = (IsAuthenticated,)
    preview = False

    def _plan(self, request: Request) -> sorting.Plan:
        if not request.user.has_perm("documents.change_document"):
            raise PermissionDenied
        if not conf.enabled():
            raise Conflict(
                detail={
                    "detail": _("Syncing sources is switched off."),
                    "code": "disabled",
                },
            )
        ids, changeable, _data = self._selected_documents(request)
        return sorting.plan(ids, changeable=changeable)

    def post(self, request: Request) -> Response:
        plan = self._plan(request)
        if self.preview:
            return Response(StorageMovePlanSerializer(plan).data)
        return Response(
            StorageMoveResultSerializer(
                {
                    "count": sorting.start(plan.moves),
                    "needs_confirmation": plan.needs_confirmation,
                },
            ).data,
        )


@extend_schema_view(
    post=extend_schema(
        operation_id="sources_storage_moves_preview",
        request=DocumentSelectionSerializer,
        responses=StorageMovePlanSerializer,
    ),
)
class StorageMovePreviewView(StorageMoveView):
    """What moving documents to their storage path would do."""

    preview = True


@extend_schema_view(
    post=extend_schema(
        operation_id="sources_filename_dates",
        request=FilenameDatesRequestSerializer,
        responses=FilenameDatesResultSerializer,
    ),
)
class FilenameDatesView(ChangeDocumentsMixin, APIView):
    """Set the creation date of documents from their file names (#212).

    ``POST filename-dates/preview/`` only says what would happen.
    """

    permission_classes = (IsAuthenticated,)

    def post(self, request: Request) -> Response:
        ids, changeable, data = self._selected_documents(
            request,
            FilenameDatesRequestSerializer,
        )
        plan = filename_dates.plan(ids, changeable=changeable)
        count = filename_dates.start(
            [
                change
                for change in plan.changes
                if data["include_changed"] or not change.changed_later
            ],
            user=request.user,
        )
        return Response(FilenameDatesResultSerializer({"count": count}).data)


@extend_schema_view(
    post=extend_schema(
        operation_id="sources_filename_dates_preview",
        request=DocumentSelectionSerializer,
        responses=FilenameDatesPlanSerializer,
    ),
)
class FilenameDatesPreviewView(ChangeDocumentsMixin, APIView):
    """Which creation dates differ from the file names."""

    permission_classes = (IsAuthenticated,)

    def post(self, request: Request) -> Response:
        ids, changeable, _data = self._selected_documents(request)
        plan = filename_dates.plan(ids, changeable=changeable)
        return Response(FilenameDatesPlanSerializer(plan).data)


class DeleteDocumentsMixin(ChangeDocumentsMixin):
    """The same rights as for upstream's bulk operation "delete"."""

    required_permission = "documents.delete_document"

    def _changeable(
        self,
        user: User,
        documents: QuerySet[Document],
    ) -> QuerySet[Document]:
        if not user.has_perm("documents.change_document"):
            return documents.none()
        return (
            super()
            ._changeable(user, documents)
            .filter(
                Q(owner=user) | Q(owner__isnull=True),
            )
        )


@extend_schema_view(
    post=extend_schema(
        operation_id="sources_ignore_files",
        request=DocumentSelectionSerializer,
        responses=IgnoreFilesResultSerializer,
    ),
)
class IgnoreFilesView(DeleteDocumentsMixin, APIView):
    """Take documents out of the index and ignore their files (#216).

    The files stay as they are, in every mode of their source; the documents go
    to the trash in the background. ``POST ignore-files/preview/`` only says what
    would happen.
    """

    permission_classes = (IsAuthenticated,)

    def _plan(self, request: Request) -> ignoring.Plan:
        ids, deletable, _data = self._selected_documents(request)
        return ignoring.plan(ids, deletable=deletable)

    def post(self, request: Request) -> Response:
        if splitting.in_the_way():
            raise splitting_conflict()
        documents = self._plan(request).documents
        if documents:
            transaction.on_commit(lambda: ignore_files.delay(documents))
        return Response(IgnoreFilesResultSerializer({"count": len(documents)}).data)


@extend_schema_view(
    post=extend_schema(
        operation_id="sources_ignore_files_preview",
        request=DocumentSelectionSerializer,
        responses=IgnoreFilesPlanSerializer,
    ),
)
class IgnoreFilesPreviewView(IgnoreFilesView):
    """What ignoring the files of documents would do."""

    def post(self, request: Request) -> Response:
        return Response(IgnoreFilesPlanSerializer(self._plan(request)).data)


class FoundPhotosMixin(DeleteDocumentsMixin):
    """Suggested photos (#217), limited to documents that the user may delete."""

    permission_classes = (IsSourcesAdmin,)

    def _findings(self, request: Request, group: str) -> QuerySet[DocumentLocation]:
        user = request.user
        found = photo_search.findings(group)
        if user_is_unrestricted(user):
            return found
        if not user.has_perm(self.required_permission):
            return found.none()
        return found.filter(
            document__in=self._changeable(user, Document.objects.all()),
        )


class PhotoSearchView(FoundPhotosMixin, APIView):
    """The search for photos among the indexed images (#217).

    ``POST`` starts it for all active sources, or continues it; ``DELETE`` stops
    it. It runs in the background and changes nothing.
    """

    def _state(self, request: Request) -> Response:
        return Response(
            PhotoSearchSerializer(
                {
                    **dataclasses.asdict(photo_search.progress()),
                    "found": {
                        group: self._findings(request, group).count()
                        for group in photo_search.Group.values
                    },
                },
            ).data,
        )

    @extend_schema(operation_id="sources_photo_search", responses=PhotoSearchSerializer)
    def get(self, request: Request) -> Response:
        return self._state(request)

    @extend_schema(
        operation_id="sources_photo_search_start",
        request=None,
        responses=PhotoSearchSerializer,
    )
    def post(self, request: Request) -> Response:
        if not conf.enabled():
            raise Conflict(
                detail={
                    "detail": _("Syncing sources is switched off."),
                    "code": "disabled",
                },
            )
        photo_search.start()
        return self._state(request)

    @extend_schema(
        operation_id="sources_photo_search_stop",
        responses={200: PhotoSearchSerializer},
    )
    def delete(self, request: Request) -> Response:
        photo_search.stop()
        return self._state(request)


class FoundPhotosView(FoundPhotosMixin, APIView):
    """Images that may be photos, and what to do with them (#217)."""

    @extend_schema(
        operation_id="sources_photos",
        parameters=[FoundPhotosQuerySerializer],
        responses=FoundPhotosSerializer,
    )
    def get(self, request: Request) -> Response:
        query = FoundPhotosQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        found = self._findings(request, query.validated_data["group"])
        return Response(
            FoundPhotosSerializer(
                {"count": found.count(), "results": found[: sorting.MAX_DOCUMENTS]},
            ).data,
        )

    @extend_schema(
        operation_id="sources_photos_decide",
        request=PhotoDecisionSerializer,
        responses=PhotoDecisionResultSerializer,
    )
    def post(self, request: Request) -> Response:
        if splitting.in_the_way():
            raise splitting_conflict()
        serializer = PhotoDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        chosen = serializer.validated_data
        suggested = {
            document_id
            for group in photo_search.Group.values
            for document_id in self._findings(request, group)
            .filter(document_id__in=[*chosen["ignore"], *chosen["keep"]])
            .values_list("document_id", flat=True)
        }
        ids = suggested & set(chosen["ignore"])
        documents = ignoring.plan(ids, deletable=ids).documents
        kept = photo_search.keep(suggested & set(chosen["keep"]))
        if documents:
            # "heuristic": the ignore list says that they were taken for photos
            transaction.on_commit(
                lambda: ignore_files.delay(documents, IgnoredItem.Reason.HEURISTIC),
            )
        return Response(
            PhotoDecisionResultSerializer(
                {"ignored": len(documents), "kept": kept},
            ).data,
        )


class FileDeletionViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Files of deleted documents that wait for a confirmation or failed (#194)."""

    serializer_class = FileDeletionSerializer
    permission_classes = (IsSourcesAdmin,)
    pagination_class = FileListPagination
    filter_backends = (DjangoFilterBackend,)
    filterset_fields = {"status": ["exact"]}

    def get_queryset(self):
        return (
            (deletion.to_confirm() | deletion.failed())
            .select_related("drive__account")
            .order_by("drive_id", "path", "pk")
        )

    @extend_schema(responses=FileDeletionSummarySerializer)
    @action(
        detail=False,
        methods=["get"],
        pagination_class=None,
        filter_backends=(),
    )
    def summary(self, request: Request) -> Response:
        """How much is waiting, and how much did not work."""
        return Response(
            FileDeletionSummarySerializer(
                {
                    "waiting": deletion.to_confirm().count(),
                    "failed": deletion.failed().count(),
                    "limit": conf.confirm_file_changes_above(),
                },
            ).data,
        )

    def _decide(
        self,
        request: Request,
        rows: QuerySet[DeletedFile],
        decide: Callable[[QuerySet[DeletedFile]], int],
    ) -> Response:
        serializer = FileChangeDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not serializer.validated_data["all"]:
            rows = rows.filter(
                document_id__in=serializer.validated_data["documents"],
            )
        return Response({"count": decide(rows)})

    @extend_schema(
        request=FileChangeDecisionSerializer,
        responses=FileChangeDecisionResultSerializer,
    )
    @action(detail=False, methods=["post"], pagination_class=None)
    def confirm(self, request: Request) -> Response:
        """Delete the selected files."""
        return self._decide(request, deletion.to_confirm(), deletion.confirm)

    @extend_schema(
        request=FileChangeDecisionSerializer,
        responses=FileChangeDecisionResultSerializer,
    )
    @action(detail=False, methods=["post"], pagination_class=None)
    def reject(self, request: Request) -> Response:
        """Keep the selected files. Their documents stay in the trash."""
        return self._decide(request, deletion.to_confirm(), deletion.reject)

    @extend_schema(
        request=FileChangeDecisionSerializer,
        responses=FileChangeDecisionResultSerializer,
    )
    @action(detail=False, methods=["post"], pagination_class=None)
    def retry(self, request: Request) -> Response:
        """Try again to delete or restore the selected files that failed."""
        return self._decide(request, deletion.failed(), deletion.retry)

    @extend_schema(
        request=FileChangeDecisionSerializer,
        responses=FileChangeDecisionResultSerializer,
    )
    @action(detail=False, methods=["post"], pagination_class=None)
    def dismiss(self, request: Request) -> Response:
        """Accept for the selected files that they could not be deleted."""
        return self._decide(request, deletion.failed(), deletion.dismiss)


class StoragePathsView(APIView):
    """Storage locations of all storage paths the user may view (#187)."""

    permission_classes = (IsAuthenticated,)

    @extend_schema(
        operation_id="sources_storage_paths_list",
        responses=StoragePathTargetsSerializer,
    )
    def get(self, request: Request) -> Response:
        user = request.user
        if not user.has_perm("documents.view_storagepath"):
            raise PermissionDenied
        paths = StoragePath.objects.select_related("source_target__drive").order_by(
            "name",
            "pk",
        )
        if not user_is_unrestricted(user):
            paths = paths.filter(
                pk__in=permitted_object_ids(user, StoragePath, "view_storagepath"),
            )
        drives = ownership.selectable_drives(user).order_by("name", "pk")
        return Response(
            StoragePathTargetsSerializer(
                {"storage_paths": paths, "drives": drives},
                context={"request": request},
            ).data,
        )


class StoragePathView(APIView):
    """Storage location of one storage path.

    ``PATCH`` changes path and location together, so that no file goes to a
    target in between. ``/api/storage_paths/`` knows only the path.
    """

    permission_classes = (IsAuthenticated,)

    def _get(self, request: Request, pk: int, perm: str) -> StoragePath:
        storage_path = get_object_or_404(StoragePath, pk=pk)
        user = request.user
        if not user.has_perm("documents.view_storagepath"):
            raise PermissionDenied
        if not has_perms_owner_aware(user, "view_storagepath", storage_path):
            raise NotFound
        if not user.has_perm(f"documents.{perm}") or not has_perms_owner_aware(
            user,
            perm,
            storage_path,
        ):
            raise PermissionDenied
        return storage_path

    def _response(self, request: Request, storage_path: StoragePath) -> Response:
        storage_path.refresh_from_db()
        return Response(
            StoragePathTargetSerializer(
                storage_path,
                context={"request": request},
            ).data,
        )

    @extend_schema(responses=StoragePathTargetSerializer)
    def get(self, request: Request, pk: int) -> Response:
        return self._response(request, self._get(request, pk, "view_storagepath"))

    @extend_schema(
        request=StoragePathTargetSerializer,
        responses=StoragePathTargetSerializer,
    )
    def patch(self, request: Request, pk: int) -> Response:
        storage_path = self._get(request, pk, "change_storagepath")
        storage_paths.check_may_change(request.user, storage_path)
        serializer = StoragePathTargetSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        rule = values.pop("rule", None)
        with transaction.atomic():
            if values or rule is None:
                storage_paths.change(storage_path, **values)
            if rule:
                storage_rules.change(storage_path, rule)
        return self._response(request, storage_path)


class StoragePathOrderView(APIView):
    """The order in which the rules of the storage paths are checked (#214)."""

    permission_classes = (IsAuthenticated,)

    @extend_schema(
        request=StoragePathOrderSerializer,
        responses={204: None},
    )
    def post(self, request: Request) -> Response:
        user = request.user
        if not user.has_perm("documents.change_storagepath"):
            raise PermissionDenied
        serializer = StoragePathOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        wanted = serializer.validated_data["storage_paths"]
        paths = StoragePath.objects.filter(pk__in=wanted)
        # The place of a rule matters for the others, too
        if not user_is_unrestricted(user) and set(wanted) - set(
            permitted_object_ids(user, StoragePath, "change_storagepath"),
        ):
            raise PermissionDenied
        for storage_path in paths:
            storage_paths.check_may_change(user, storage_path)
        storage_rules.reorder(wanted)
        return Response(status=status.HTTP_204_NO_CONTENT)


class DocumentStoragePathView(APIView):
    """Whether the storage path of a document follows the rules (#214).

    ``POST`` sets it back to automatic, or keeps the current storage path.
    """

    permission_classes = (IsAuthenticated,)

    def _get(self, request: Request, document_id: int, perm: str) -> Document:
        document = get_object_or_404(
            Document.objects.select_related("owner", "storage_path"),
            pk=document_id,
            root_document__isnull=True,
        )
        user = request.user
        if not has_perms_owner_aware(user, "view_document", document):
            raise NotFound
        if not user.has_perm(f"documents.{perm}") or not has_perms_owner_aware(
            user,
            perm,
            document,
        ):
            raise PermissionDenied
        return document

    @extend_schema(responses=DocumentStoragePathSerializer)
    def get(self, request: Request, document_id: int) -> Response:
        document = self._get(request, document_id, "view_document")
        return Response(
            DocumentStoragePathSerializer(storage_assignment.preview(document)).data,
        )

    @extend_schema(
        request=DocumentStoragePathSerializer,
        responses=DocumentStoragePathSerializer,
    )
    def post(self, request: Request, document_id: int) -> Response:
        document = self._get(request, document_id, "change_document")
        serializer = DocumentStoragePathSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if serializer.validated_data["mode"] == "fixed":
            storage_assignment.fix(document)
        else:
            storage_assignment.set_automatic(document)
            storage_assignment.check([document.pk], in_request=False)
        return self.get(request, document_id)


@extend_schema_view(
    post=extend_schema(
        operation_id="sources_storage_path_checks",
        request=StoragePathCheckRequestSerializer,
        responses=StoragePathCheckResultSerializer,
    ),
)
class StoragePathCheckView(ChangeDocumentsMixin, APIView):
    """Check the storage path rules for documents again (#214): after changing the
    rules, or to set fixed documents back to automatic.

    ``POST storage-path-checks/preview/`` only says what would happen.
    """

    permission_classes = (IsAuthenticated,)

    def _plan(self, request: Request) -> storage_assignment.Plan:
        ids, changeable, data = self._selected_documents(
            request,
            StoragePathCheckRequestSerializer,
        )
        return storage_assignment.plan(
            ids,
            changeable=changeable,
            include_fixed=data["include_fixed"],
        )

    def post(self, request: Request) -> Response:
        count = storage_assignment.start(self._plan(request))
        return Response(StoragePathCheckResultSerializer({"count": count}).data)


@extend_schema_view(
    post=extend_schema(
        operation_id="sources_storage_path_checks_preview",
        request=StoragePathCheckRequestSerializer,
        responses=StoragePathCheckPlanSerializer,
    ),
)
class StoragePathCheckPreviewView(StoragePathCheckView):
    """Which documents would get another storage path."""

    def post(self, request: Request) -> Response:
        return Response(StoragePathCheckPlanSerializer(self._plan(request)).data)


class IndexedDocumentsView(APIView):
    """Which of the given documents are indexed from a source?

    For the document list's bulk editor: it disables file operations that
    the backend would reject (``sources.operations``). Documents the user may
    not view are left out of the answer.
    """

    permission_classes = (IsAuthenticated,)

    @extend_schema(
        request=IndexedDocumentsRequestSerializer,
        responses=IndexedDocumentsSerializer,
    )
    def post(self, request: Request) -> Response:
        serializer = IndexedDocumentsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = request.user
        if not user.has_perm("documents.view_document"):
            raise PermissionDenied
        visible = Document.objects.filter(
            pk__in=serializer.validated_data["documents"],
        )
        if not user_is_unrestricted(user):
            visible = visible.filter(pk__in=permitted_document_ids(user))
        indexed = indexed_document_ids(visible.values_list("pk", flat=True))
        deleted = deletion.deleted_with(visible.values_list("pk", flat=True))
        return Response(
            IndexedDocumentsSerializer(
                {
                    "indexed": indexed,
                    "blocked_operations": sorted(BLOCKED_OPERATIONS),
                    "deleted_with_file": sorted(deleted),
                    "deleted_for_good": sorted(
                        pk for pk, place in deleted.items() if place == RemovedTo.GONE
                    ),
                    "sources_delete_files": SourceDrive.objects.filter(
                        mode=SourceDrive.Mode.MOVE_RENAME_DELETE,
                    ).exists(),
                    "can_move_files": sorting.available(),
                    "can_ignore_files": SourceDrive.objects.exists(),
                },
            ).data,
        )
