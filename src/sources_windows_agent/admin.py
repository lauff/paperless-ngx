from django.contrib import admin

from sources_windows_agent.models import AgentDevice
from sources_windows_agent.models import AgentShare
from sources_windows_agent.models import PairingCode


class AgentShareInline(admin.TabularInline):
    model = AgentShare
    extra = 0
    fields = (
        "name",
        "share_id",
        "native_root",
        "mode",
        "uploads_allowed",
        "recycle_bin",
        "state",
        "present",
        "drive",
    )
    readonly_fields = (
        "share_id",
        "native_root",
        "mode",
        "uploads_allowed",
        "recycle_bin",
        "present",
        "drive",
    )


@admin.register(AgentDevice)
class AgentDeviceAdmin(admin.ModelAdmin):
    list_display = (
        "__str__",
        "hostname",
        "agent_version",
        "online",
        "last_seen",
        "revoked",
    )
    search_fields = ("device_id", "hostname", "account__name")
    # Token hashes are never shown.
    exclude = ("token_hash", "previous_token_hash")
    readonly_fields = (
        "device_id",
        "online",
        "paused",
        "last_seen",
        "connected_since",
        "token_created",
        "previous_token_valid_until",
        "revoked",
        "created",
    )
    inlines = (AgentShareInline,)


@admin.register(PairingCode)
class PairingCodeAdmin(admin.ModelAdmin):
    list_display = ("pk", "created_by", "created", "expires", "used", "device")
    readonly_fields = ("created_by", "created", "expires", "used", "device")
    exclude = ("code_hash",)

    def has_add_permission(self, request) -> bool:
        return False
