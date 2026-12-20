from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import PhotoCheckExemption
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import SyncState


class SourceDriveInline(admin.TabularInline):
    model = SourceDrive
    extra = 0
    fields = (
        "name",
        "short_name",
        "kind",
        "external_id",
        "root_path",
        "active",
        "priority",
    )


@admin.register(SourceAccount)
class SourceAccountAdmin(admin.ModelAdmin):
    list_display = ("name", "adapter_type", "kind", "username", "status", "owner")
    list_filter = ("adapter_type", "kind", "status")
    search_fields = ("name", "username", "tenant_id")
    # Credentials are never shown, only whether they are set.
    exclude = ("encrypted_credentials",)
    readonly_fields = ("credentials_set", "created", "modified")
    inlines = (SourceDriveInline,)

    @admin.display(boolean=True, description=_("credentials set"))
    def credentials_set(self, obj: SourceAccount) -> bool:
        return obj.has_credentials


class PathRuleInline(admin.TabularInline):
    model = PathRule
    extra = 0
    fields = ("position", "kind", "original", "expression", "comment")
    readonly_fields = ("expression",)


@admin.register(SourceDrive)
class SourceDriveAdmin(admin.ModelAdmin):
    list_display = ("name", "short_name", "kind", "account", "active", "priority")
    list_filter = ("kind", "active", "photo_heuristic")
    search_fields = ("name", "short_name", "external_id")
    inlines = (PathRuleInline,)


@admin.register(SyncState)
class SyncStateAdmin(admin.ModelAdmin):
    list_display = ("drive", "last_run", "last_success", "items_total")
    readonly_fields = ("cursor",)


@admin.register(DocumentLocation)
class DocumentLocationAdmin(admin.ModelAdmin):
    list_display = ("document", "drive", "path", "status", "last_seen")
    list_filter = ("status", "drive")
    search_fields = ("path", "external_id", "sha256")
    raw_id_fields = ("document",)


@admin.register(IgnoredItem)
class IgnoredItemAdmin(admin.ModelAdmin):
    list_display = ("drive", "path", "reason", "created")
    list_filter = ("reason", "drive")
    search_fields = ("path", "external_id")


@admin.register(PhotoCheckExemption)
class PhotoCheckExemptionAdmin(admin.ModelAdmin):
    list_display = ("drive", "external_id", "created")
    list_filter = ("drive",)
    search_fields = ("external_id",)
