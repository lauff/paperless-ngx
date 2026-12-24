"""Serializers of ``/api/sources/agent/``."""

from __future__ import annotations

from typing import Any

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from sources.models import SourceDrive
from sources.serialisers import RuleSpecSerializer
from sources_windows_agent import presence
from sources_windows_agent import services
from sources_windows_agent.models import AgentDevice
from sources_windows_agent.models import AgentShare


class PairingCodeSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    #: Display form ``ABCD-EFGH``; only in the answer that creates the code.
    code = serializers.CharField(read_only=True, required=False)
    #: ``https://<paperless>/#pair=ABCD-EFGH`` for copy and paste into the agent.
    pair_url = serializers.CharField(read_only=True, required=False)
    expires = serializers.DateTimeField(read_only=True)
    used = serializers.DateTimeField(read_only=True, allow_null=True)
    device = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        source="device_id",
    )


class PairRequestSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=32)
    device_id = serializers.RegexField(r"^[A-Za-z0-9._:-]{1,128}$")
    device_name = serializers.CharField(max_length=256)
    agent_version = serializers.CharField(
        max_length=64,
        required=False,
        allow_blank=True,
        default="",
    )


class PairResponseSerializer(serializers.Serializer):
    device_token = serializers.CharField()
    device = serializers.IntegerField()
    ws_url = serializers.CharField()


class AgentShareSerializer(serializers.ModelSerializer):
    drive_name = serializers.CharField(
        source="drive.name",
        read_only=True,
        default=None,
    )
    mode = serializers.SerializerMethodField(
        help_text="Mode of the source, or the one it gets when it is enabled.",
    )
    drive_active = serializers.BooleanField(
        source="drive.active",
        read_only=True,
        default=None,
    )

    class Meta:
        model = AgentShare
        fields = (
            "id",
            "device",
            "share_id",
            "name",
            "native_root",
            "file_system",
            "uploads_allowed",
            "recycle_bin",
            "mode",
            "state",
            "present",
            "drive",
            "drive_name",
            "drive_active",
            "first_seen",
            "last_reported",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.ChoiceField(choices=SourceDrive.Mode.choices))
    def get_mode(self, share: AgentShare) -> str:
        return share.drive.mode if share.drive else services.reported_mode(share)


class AgentDeviceSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source="account.name", max_length=256)
    account = serializers.IntegerField(source="account_id", read_only=True)
    owner = serializers.IntegerField(
        source="account.owner_id",
        read_only=True,
        allow_null=True,
    )
    owner_name = serializers.CharField(
        source="account.owner.username",
        read_only=True,
        allow_null=True,
        default=None,
    )
    permissions_confirmed = serializers.BooleanField(
        source="account.permissions_confirmed",
        read_only=True,
    )
    removing = serializers.BooleanField(source="account.removing", read_only=True)
    status = serializers.SerializerMethodField()
    online = serializers.SerializerMethodField()
    paused = serializers.SerializerMethodField()
    revoked = serializers.DateTimeField(read_only=True)
    shares = AgentShareSerializer(many=True, read_only=True)

    class Meta:
        model = AgentDevice
        fields = (
            "id",
            "account",
            "owner",
            "owner_name",
            "permissions_confirmed",
            "name",
            "device_id",
            "hostname",
            "os",
            "agent_version",
            "protocol_version",
            "trash_folder",
            "update_required",
            "removing",
            "status",
            "online",
            "paused",
            "last_seen",
            "connected_since",
            "stats",
            "revoked",
            "created",
            "shares",
        )
        read_only_fields = tuple(f for f in fields if f != "name")

    def get_online(self, device: AgentDevice) -> bool:
        return not device.is_revoked and presence.is_online(device.pk)

    def get_paused(self, device: AgentDevice) -> bool:
        return self.get_online(device) and presence.is_paused(device.pk)

    def get_status(self, device: AgentDevice) -> str:
        """One word for the UI: revoked, update_required, paused, online, offline."""
        if device.is_revoked:
            return "revoked"
        if device.update_required:
            return "update_required"
        if self.get_paused(device):
            return "paused"
        return "online" if self.get_online(device) else "offline"

    def update(
        self,
        instance: AgentDevice,
        validated_data: dict[str, Any],
    ) -> AgentDevice:
        account_data = validated_data.pop("account", {})
        if "name" in account_data:
            instance.account.name = account_data["name"]
            instance.account.save(update_fields=["name", "modified"])
        return instance


class EnableShareSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=256, required=False)
    short_name = serializers.SlugField(max_length=64, required=False)
    #: Initial path rules of a new drive; omit to copy the defaults.
    rules = RuleSpecSerializer(many=True, required=False, allow_null=True)

    def validate_name(self, value: str) -> str:
        from sources import naming

        name = naming.clean_name(value)
        if not name:
            raise serializers.ValidationError(_("This field may not be blank."))
        share = self.context.get("share")
        drive_id = getattr(share, "drive_id", None)
        if naming.name_taken(name, exclude_pk=drive_id):
            raise serializers.ValidationError(
                _("A source with this name already exists."),
                code="unique",
            )
        return name

    def validate_short_name(self, value: str) -> str:
        from sources.models import SourceDrive

        if SourceDrive.objects.filter(short_name=value).exists():
            raise serializers.ValidationError(_("This short name is already in use."))
        return value
