"""Serializers of the ``/api/sources/`` endpoints (#53).

Credentials are never serialized. Drives and rules are created through
:mod:`sources.services`, so the sync state and normalized rule expressions
stay consistent with what the sync expects.
"""

from __future__ import annotations

import functools
import posixpath
from typing import TYPE_CHECKING
from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from documents.serialisers import DocumentSelectionSerializer
from documents.serialisers import SetPermissionsMixin
from documents.serialisers import SetPermissionsSerializer
from documents.serialisers import StoragePathSerializer
from sources import conf
from sources import deletion
from sources import filename_dates
from sources import ignoring
from sources import naming
from sources import ownership
from sources import photo_search
from sources import problems
from sources import services
from sources import sorting
from sources import storage_paths
from sources import storage_rules
from sources import targets
from sources.adapters import normalize_path
from sources.exceptions import UnknownAdapter
from sources.models import DeletedFile
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import PendingItem
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import SplitProgress
from sources.models import StoragePathTarget
from sources.models import SyncState
from sources.pathrules import InvalidRule
from sources.registry import registry
from sources.storage_rule_fields import StoragePathRuleSerializer

if TYPE_CHECKING:
    from documents.models import StoragePath

# --------------------------------------------------------------------------
# Status (existing endpoint, extended additively)
# --------------------------------------------------------------------------


class SyncStateSerializer(serializers.ModelSerializer):
    class Meta:
        model = SyncState
        fields = (
            "last_run",
            "last_success",
            "last_error",
            "items_total",
            "last_counts",
            "warnings",
        )
        read_only_fields = fields


class BacklogSerializer(serializers.Serializer):
    """Files of a drive waiting to be indexed (#35)."""

    pending = serializers.IntegerField()
    processing = serializers.IntegerField()
    failed = serializers.IntegerField()
    done_last_hour = serializers.IntegerField()
    eta_seconds = serializers.IntegerField(allow_null=True)
    waiting = serializers.BooleanField()
    stalled_seconds = serializers.IntegerField(allow_null=True)
    held = serializers.IntegerField(
        help_text="Pending files that may have been moved here from a source "
        "that can't be reached; they are indexed after a day at the latest.",
    )
    held_for = serializers.ListField(
        child=serializers.CharField(),
        help_text="Names of those sources (only for admins).",
    )


def drive_backlog(drive: SourceDrive) -> dict[str, Any]:
    from sources import backlog

    return backlog.progress(drive).as_dict()


def drive_health(drive: SourceDrive) -> str:
    """One word for the UI: removing, inactive, reauth_required, error, never,
    offline, ok."""
    from sources.sync import OFFLINE_WARNING

    if drive.removing:
        return "removing"
    if not drive.active:
        return "inactive"
    if drive.account.status == SourceAccount.Status.REAUTH_REQUIRED:
        return "reauth_required"
    state = getattr(drive, "sync_state", None)
    if drive.account.status == SourceAccount.Status.ERROR:
        return "error"
    if state is None or state.last_run is None:
        return "never"
    if OFFLINE_WARNING in (state.warnings or []):
        return "offline"
    if state.last_error:
        return "error"
    return "ok"


class DriveStatusSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    short_name = serializers.CharField()
    kind = serializers.CharField()
    active = serializers.BooleanField()
    account = serializers.IntegerField(source="account_id")
    account_name = serializers.CharField(source="account.name")
    adapter_type = serializers.CharField(source="account.adapter_type")
    health = serializers.SerializerMethodField()
    sync_state = SyncStateSerializer(read_only=True, allow_null=True, default=None)
    backlog = serializers.SerializerMethodField()

    def get_health(self, drive: SourceDrive) -> str:
        return drive_health(drive)

    @extend_schema_field(BacklogSerializer)
    def get_backlog(self, drive: SourceDrive) -> dict[str, Any]:
        return drive_backlog(drive)


class SplitProgressSerializer(serializers.ModelSerializer):
    """Splitting documents that stood for several files (#188)."""

    skipped = serializers.SerializerMethodField(
        help_text="Number of documents that could not be split.",
    )

    class Meta:
        model = SplitProgress
        fields = ("total", "done", "skipped", "started_at", "finished_at")
        read_only_fields = fields

    def get_skipped(self, progress: SplitProgress) -> int:
        return len(progress.skipped)


class SourcesStatusSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(read_only=True)
    has_sources = serializers.BooleanField(
        read_only=True,
        help_text="Whether the user may see or manage any account or source.",
    )
    drives = DriveStatusSerializer(many=True, read_only=True)
    splitting = SplitProgressSerializer(
        read_only=True,
        allow_null=True,
        help_text="Progress of giving every file its own document; null if there "
        "is nothing to report. Only for admins.",
    )


class RemovalSummarySerializer(serializers.Serializer):
    """What removing a source or account means for its documents (#163)."""

    documents_only_here = serializers.IntegerField(
        help_text="Deleted with delete_documents=true, else left without original.",
    )
    documents_stored = serializers.IntegerField(
        help_text="Kept: Paperless stores the original itself.",
    )
    can_delete_documents = serializers.BooleanField(
        help_text="Whether the user may delete all documents_only_here.",
    )
    storage_paths = serializers.ListField(
        child=serializers.CharField(),
        help_text="Storage paths that point to it. They move no files afterwards.",
    )


class DriveFilterOptionSerializer(serializers.Serializer):
    """A drive as offered by the document list's source filter (#142)."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    short_name = serializers.CharField()
    kind = serializers.CharField()
    account_name = serializers.CharField(source="account.name")
    document_count = serializers.IntegerField(
        help_text="Documents the user may view with a location in this drive.",
    )


# --------------------------------------------------------------------------
# Adapters
# --------------------------------------------------------------------------


class CapabilitiesSerializer(serializers.Serializer):
    push_notifications = serializers.BooleanField()
    stable_ids = serializers.BooleanField()
    upload = serializers.BooleanField()
    streaming = serializers.BooleanField()
    preview = serializers.BooleanField()
    interactive_auth = serializers.BooleanField()
    modes = serializers.ListField(
        child=serializers.ChoiceField(choices=SourceDrive.Mode.choices),
        help_text="Modes a source of this type can have.",
    )
    external_mode = serializers.BooleanField(
        help_text="The mode is set outside Paperless (Windows: on the PC).",
    )
    recycle_bin = serializers.BooleanField(
        help_text="Deleted files go to a recycle bin of the source.",
    )
    trash_folder = serializers.BooleanField(
        help_text="A trash folder can be set for deleted files.",
    )


class AdapterTypeSerializer(serializers.Serializer):
    type_key = serializers.CharField()
    display_name = serializers.CharField()
    capabilities = CapabilitiesSerializer()


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------


def _adapter_cls(type_key: str):
    try:
        return registry.get(type_key)
    except UnknownAdapter:
        raise serializers.ValidationError(
            {"adapter_type": _("Unknown source type.")},
        ) from None


class SourceAccountSerializer(serializers.ModelSerializer):
    adapter_name = serializers.SerializerMethodField()
    has_credentials = serializers.BooleanField(read_only=True)
    removing = serializers.BooleanField(read_only=True)
    drive_count = serializers.SerializerMethodField()
    owner_name = serializers.CharField(
        source="owner.username",
        read_only=True,
        allow_null=True,
        default=None,
    )

    class Meta:
        model = SourceAccount
        fields = (
            "id",
            "adapter_type",
            "adapter_name",
            "name",
            "kind",
            "tenant_id",
            "username",
            "status",
            "status_message",
            "has_credentials",
            "removing",
            "drive_count",
            "owner",
            "owner_name",
            "permissions_confirmed",
            "created",
            "modified",
        )
        read_only_fields = (
            "owner",
            "permissions_confirmed",
            "tenant_id",
            "username",
            "status",
            "status_message",
            "created",
            "modified",
        )

    def get_adapter_name(self, account: SourceAccount) -> str:
        try:
            return str(registry.get(account.adapter_type).display_name)
        except UnknownAdapter:
            return account.adapter_type

    def get_drive_count(self, account: SourceAccount) -> int:
        return account.drives.count()

    def validate_adapter_type(self, value: str) -> str:
        if self.instance is not None and value != self.instance.adapter_type:
            raise serializers.ValidationError(_("The source type cannot be changed."))
        cls = _adapter_cls(value)
        if self.instance is None and cls.capabilities.interactive_auth:
            raise serializers.ValidationError(
                _("Accounts of this type are connected by signing in."),
            )
        return value

    def create(self, validated_data: dict[str, Any]) -> SourceAccount:
        request = self.context.get("request")
        if request is not None:
            validated_data.setdefault("owner", request.user)
        return super().create(validated_data)


class OwnAccountSerializer(SourceAccountSerializer):
    """An account as its owner sees it without being a sources admin (#179)."""

    class Meta(SourceAccountSerializer.Meta):
        fields = (
            "id",
            "adapter_type",
            "adapter_name",
            "name",
            "kind",
            "username",
            "status",
            "removing",
            "owner",
            "owner_name",
            "permissions_confirmed",
        )
        read_only_fields = fields


class SourcePermissionsSerializer(SetPermissionsMixin, serializers.Serializer):
    """Owner and permissions of an account or drive (#179).

    Same format as upstream's objects: ``owner``, ``permissions`` to read and
    ``set_permissions`` to write.
    """

    owner = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(),
        allow_null=True,
        required=False,
    )
    permissions = SetPermissionsSerializer(read_only=True)
    set_permissions = SetPermissionsSerializer(write_only=True, required=False)
    inherit = serializers.BooleanField(
        required=False,
        help_text="Drives only: use the owner and permissions of the account.",
    )
    confirmed = serializers.BooleanField(
        read_only=True,
        help_text="False: not passed on to documents until saved once.",
    )
    can_change_owner = serializers.BooleanField(read_only=True)
    can_apply = serializers.BooleanField(
        read_only=True,
        help_text="Whether the user may use apply_to_documents.",
    )
    documents = serializers.IntegerField(
        read_only=True,
        help_text="Existing documents apply_to_documents would affect.",
    )
    documents_without_owner = serializers.IntegerField(read_only=True)
    apply_to_documents = serializers.BooleanField(
        write_only=True,
        default=False,
        help_text="Also set missing owners and add permissions on existing documents.",
    )


class ConnectSerializer(serializers.Serializer):
    adapter_type = serializers.CharField()
    kind = serializers.ChoiceField(
        choices=SourceAccount.Kind.choices,
        required=False,
        allow_null=True,
        default=None,
    )
    # Re-authenticate this account instead of connecting a new one.
    account = serializers.PrimaryKeyRelatedField(
        queryset=SourceAccount.objects.filter(removal_requested_at__isnull=True),
        required=False,
        allow_null=True,
        default=None,
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        cls = _adapter_cls(attrs["adapter_type"])
        if not cls.capabilities.interactive_auth:
            raise serializers.ValidationError(
                {"adapter_type": _("This source type has no sign-in.")},
            )
        account = attrs.get("account")
        if account is not None and account.adapter_type != attrs["adapter_type"]:
            raise serializers.ValidationError(
                {"account": _("The account belongs to another source type.")},
            )
        return attrs


class AdminConsentSerializer(serializers.Serializer):
    adapter_type = serializers.CharField()
    tenant = serializers.CharField(max_length=128)

    def validate_adapter_type(self, value: str) -> str:
        if not _adapter_cls(value).capabilities.interactive_auth:
            raise serializers.ValidationError(_("This source type has no sign-in."))
        return value


class AuthorizeUrlSerializer(serializers.Serializer):
    authorize_url = serializers.CharField()


class AvailableDriveSerializer(serializers.Serializer):
    external_id = serializers.CharField()
    name = serializers.CharField()
    kind = serializers.CharField()
    web_url = serializers.CharField(allow_blank=True)
    site_name = serializers.CharField(allow_blank=True)


class FolderEntrySerializer(serializers.Serializer):
    name = serializers.CharField()
    path = serializers.CharField()


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------


class RuleSpecSerializer(serializers.Serializer):
    """A rule as typed by the user (not stored)."""

    kind = serializers.ChoiceField(choices=PathRule.Kind.choices)
    expression = serializers.CharField(max_length=2048, trim_whitespace=True)
    comment = serializers.CharField(
        max_length=512,
        required=False,
        allow_blank=True,
        default="",
    )


def validate_rule_specs(
    drive: SourceDrive,
    specs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize each expression for ``drive``; collect errors per rule."""
    from sources.preview import RuleErrors
    from sources.preview import compile_rules

    try:
        compile_rules(drive, specs)
    except RuleErrors as exc:
        raise serializers.ValidationError(
            {
                "rules": [
                    {"expression": [exc.errors[i]]} if i in exc.errors else {}
                    for i in range(len(specs))
                ],
            },
        ) from exc
    return specs


class PathRuleSerializer(serializers.ModelSerializer):
    """A stored rule. ``expression`` is what the user typed, ``normalized``
    the form used for matching."""

    expression = serializers.CharField(
        source="original",
        max_length=2048,
        trim_whitespace=True,
    )
    normalized = serializers.CharField(source="expression", read_only=True)

    class Meta:
        model = PathRule
        fields = (
            "id",
            "drive",
            "kind",
            "expression",
            "normalized",
            "comment",
            "position",
            "created",
        )
        read_only_fields = ("created",)
        extra_kwargs = {"position": {"required": False}}

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        drive = attrs.get("drive") or getattr(self.instance, "drive", None)
        if (
            self.instance is not None
            and "drive" in attrs
            and attrs["drive"] != self.instance.drive
        ):
            raise serializers.ValidationError(
                {"drive": _("A rule cannot be moved to another source.")},
            )
        original = attrs.get("original")
        if original is not None and drive is not None:
            try:
                attrs["expression"] = services.normalize_expression(drive, original)
            except InvalidRule as exc:
                raise serializers.ValidationError({"expression": [str(exc)]}) from exc
        return attrs

    def create(self, validated_data: dict[str, Any]) -> PathRule:
        return services.add_rule(
            validated_data["drive"],
            kind=validated_data["kind"],
            expression=validated_data["original"],
            comment=validated_data.get("comment", ""),
            position=validated_data.get("position"),
        )


class RulesReplaceSerializer(serializers.Serializer):
    rules = RuleSpecSerializer(many=True)


class PreviewRequestSerializer(serializers.Serializer):
    """Rules to preview; omit ``rules`` to preview the stored rules."""

    rules = RuleSpecSerializer(many=True, required=False, allow_null=True)
    limit = serializers.IntegerField(required=False, min_value=1)


class UnsavedDriveSerializer(serializers.Serializer):
    """Identifies a drive that is not saved yet (add-source dialog)."""

    account = serializers.PrimaryKeyRelatedField(queryset=SourceAccount.objects.all())
    kind = serializers.ChoiceField(
        choices=SourceDrive.Kind.choices,
        default=SourceDrive.Kind.OTHER,
    )
    external_id = serializers.CharField(max_length=1024)
    root_path = serializers.CharField(max_length=1024, default="/")
    case_sensitive = serializers.BooleanField(default=False)

    def validate_root_path(self, value: str) -> str:
        return _normalize_root(value)

    def build(self) -> SourceDrive:
        data = self.validated_data
        return SourceDrive(
            account=data["account"],
            kind=data["kind"],
            external_id=data["external_id"],
            root_path=data["root_path"],
            case_sensitive=data["case_sensitive"],
            name="preview",
            short_name="preview",
        )


class UnsavedPreviewRequestSerializer(UnsavedDriveSerializer, PreviewRequestSerializer):
    pass


class PreviewSampleSerializer(serializers.Serializer):
    path = serializers.CharField()
    rule = serializers.IntegerField(allow_null=True)


class PreviewSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    included = serializers.IntegerField()
    excluded = serializers.IntegerField()
    not_included = serializers.IntegerField()
    truncated = serializers.BooleanField()
    limit = serializers.IntegerField()
    included_samples = serializers.ListField(child=serializers.CharField())
    excluded_samples = PreviewSampleSerializer(many=True)
    rule_counts = serializers.ListField(child=serializers.IntegerField())
    partial = serializers.BooleanField(
        help_text="The first sync is still running; the preview covers only "
        "the files found so far.",
    )


class RuleTestRequestSerializer(serializers.Serializer):
    """Test one path against a saved drive or an unsaved one.

    Give ``drive``, or ``account`` + ``external_id`` (+ ``root_path``) for a
    drive that is not saved yet. Omit ``rules`` to use the stored rules.
    """

    path = serializers.CharField(max_length=4096)
    drive = serializers.PrimaryKeyRelatedField(
        queryset=SourceDrive.objects.select_related("account"),
        required=False,
        allow_null=True,
    )
    account = serializers.PrimaryKeyRelatedField(
        queryset=SourceAccount.objects.all(),
        required=False,
        allow_null=True,
    )
    external_id = serializers.CharField(max_length=1024, required=False)
    root_path = serializers.CharField(max_length=1024, default="/")
    case_sensitive = serializers.BooleanField(required=False, allow_null=True)
    rules = RuleSpecSerializer(many=True, required=False, allow_null=True)

    def validate_root_path(self, value: str) -> str:
        return _normalize_root(value)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs.get("drive") is None:
            if attrs.get("account") is None or not attrs.get("external_id"):
                raise serializers.ValidationError(
                    _("Give a source, or an account and a drive."),
                )
            if attrs.get("rules") is None:
                raise serializers.ValidationError(
                    {"rules": _("Rules are required for an unsaved source.")},
                )
        return attrs

    def build_drive(self) -> SourceDrive:
        data = self.validated_data
        drive = data.get("drive")
        if drive is None:
            drive = SourceDrive(
                account=data["account"],
                external_id=data["external_id"],
                root_path=data["root_path"],
                name="test",
                short_name="test",
            )
        if data.get("case_sensitive") is not None:
            drive.case_sensitive = data["case_sensitive"]
        return drive


class RuleTestResultSerializer(serializers.Serializer):
    path = serializers.CharField()
    included = serializers.BooleanField()
    rule = serializers.IntegerField(allow_null=True)
    kind = serializers.CharField(allow_null=True)
    expression = serializers.CharField(allow_null=True)


# --------------------------------------------------------------------------
# Drives
# --------------------------------------------------------------------------


def _normalize_root(value: str) -> str:
    try:
        return normalize_path(value or "/")
    except ValueError as exc:
        raise serializers.ValidationError(str(exc)) from exc


def unique_short_name(name: str) -> str:
    base = slugify(name)[:56] or "source"
    candidate = base
    n = 2
    while SourceDrive.objects.filter(short_name=candidate).exists():
        candidate = f"{base}-{n}"
        n += 1
    return candidate


class SourceDriveSerializer(serializers.ModelSerializer):
    adapter_type = serializers.CharField(source="account.adapter_type", read_only=True)
    account_name = serializers.CharField(source="account.name", read_only=True)
    sync_state = SyncStateSerializer(read_only=True, allow_null=True, default=None)
    health = serializers.SerializerMethodField()
    rule_count = serializers.SerializerMethodField()
    ignored_count = serializers.SerializerMethodField()
    document_count = serializers.SerializerMethodField()
    short_name = serializers.SlugField(max_length=64, required=False)
    # Only on create: initial rules; omit to copy the defaults.
    rules = RuleSpecSerializer(
        many=True,
        write_only=True,
        required=False,
        allow_null=True,
    )
    sync_task_id = serializers.SerializerMethodField()
    backlog = serializers.SerializerMethodField()
    # Those that apply: the account's, or the drive's own.
    owner = serializers.SerializerMethodField()
    owner_name = serializers.SerializerMethodField()
    permissions_confirmed = serializers.SerializerMethodField()
    mode_needs_sign_in = serializers.SerializerMethodField(
        help_text="The mode takes effect after signing in to the account again.",
    )

    #: Fields that identify the source; changing them would orphan locations.
    IDENTITY_FIELDS = ("account", "external_id", "root_path")
    #: Fields that other objects refer to (``/<short name>/<path>`` in
    #: workflows and storage paths); fixed once the source exists.
    STABLE_FIELDS = ("short_name",)

    class Meta:
        model = SourceDrive
        fields = (
            "id",
            "account",
            "account_name",
            "adapter_type",
            "kind",
            "external_id",
            "root_path",
            "name",
            "short_name",
            "web_url",
            "active",
            "mode",
            "mode_needs_sign_in",
            "trash_folder",
            "priority",
            "case_sensitive",
            "photo_heuristic",
            "created",
            "health",
            "sync_state",
            "rule_count",
            "ignored_count",
            "document_count",
            "rules",
            "sync_task_id",
            "backlog",
            "inherit_permissions",
            "owner",
            "owner_name",
            "permissions_confirmed",
        )
        read_only_fields = ("created", "inherit_permissions")
        extra_kwargs = {
            "trash_folder": {
                "help_text": "Where deleted files go in a source without a "
                "recycle bin. Empty: they are deleted for good. Set to "
                f"{deletion.DEFAULT_TRASH_FOLDER} when the mode allows deleting "
                "for the first time and the field is not given.",
            },
        }

    def get_mode_needs_sign_in(self, drive: SourceDrive) -> bool:
        try:
            return drive.get_adapter().needs_sign_in()
        except UnknownAdapter:
            return False

    def _validate_mode(self, account: SourceAccount, mode: str) -> None:
        """Only modes that the adapter can carry out."""
        current = self.instance.mode if self.instance else SourceDrive.Mode.READ_ONLY
        if mode == current:
            return
        capabilities = registry.get(account.adapter_type).capabilities
        if capabilities.external_mode:
            raise serializers.ValidationError(
                {"mode": _("The mode of this source is set on the PC.")},
            )
        if mode not in capabilities.modes:
            raise serializers.ValidationError(
                {"mode": _("This source does not support the selected mode.")},
            )

    def validate_trash_folder(self, value: str) -> str:
        if not value.strip():
            return ""
        folder = _normalize_root(value.strip())
        if folder == "/":
            raise serializers.ValidationError(
                _("Select a folder below the root of the source."),
            )
        if any(targets.clean_segment(part) != part for part in folder[1:].split("/")):
            raise serializers.ValidationError(
                _("This folder name is not possible in every file system."),
            )
        return folder

    def _validate_trash_folder(
        self,
        account: SourceAccount,
        attrs: dict[str, Any],
    ) -> None:
        drive = self.instance
        folder = attrs.get("trash_folder")
        if folder is None:
            deletes = SourceDrive.Mode.MOVE_RENAME_DELETE
            if attrs.get("mode") != deletes or (
                drive and (drive.trash_folder or drive.mode == deletes)
            ):
                return
            if not _adapter_cls(account.adapter_type).capabilities.trash_folder:
                return
            folder = attrs["trash_folder"] = deletion.DEFAULT_TRASH_FOLDER
        if not folder or (drive and folder == drive.trash_folder):
            return
        if not _adapter_cls(account.adapter_type).capabilities.trash_folder:
            raise serializers.ValidationError(
                {"trash_folder": _("This source does not need a trash folder.")},
            )
        if drive and deletion.has_indexed_files(drive, folder):
            raise serializers.ValidationError(
                {
                    "trash_folder": _(
                        "This folder contains indexed files. Select another one.",
                    ),
                },
            )

    def get_owner(self, drive: SourceDrive) -> int | None:
        return ownership.settings_holder(drive).owner_id

    def get_owner_name(self, drive: SourceDrive) -> str | None:
        owner = ownership.settings_holder(drive).owner
        return owner.get_username() if owner else None

    def get_permissions_confirmed(self, drive: SourceDrive) -> bool:
        return ownership.is_confirmed(drive)

    def get_health(self, drive: SourceDrive) -> str:
        return drive_health(drive)

    @extend_schema_field(BacklogSerializer)
    def get_backlog(self, drive: SourceDrive) -> dict[str, Any]:
        return drive_backlog(drive)

    def get_rule_count(self, drive: SourceDrive) -> int:
        return drive.path_rules.count()

    def get_ignored_count(self, drive: SourceDrive) -> int:
        return drive.ignored_items.count()

    def get_document_count(self, drive: SourceDrive) -> int:
        return (
            drive.locations.filter(status=DocumentLocation.Status.PRESENT)
            .values("document_id")
            .distinct()
            .count()
        )

    def get_sync_task_id(self, drive: SourceDrive) -> str | None:
        return getattr(drive, "_sync_task_id", None)

    def validate_root_path(self, value: str) -> str:
        return _normalize_root(value)

    def validate_name(self, value: str) -> str:
        name = naming.clean_name(value)
        if not name:
            raise serializers.ValidationError(_("This field may not be blank."))
        exclude = self.instance.pk if self.instance is not None else None
        if naming.name_taken(name, exclude_pk=exclude):
            raise serializers.ValidationError(
                _("A source with this name already exists."),
                code="unique",
            )
        return name

    def validate_short_name(self, value: str) -> str:
        if (
            self.instance is None
            and value
            and SourceDrive.objects.filter(short_name=value).exists()
        ):
            raise serializers.ValidationError(
                _("A source with this short name already exists."),
                code="unique",
            )
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if self.instance is not None:
            for name in self.STABLE_FIELDS:
                if name in attrs and attrs[name] != getattr(self.instance, name):
                    raise serializers.ValidationError(
                        {
                            name: _(
                                "This cannot be changed: workflows and storage "
                                "paths refer to it.",
                            ),
                        },
                    )
            for name in self.IDENTITY_FIELDS:
                if name in attrs and attrs[name] != getattr(self.instance, name):
                    raise serializers.ValidationError(
                        {
                            name: _(
                                "This cannot be changed. Remove the source and "
                                "add it again instead.",
                            ),
                        },
                    )
            if attrs.get("rules") is not None:
                raise serializers.ValidationError(
                    {"rules": _("Edit rules through the rules endpoint.")},
                )
            if "mode" in attrs:
                self._validate_mode(self.instance.account, attrs["mode"])
            self._validate_trash_folder(self.instance.account, attrs)
            return attrs
        account = attrs["account"]
        if account.removing:
            raise serializers.ValidationError(
                {"account": _("The account is being removed.")},
            )
        try:
            registry.get(account.adapter_type)
        except UnknownAdapter:
            raise serializers.ValidationError(
                {"account": _("No adapter is installed for this account.")},
            ) from None
        if "mode" in attrs:
            self._validate_mode(account, attrs["mode"])
        self._validate_trash_folder(account, attrs)
        root = attrs.get("root_path", "/")
        if SourceDrive.objects.filter(
            account=account,
            external_id=attrs["external_id"],
            root_path=root,
        ).exists():
            raise serializers.ValidationError(
                _("This folder is already a source."),
            )
        if attrs.get("rules") is not None:
            unsaved = SourceDrive(
                account=account,
                external_id=attrs["external_id"],
                root_path=root,
                case_sensitive=attrs.get("case_sensitive", False),
            )
            validate_rule_specs(unsaved, attrs["rules"])
        return attrs

    def create(self, validated_data: dict[str, Any]) -> SourceDrive:
        rules = validated_data.pop("rules", None)
        if not validated_data.get("short_name"):
            validated_data["short_name"] = unique_short_name(validated_data["name"])
        account = validated_data.pop("account")
        with transaction.atomic():
            drive = services.create_drive(account, rules=rules, **validated_data)
            drive._sync_task_id = services.queue_sync(drive)
        return drive


class OwnDriveSerializer(SourceDriveSerializer):
    """A drive as its owner sees it without being a sources admin (#179)."""

    account_name = serializers.SerializerMethodField(
        help_text="Empty if the account belongs to somebody else.",
    )

    class Meta(SourceDriveSerializer.Meta):
        fields = (
            "id",
            "account",
            "account_name",
            "adapter_type",
            "kind",
            "name",
            "short_name",
            "active",
            "mode",
            "health",
            "inherit_permissions",
            "owner",
            "owner_name",
            "permissions_confirmed",
        )
        read_only_fields = fields

    def get_account_name(self, drive: SourceDrive) -> str:
        request = self.context.get("request")
        user = getattr(request, "user", None)
        return drive.account.name if user and drive.account.owner == user else ""


# --------------------------------------------------------------------------
# Ignored files
# --------------------------------------------------------------------------


class ProblemSerializer(serializers.ModelSerializer):
    """A file that could not be indexed (#175)."""

    cause = serializers.CharField(
        read_only=True,
        help_text="Derived from last_error: " + ", ".join(problems.Cause.values),
    )
    ignorable = serializers.SerializerMethodField(
        help_text="False for a new version of a file that is already indexed.",
    )

    class Meta:
        model = PendingItem
        fields = (
            "id",
            "path",
            "cause",
            "last_error",
            "attempts",
            "finished_at",
            "ignorable",
        )
        read_only_fields = fields

    def get_ignorable(self, item: PendingItem) -> bool:
        return item.kind == PendingItem.Kind.NEW


class ProblemGroupSerializer(serializers.Serializer):
    cause = serializers.CharField()
    count = serializers.IntegerField()
    ignorable = serializers.IntegerField(
        help_text="How many of them can be ignored.",
    )


class ProblemSelectionSerializer(serializers.Serializer):
    """Which failed files an action applies to: ``ids`` or ``cause``."""

    ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        allow_empty=False,
        max_length=500,
    )
    cause = serializers.CharField(required=False)

    def validate_cause(self, value: str) -> str:
        if value not in problems.Cause.values:
            raise serializers.ValidationError(_("Unknown cause."))
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if ("ids" in attrs) == ("cause" in attrs):
            raise serializers.ValidationError(_("Give either ids or cause."))
        return attrs


class IgnoredItemSerializer(serializers.ModelSerializer):
    drive_name = serializers.CharField(source="drive.name", read_only=True)

    class Meta:
        model = IgnoredItem
        fields = (
            "id",
            "drive",
            "drive_name",
            "external_id",
            "path",
            "reason",
            "created",
        )
        read_only_fields = ("created",)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if self.instance is not None:
            for name in ("drive", "external_id"):
                if name in attrs and attrs[name] != getattr(self.instance, name):
                    raise serializers.ValidationError(
                        {name: _("This cannot be changed.")},
                    )
        if "path" in attrs:
            try:
                attrs["path"] = normalize_path(attrs["path"])
            except ValueError as exc:
                raise serializers.ValidationError({"path": [str(exc)]}) from exc
        return attrs


# --------------------------------------------------------------------------
# Document locations
# --------------------------------------------------------------------------


class DocumentLocationSerializer(serializers.ModelSerializer):
    drive_name = serializers.CharField(source="drive.name", read_only=True)
    drive_short_name = serializers.CharField(source="drive.short_name", read_only=True)
    drive_active = serializers.BooleanField(source="drive.active", read_only=True)
    account_name = serializers.CharField(source="drive.account.name", read_only=True)
    adapter_type = serializers.CharField(
        source="drive.account.adapter_type",
        read_only=True,
    )
    web_url = serializers.SerializerMethodField()
    preferred = serializers.SerializerMethodField()

    class Meta:
        model = DocumentLocation
        fields = (
            "id",
            "drive",
            "drive_name",
            "drive_short_name",
            "drive_active",
            "account_name",
            "adapter_type",
            "external_id",
            "path",
            "file_name",
            "status",
            "size",
            "modified",
            "last_seen",
            "web_url",
            "preferred",
        )
        read_only_fields = fields

    def get_web_url(self, location: DocumentLocation) -> str | None:
        try:
            adapter = location.drive.get_adapter()
        except UnknownAdapter:
            return None
        try:
            return adapter.web_url(location.as_item()) or None
        except Exception:
            return None

    def get_preferred(self, location: DocumentLocation) -> bool:
        return location.pk == self.context.get("preferred_id")


class FileOperationStateSerializer(serializers.Serializer):
    """What happens to the file of a document (see ``sources.fileops``)."""

    status = serializers.ChoiceField(choices=FileOperation.Status.choices)
    kind = serializers.ChoiceField(choices=FileOperation.Kind.choices)
    cause = serializers.ChoiceField(choices=FileOperation.Cause.choices)
    target = serializers.CharField(
        allow_null=True,
        help_text="/<drive short name>/<path>, or the path in the storage of "
        "Paperless with the kind store: preview while waiting, the real path "
        "afterwards.",
    )
    drive = serializers.IntegerField(allow_null=True)
    drive_name = serializers.CharField(allow_null=True)
    error = serializers.CharField(
        allow_blank=True,
        help_text="With the status refused: why only the document was changed.",
    )
    attempts = serializers.IntegerField()
    finished_at = serializers.DateTimeField(allow_null=True)
    can_retry = serializers.BooleanField()


class FileChangeSerializer(serializers.Serializer):
    """A planned change of a file that an admin can confirm or reject."""

    document = serializers.IntegerField(source="document_id")
    title = serializers.CharField(source="document.title")
    kind = serializers.ChoiceField(choices=FileOperation.Kind.choices)
    cause = serializers.ChoiceField(choices=FileOperation.Cause.choices)
    status = serializers.ChoiceField(
        choices=FileOperation.Status.choices,
        help_text="confirm: waits for the decision. collected: found while the "
        "source is being indexed; decided when that is done.",
    )
    drive = serializers.IntegerField(source="drive_id", allow_null=True)
    drive_name = serializers.CharField(source="drive.name", allow_null=True)
    old_drive_name = serializers.CharField(
        source="old_drive.name",
        allow_null=True,
        default=None,
        help_text="The source the file is in now; null for an upload.",
    )
    old_path = serializers.CharField(
        allow_blank=True,
        help_text="Empty for an upload.",
    )
    new_path = serializers.SerializerMethodField()
    identical_file = serializers.SerializerMethodField(
        help_text="The target folder already has the same file here: only that "
        "one is kept, and the documents are merged.",
    )

    def get_new_path(self, operation: FileOperation) -> str:
        return posixpath.join(operation.folder or "/", operation.file_name)

    def get_identical_file(self, operation: FileOperation) -> str | None:
        return self.context.get("twins", {}).get(operation.document_id)


class DeletedFileStateSerializer(serializers.Serializer):
    """Where the file of a document went that was deleted, or is coming back."""

    status = serializers.ChoiceField(choices=DeletedFile.Status.choices)
    place = serializers.ChoiceField(choices=DeletedFile.Place.choices)
    path = serializers.CharField(help_text="Where it was in the source.")
    error = serializers.CharField(allow_blank=True)
    can_retry = serializers.BooleanField()


class FileDeletionSerializer(serializers.ModelSerializer):
    """The file of a deleted document that waits for an admin."""

    document = serializers.IntegerField(source="document_id")
    drive_name = serializers.CharField(source="drive.name")
    removes_to = serializers.SerializerMethodField(
        help_text="Where the file goes when it is deleted.",
    )

    class Meta:
        model = DeletedFile
        fields = (
            "document",
            "title",
            "drive",
            "drive_name",
            "path",
            "status",
            "place",
            "wanted",
            "removes_to",
            "error",
            "created",
        )
        read_only_fields = fields

    @extend_schema_field(
        serializers.ChoiceField(choices=deletion.OUTCOMES),
    )
    def get_removes_to(self, row: DeletedFile) -> str:
        return deletion.outcome(row.drive)


class FileDeletionSummarySerializer(serializers.Serializer):
    waiting = serializers.IntegerField(help_text="Files waiting for a decision.")
    failed = serializers.IntegerField(
        help_text="Files that could not be deleted or restored.",
    )
    limit = serializers.IntegerField(
        help_text="PAPERLESS_SOURCES_CONFIRM_FILE_CHANGES_ABOVE",
    )


class FileChangeSummarySerializer(serializers.Serializer):
    waiting = serializers.IntegerField(help_text="Files waiting for a decision.")
    collected = serializers.IntegerField(
        help_text="Files found while sources are being indexed.",
    )
    merges = serializers.IntegerField(
        help_text="Of both, files that have an identical one at the target.",
    )
    limit = serializers.IntegerField(
        help_text="PAPERLESS_SOURCES_CONFIRM_FILE_CHANGES_ABOVE",
    )


class PlannedMoveSerializer(serializers.Serializer):
    """A file that "Move to storage path" would move (#195)."""

    document = serializers.IntegerField(source="document.pk")
    title = serializers.CharField(source="document.title")
    kind = serializers.ChoiceField(choices=FileOperation.Kind.choices)
    drive_name = serializers.SerializerMethodField(
        help_text="The source it goes to; null for the storage of Paperless.",
    )
    old_drive_name = serializers.CharField(allow_null=True)
    old_path = serializers.CharField(allow_blank=True)
    new_path = serializers.CharField(source="target.path")
    waiting = serializers.BooleanField(
        help_text="Has an inbox tag, moves when that is removed.",
    )
    identical_file = serializers.CharField(allow_null=True)

    def get_drive_name(self, move: sorting.Move) -> str | None:
        return None if move.target.to_paperless else move.target.drive.name


class UnmovableFileSerializer(serializers.Serializer):
    document = serializers.IntegerField(source="document.pk")
    title = serializers.CharField(source="document.title")
    path = serializers.CharField(allow_blank=True)
    reason = serializers.CharField()


class StorageMovePlanSerializer(serializers.Serializer):
    moves = PlannedMoveSerializer(many=True)
    refused = UnmovableFileSerializer(many=True)
    in_place = serializers.IntegerField(
        help_text="Files that are where their storage path wants them already.",
    )
    needs_confirmation = serializers.BooleanField(
        help_text="More files than the limit for large changes: an admin has to "
        "confirm them.",
    )


class StorageMoveResultSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="Files that are going to be moved.")
    needs_confirmation = serializers.BooleanField()


class FilenameDateSerializer(serializers.Serializer):
    """A creation date that would be taken from the file name (#212)."""

    document = serializers.IntegerField(source="document.pk")
    title = serializers.CharField(source="document.title")
    file_name = serializers.CharField()
    old_date = serializers.DateField()
    new_date = serializers.DateField()
    changed_later = serializers.BooleanField(
        help_text="The date was changed after the document was added. Such a "
        "date is only replaced with include_changed.",
    )
    new_path = serializers.CharField(
        allow_null=True,
        help_text="Where the file in a source is renamed or moved to because of "
        "the new date; null if it stays.",
    )


class FilenameDatesPlanSerializer(serializers.Serializer):
    changes = FilenameDateSerializer(many=True)
    not_permitted = serializers.IntegerField(
        help_text="Documents with another date that the user may not change.",
    )
    correct = serializers.IntegerField(
        help_text="Documents that have the date of their file name already.",
    )
    without_date = serializers.IntegerField(
        help_text="Documents whose file name does not start with a valid date.",
    )
    history_known = serializers.SerializerMethodField(
        help_text="false: the audit log is off, so changed_later is always false.",
    )
    starts_workflows = serializers.SerializerMethodField(
        help_text='There are "Document Updated" workflows.',
    )
    limit = serializers.SerializerMethodField(
        help_text="PAPERLESS_SOURCES_CONFIRM_FILE_CHANGES_ABOVE",
    )

    def get_history_known(self, plan: filename_dates.Plan) -> bool:
        return filename_dates.history_known()

    def get_starts_workflows(self, plan: filename_dates.Plan) -> bool:
        return filename_dates.starts_workflows()

    def get_limit(self, plan: filename_dates.Plan) -> int:
        return conf.confirm_file_changes_above()


class FilenameDatesRequestSerializer(DocumentSelectionSerializer):
    include_changed = serializers.BooleanField(
        default=False,
        help_text="Also replace dates that were changed after the document was added.",
    )


class FilenameDatesResultSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="Documents with a new date.")


class IgnoreFilesPlanSerializer(serializers.Serializer):
    documents = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="Documents that go to the trash; their files are ignored.",
    )
    not_in_source = serializers.IntegerField(
        help_text="Documents without a file in a source: they are left out.",
    )
    busy = serializers.IntegerField(
        help_text="Documents whose file is being moved or read right now: "
        "they are left out.",
    )
    not_permitted = serializers.IntegerField(
        help_text="Documents that the user may not delete: they are left out.",
    )
    trash_days = serializers.SerializerMethodField(
        help_text="Days until the trash is emptied (PAPERLESS_EMPTY_TRASH_DELAY).",
    )

    def get_trash_days(self, plan: ignoring.Plan) -> int:
        return settings.EMPTY_TRASH_DELAY


class IgnoreFilesResultSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="Documents whose files are ignored.")


class PhotoSearchSerializer(serializers.Serializer):
    running = serializers.BooleanField()
    checked = serializers.IntegerField(help_text="Images read by this search.")
    remaining = serializers.IntegerField(help_text="Images still to be read.")
    failed = serializers.IntegerField(help_text="Images that could not be read.")
    waiting = serializers.ListField(
        child=serializers.CharField(),
        help_text="Names of the sources that can't be reached right now.",
    )
    started_at = serializers.DateTimeField(allow_null=True)
    finished_at = serializers.DateTimeField(allow_null=True)
    found = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Number of suggested images by group: photo, text and other.",
    )


class FoundPhotoSerializer(serializers.Serializer):
    document = serializers.IntegerField(source="document_id")
    title = serializers.CharField(source="document.title")
    drive_name = serializers.CharField(source="drive.name")
    path = serializers.CharField()
    words = serializers.IntegerField(source="photo_check.words")


class FoundPhotosQuerySerializer(serializers.Serializer):
    group = serializers.CharField(
        default=photo_search.Group.PHOTO.value,
        help_text="photo: taken with a camera, without text; text: with text; "
        "other: without camera data and without text.",
    )

    def validate_group(self, group: str) -> str:
        if group not in photo_search.Group.values:
            raise serializers.ValidationError(_("Unknown group."))
        return group


class FoundPhotosSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="All images of the group.")
    results = FoundPhotoSerializer(
        many=True,
        help_text="The first 5000 of them.",
    )


class PhotoDecisionSerializer(serializers.Serializer):
    """Documents of suggested images; others are left alone."""

    ignore = serializers.ListField(
        child=serializers.IntegerField(),
        default=list,
        max_length=sorting.MAX_DOCUMENTS,
        help_text="Their files are ignored, the documents go to the trash.",
    )
    keep = serializers.ListField(
        child=serializers.IntegerField(),
        default=list,
        max_length=sorting.MAX_DOCUMENTS,
        help_text="Never suggested again.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if set(attrs["ignore"]) & set(attrs["keep"]):
            msg = _("A document can't be ignored and kept.")
            raise serializers.ValidationError(msg)
        return attrs


class PhotoDecisionResultSerializer(serializers.Serializer):
    ignored = serializers.IntegerField()
    kept = serializers.IntegerField()


class FileChangeDecisionSerializer(serializers.Serializer):
    """Either single documents or everything that is waiting."""

    documents = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        allow_empty=False,
    )
    all = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if bool(attrs.get("documents")) == attrs["all"]:
            msg = _("Select either documents or all.")
            raise serializers.ValidationError(msg)
        return attrs


class FileChangeDecisionResultSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="Files that were decided on.")


class DocumentSourcesSerializer(serializers.Serializer):
    document = serializers.IntegerField()
    external = serializers.BooleanField()
    indexed = serializers.BooleanField(
        help_text="The original lives only in a source (no stored file); "
        "file operations are blocked.",
    )
    blocked_operations = serializers.ListField(
        child=serializers.CharField(),
        help_text="bulk_edit methods rejected for this document.",
    )
    locations = DocumentLocationSerializer(many=True)
    file_operation = FileOperationStateSerializer(
        allow_null=True,
        help_text="Upload, move or rename of the file; null if nothing is "
        "planned and nothing happened yet.",
    )
    deleted_file = DeletedFileStateSerializer(
        allow_null=True,
        help_text="After the document was restored from the trash: its file, if "
        "it is not back.",
    )
    on_delete = serializers.ChoiceField(
        choices=deletion.OUTCOMES,
        help_text="What deleting the document does with its file.",
    )


class StoragePathTargetSerializer(serializers.Serializer):
    """Where the files of a storage path go (#187)."""

    id = serializers.IntegerField(source="pk", read_only=True)
    name = serializers.CharField(read_only=True)
    path = serializers.CharField(required=False)
    location = serializers.ChoiceField(
        choices=StoragePathTarget.Location.choices,
        required=False,
    )
    drive = serializers.PrimaryKeyRelatedField(
        queryset=SourceDrive.objects.all(),
        required=False,
        allow_null=True,
        help_text="Only with the location source; null if it was removed.",
    )
    drive_name = serializers.CharField(read_only=True)
    source_removed = serializers.BooleanField(read_only=True)
    review = serializers.ChoiceField(
        choices=StoragePathTarget.Review.choices,
        read_only=True,
        help_text="Paths that started with a short name before the update. "
        "Any PATCH settles it.",
    )
    original_path = serializers.CharField(read_only=True)
    suggested_drive = serializers.IntegerField(read_only=True, allow_null=True)
    suggested_path = serializers.CharField(read_only=True)
    rule = StoragePathRuleSerializer(
        required=False,
        help_text="When it is assigned automatically (#214).",
    )
    unreachable = serializers.BooleanField(
        read_only=True,
        help_text="The rule is below one that matches every document.",
    )

    def to_representation(self, storage_path: StoragePath) -> dict[str, Any]:
        target = storage_paths.target_of(storage_path) or StoragePathTarget(
            storage_path=storage_path,
        )
        user = self.context["request"].user
        drive = target.drive
        suggestion = (
            storage_paths.suggestion(target)
            if ownership.is_sources_admin(user)
            else None
        )
        return {
            "id": storage_path.pk,
            "name": storage_path.name,
            "path": storage_path.path,
            "location": target.location,
            "drive": drive.pk if drive else None,
            "drive_name": drive.name if drive else target.removed_drive_name,
            "source_removed": target.source_removed,
            "review": target.review,
            "original_path": target.original_path,
            "suggested_drive": suggestion[0].pk if suggestion else None,
            "suggested_path": suggestion[1] if suggestion else "",
            "rule": StoragePathRuleSerializer(storage_rules.rule_of(storage_path)).data,
            "unreachable": storage_path.pk in self._unreachable,
        }

    @functools.cached_property
    def _unreachable(self) -> set[int]:
        return storage_rules.unreachable()

    def validate_path(self, value: str) -> str:
        # upstream's rules for templates
        return StoragePathSerializer(context=self.context).validate_path(value)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        source = StoragePathTarget.Location.SOURCE
        if attrs.get("drive") is not None and attrs.get("location") != source:
            raise serializers.ValidationError(
                {"drive": _("Only with a source as storage location.")},
            )
        if attrs.get("location") == source:
            drive = attrs.get("drive")
            user = self.context["request"].user
            if drive is None or not ownership.may_select(user, drive):
                raise serializers.ValidationError(
                    {"drive": _("Select a source.")},
                )
        return attrs


class StorageLocationOptionSerializer(serializers.Serializer):
    """A source that the user may select as storage location."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    mode = serializers.ChoiceField(choices=SourceDrive.Mode.choices)


class StoragePathTargetsSerializer(serializers.Serializer):
    storage_paths = StoragePathTargetSerializer(many=True)
    drives = StorageLocationOptionSerializer(many=True)


class IndexedDocumentsRequestSerializer(serializers.Serializer):
    documents = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        max_length=10000,
        allow_empty=True,
    )


class IndexedDocumentsSerializer(serializers.Serializer):
    indexed = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="The requested documents whose original lives only in a "
        "source; file operations are rejected for them.",
    )
    blocked_operations = serializers.ListField(child=serializers.CharField())
    deleted_with_file = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="The documents whose file in the source is deleted together "
        "with them.",
    )
    deleted_for_good = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="Of these, the ones whose file does not go to a recycle bin "
        "or trash folder.",
    )
    sources_delete_files = serializers.BooleanField(
        help_text="Whether any source deletes files together with their documents.",
    )
    can_move_files = serializers.BooleanField(
        help_text='Whether "Move to storage path" can have any effect.',
    )
    can_ignore_files = serializers.BooleanField(
        help_text="Whether there are sources with files that could be ignored.",
    )
