from django.contrib import admin
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from sources.models import DeletedFile
from sources.models import DocumentLocation
from sources.models import FileOperation
from sources.models import IgnoredItem
from sources.models import PathRule
from sources.models import PendingItem
from sources.models import PhotoCheckExemption
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources.models import StoragePathAssignment
from sources.models import StoragePathRule
from sources.models import StoragePathTarget
from sources.models import SyncState
from sources.models import WorkflowTriggerSourceFilter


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
    list_display = ("name", "short_name", "kind", "account", "active", "mode")
    list_filter = ("kind", "active", "mode", "photo_heuristic")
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


@admin.register(StoragePathTarget)
class StoragePathTargetAdmin(admin.ModelAdmin):
    list_display = ("storage_path", "location", "drive", "review")
    list_filter = ("location", "review")


@admin.register(StoragePathRule)
class StoragePathRuleAdmin(admin.ModelAdmin):
    """Read-only: the matching fields of the storage path are derived from it."""

    list_display = ("storage_path", "enabled", "position", "assignment")
    list_filter = ("enabled", "assignment")

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False


@admin.register(StoragePathAssignment)
class StoragePathAssignmentAdmin(admin.ModelAdmin):
    list_display = ("document", "automatic", "storage_path", "assigned_by")
    list_filter = ("automatic", "assigned_by")
    raw_id_fields = ("document",)


@admin.register(WorkflowTriggerSourceFilter)
class WorkflowTriggerSourceFilterAdmin(admin.ModelAdmin):
    list_display = ("trigger", "only_drives", "path")
    list_filter = ("drives",)


@admin.register(FileOperation)
class FileOperationAdmin(admin.ModelAdmin):
    """Read-only: driven by the documents and the file operation tasks."""

    list_display = (
        "document",
        "kind",
        "status",
        "drive",
        "folder",
        "file_name",
        "attempts",
    )
    list_filter = ("status", "kind", "cause", "drive")
    readonly_fields = tuple(
        f.name for f in FileOperation._meta.get_fields() if f.concrete
    )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False


@admin.register(DeletedFile)
class DeletedFileAdmin(admin.ModelAdmin):
    """Read-only: driven by the documents and their trash."""

    list_display = ("document_id", "title", "wanted", "place", "status", "drive")
    list_filter = ("status", "place", "wanted", "drive")
    readonly_fields = tuple(
        f.name for f in DeletedFile._meta.get_fields() if f.concrete
    )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False


@admin.register(PendingItem)
class PendingItemAdmin(admin.ModelAdmin):
    list_display = ("drive", "path", "kind", "status", "priority", "attempts")
    list_filter = ("status", "kind", "drive")
    search_fields = ("path", "key", "last_error")
    readonly_fields = (
        "spec",
        "token",
        "created",
        "claimed_at",
        "first_claimed_at",
        "started_at",
        "worker",
        "interruptions",
        "finished_at",
    )
    actions = ("retry",)

    @admin.action(description=_("Queue again"))
    def retry(self, request, queryset) -> None:
        from sources import backlog

        queryset.exclude(status=PendingItem.Status.PROCESSING).update(
            status=PendingItem.Status.PENDING,
            attempts=0,
            token=backlog.new_token(),
            created=timezone.now(),  # queued since
            finished_at=None,
        )
