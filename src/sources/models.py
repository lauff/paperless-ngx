"""Models of the sources app.

* :class:`SourceAccount` - a connected account of one adapter type
  (a Microsoft account, a local machine ...), with encrypted credentials.
* :class:`SourceDrive` - one indexed drive of an account (a OneDrive, a
  SharePoint library, a local folder).
* :class:`SyncState` - where the last sync of a drive stopped.
* :class:`DocumentLocation` - the file in a source a paperless document
  stands for. Every file is a document of its own.
* :class:`PathRule` / :class:`IgnoredItem` - which files of a drive are
  indexed.
* :class:`FileOperation` - what happens to the file of a document in a source.
* :class:`PendingItem` - files waiting to be downloaded and consumed.
* :class:`SplitProgress` - progress of splitting documents with several files.

All tables live in this app, so upstream migrations stay conflict-free. No
model here ever touches the files it describes.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django_softdelete.models import SoftDeleteModel

from sources import crypto


class SourceAccount(models.Model):
    class Kind(models.TextChoices):
        PERSONAL = "personal", _("Personal")
        BUSINESS = "business", _("Business")
        OTHER = "other", _("Other")

    class Status(models.TextChoices):
        OK = "ok", _("OK")
        REAUTH_REQUIRED = "reauth_required", _("Sign-in required")
        ERROR = "error", _("Error")

    adapter_type = models.CharField(_("adapter type"), max_length=64, db_index=True)
    name = models.CharField(_("name"), max_length=256)
    kind = models.CharField(
        _("account kind"),
        max_length=16,
        choices=Kind.choices,
        default=Kind.OTHER,
    )
    tenant_id = models.CharField(_("tenant"), max_length=128, blank=True)
    username = models.CharField(_("user name"), max_length=256, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        blank=True,
        null=True,
        default=None,
        on_delete=models.SET_NULL,
        related_name="source_accounts",
        verbose_name=_("owner"),
    )
    # Owner and permissions are passed on to documents (sources.ownership).
    # Off for accounts connected before #179, until somebody confirms them.
    permissions_confirmed = models.BooleanField(
        _("pass permissions on to documents"),
        default=True,
    )
    status = models.CharField(
        _("status"),
        max_length=32,
        choices=Status.choices,
        default=Status.OK,
    )
    status_message = models.TextField(_("status message"), blank=True)
    # Fernet token, see sources.crypto. Never exposed in plain text.
    encrypted_credentials = models.TextField(blank=True, editable=False)
    created = models.DateTimeField(_("created"), auto_now_add=True)
    modified = models.DateTimeField(_("modified"), auto_now=True)
    # Set while this is removed with its documents (sources.removal).
    removal_requested_at = models.DateTimeField(
        _("removal requested"),
        null=True,
        blank=True,
        editable=False,
    )

    class Meta:
        verbose_name = _("source account")
        verbose_name_plural = _("source accounts")
        ordering = ("name", "pk")

    def __str__(self) -> str:
        return f"{self.name} ({self.adapter_type})"

    def __repr__(self) -> str:
        # Deliberately without credentials
        return f"<SourceAccount pk={self.pk} type={self.adapter_type!r} name={self.name!r}>"

    @property
    def credentials(self) -> dict[str, Any]:
        """Decrypted credentials. Raises ``crypto.CredentialsError``."""
        return crypto.decrypt(self.encrypted_credentials)

    @credentials.setter
    def credentials(self, value: dict[str, Any] | None) -> None:
        self.encrypted_credentials = crypto.encrypt(value) if value else ""

    @property
    def has_credentials(self) -> bool:
        return bool(self.encrypted_credentials)

    @property
    def removing(self) -> bool:
        """Being removed together with its documents (see ``sources.removal``)."""
        return self.removal_requested_at is not None


class SourceDrive(models.Model):
    class Kind(models.TextChoices):
        ONEDRIVE = "onedrive", _("OneDrive")
        SHAREPOINT = "sharepoint", _("SharePoint library")
        LOCAL = "local", _("Local folder")
        OTHER = "other", _("Other")

    class Mode(models.TextChoices):
        """What paperless may do with the files; each includes the ones before."""

        READ_ONLY = "read_only", _("Read only")
        #: Accepts new files.
        UPLOAD_ONLY = "upload_only", _("Upload only")
        MOVE_RENAME = "move_rename", _("Move and rename")
        MOVE_RENAME_DELETE = "move_rename_delete", _("Move, rename and delete")

    account = models.ForeignKey(
        SourceAccount,
        on_delete=models.CASCADE,
        related_name="drives",
        verbose_name=_("account"),
    )
    kind = models.CharField(
        _("kind"),
        max_length=16,
        choices=Kind.choices,
        default=Kind.OTHER,
    )
    # Graph drive ID, or the absolute mount path of a local folder.
    external_id = models.CharField(_("external ID"), max_length=1024)
    # Selected root folder inside the drive (source path), "/" = whole drive.
    root_path = models.CharField(_("root folder"), max_length=1024, default="/")
    name = models.CharField(_("name"), max_length=256)
    # First segment of paths in workflow filters and the default upload path.
    short_name = models.SlugField(_("short name"), max_length=64, unique=True)
    web_url = models.URLField(_("web URL"), max_length=2048, blank=True)
    active = models.BooleanField(_("active"), default=True)
    mode = models.CharField(
        _("mode"),
        max_length=20,
        choices=Mode.choices,
        default=Mode.READ_ONLY,
    )
    # Where deleted files go if the source has no recycle bin (#194): a folder in
    # the source that is never indexed. Empty: they are deleted for good.
    trash_folder = models.CharField(
        _("Paperless trash folder"),
        max_length=1024,
        blank=True,
        default="",
    )
    # Unused since every file has its own document (#188), except for choosing
    # the copy that keeps the document when old ones are split.
    priority = models.IntegerField(_("priority"), default=100)
    case_sensitive = models.BooleanField(_("case-sensitive path rules"), default=False)
    # Skip new images that look like photos (camera EXIF, no text), see #36.
    photo_heuristic = models.BooleanField(_("skip photos automatically"), default=False)
    # Owner and permissions of the account, or its own (sources.ownership).
    inherit_permissions = models.BooleanField(
        _("same permissions as the account"),
        default=True,
    )
    # Only used without inherit_permissions.
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        blank=True,
        null=True,
        default=None,
        on_delete=models.SET_NULL,
        related_name="source_drives",
        verbose_name=_("owner"),
    )
    created = models.DateTimeField(_("created"), auto_now_add=True)
    # Set while this is removed with its documents (sources.removal).
    removal_requested_at = models.DateTimeField(
        _("removal requested"),
        null=True,
        blank=True,
        editable=False,
    )

    class Meta:
        verbose_name = _("source drive")
        verbose_name_plural = _("source drives")
        ordering = ("priority", "name", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=["account", "external_id", "root_path"],
                name="sources_drive_unique_per_account",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} [{self.short_name}]"

    @property
    def adapter_type(self) -> str:
        return self.account.adapter_type

    @property
    def removing(self) -> bool:
        """Being removed together with its documents (see ``sources.removal``)."""
        return self.removal_requested_at is not None

    @property
    def accepts_files(self) -> bool:
        """Whether the mode allows creating new files."""
        return self.mode != self.Mode.READ_ONLY

    @property
    def may_move(self) -> bool:
        """Whether the mode allows moving and renaming files."""
        return self.mode in {self.Mode.MOVE_RENAME, self.Mode.MOVE_RENAME_DELETE}

    @property
    def may_delete(self) -> bool:
        """Whether files are deleted together with their documents."""
        return self.mode == self.Mode.MOVE_RENAME_DELETE

    def get_adapter(self):
        """Instantiate the registered adapter for this drive."""
        from sources.registry import registry

        return registry.get(self.adapter_type)(self)


class SyncState(models.Model):
    drive = models.OneToOneField(
        SourceDrive,
        on_delete=models.CASCADE,
        related_name="sync_state",
        verbose_name=_("drive"),
    )
    # Opaque adapter cursor (delta link, snapshot state ...).
    cursor = models.TextField(_("cursor"), blank=True, null=True)
    last_run = models.DateTimeField(_("last run"), null=True, blank=True)
    last_success = models.DateTimeField(_("last success"), null=True, blank=True)
    last_error = models.TextField(_("last error"), blank=True)
    items_total = models.PositiveIntegerField(_("indexed files"), default=0)
    # Counters of the last run: created, modified, moved, deleted, skipped, errors
    last_counts = models.JSONField(_("counts of last run"), default=dict, blank=True)
    warnings = models.JSONField(_("warnings"), default=list, blank=True)

    class Meta:
        verbose_name = _("sync state")
        verbose_name_plural = _("sync states")

    def __str__(self) -> str:
        return f"Sync state of {self.drive}"


class DocumentLocation(SoftDeleteModel):
    """The file in a source that holds the content of a paperless document.

    Soft-deletable like ``Document``: moving a document to the trash
    soft-deletes its locations with the same transaction, restoring it brings
    them back. ``objects`` hides soft-deleted rows, ``global_objects`` does not.
    The unique constraint covers soft-deleted rows too, so the sync can tell
    that a file belongs to a trashed document.
    """

    class Status(models.TextChoices):
        PRESENT = "present", _("Present")
        DELETED = "deleted", _("Deleted")
        UNREACHABLE = "unreachable", _("Unreachable")
        PENDING_UPLOAD = "pending_upload", _("Pending upload")

    document = models.ForeignKey(
        "documents.Document",
        on_delete=models.CASCADE,
        related_name="source_locations",
        verbose_name=_("document"),
    )
    drive = models.ForeignKey(
        SourceDrive,
        on_delete=models.CASCADE,
        related_name="locations",
        verbose_name=_("drive"),
    )
    # Empty only while an upload is pending.
    external_id = models.CharField(_("external ID"), max_length=1024, blank=True)
    path = models.TextField(_("path"))
    file_name = models.CharField(_("file name"), max_length=1024)
    etag = models.CharField(_("ETag"), max_length=256, blank=True)
    ctag = models.CharField(_("cTag"), max_length=256, blank=True)
    size = models.BigIntegerField(_("size"), null=True, blank=True)
    sha256 = models.CharField(_("SHA-256"), max_length=64, blank=True)
    source_hash = models.CharField(_("source hash"), max_length=128, blank=True)
    modified = models.DateTimeField(_("modified"), null=True, blank=True)
    status = models.CharField(
        _("status"),
        max_length=16,
        choices=Status.choices,
        default=Status.PRESENT,
        db_index=True,
    )
    last_seen = models.DateTimeField(_("last seen"), null=True, blank=True)
    # When the file was found to be gone (status DELETED).
    gone_at = models.DateTimeField(_("gone since"), null=True, blank=True)
    # Hash of the document's metadata right after it was indexed: tells whether
    # anybody has changed it since (sources.moves).
    indexed_state = models.CharField(
        _("state after indexing"),
        max_length=64,
        blank=True,
        editable=False,
    )
    created = models.DateTimeField(_("created"), auto_now_add=True)

    class Meta:
        verbose_name = _("document location")
        verbose_name_plural = _("document locations")
        ordering = ("drive__priority", "drive_id", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=["drive", "external_id"],
                condition=~Q(external_id=""),
                name="sources_location_unique_external_id",
            ),
        ]
        indexes = [
            models.Index(fields=["size", "sha256"], name="sources_loc_size_sha256"),
            models.Index(
                fields=["size", "source_hash"],
                name="sources_loc_size_srchash",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.drive.short_name}:{self.path}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.path and not self.file_name:
            self.file_name = self.path.rstrip("/").rsplit("/", 1)[-1]
        super().save(*args, **kwargs)

    def as_item(self):
        """This location as a ``SourceItem`` for adapter calls."""
        from sources.adapters import SourceItem

        return SourceItem(
            external_id=self.external_id,
            path=self.path,
            size=self.size,
            etag=self.etag or None,
            ctag=self.ctag or None,
            sha256=self.sha256 or None,
            source_hash=self.source_hash or None,
            modified=self.modified,
        )


class PathRule(models.Model):
    """An include or exclude rule of a drive (glob syntax, see PATH_RULES.md)."""

    class Kind(models.TextChoices):
        INCLUDE = "include", _("Include")
        EXCLUDE = "exclude", _("Exclude")

    drive = models.ForeignKey(
        SourceDrive,
        on_delete=models.CASCADE,
        related_name="path_rules",
        verbose_name=_("drive"),
    )
    kind = models.CharField(_("kind"), max_length=8, choices=Kind.choices)
    # Normalized form used for matching (source-root form for absolute rules).
    expression = models.CharField(_("expression"), max_length=2048)
    # What the user typed, shown in the UI.
    original = models.CharField(_("original input"), max_length=2048)
    comment = models.CharField(_("comment"), max_length=512, blank=True)
    position = models.PositiveIntegerField(_("position"), default=0)
    created = models.DateTimeField(_("created"), auto_now_add=True)

    class Meta:
        verbose_name = _("path rule")
        verbose_name_plural = _("path rules")
        ordering = ("drive_id", "position", "pk")

    def __str__(self) -> str:
        return f"{self.kind}: {self.original}"


class IgnoredItem(models.Model):
    """A single file the user (or a heuristic) chose not to index.

    Keyed by external ID, so it stays ignored after moves and renames.
    """

    class Reason(models.TextChoices):
        MANUAL = "manual", _("Manual")
        HEURISTIC = "heuristic", _("Heuristic")
        DELETED = "deleted", _("Document deleted")

    drive = models.ForeignKey(
        SourceDrive,
        on_delete=models.CASCADE,
        related_name="ignored_items",
        verbose_name=_("drive"),
    )
    external_id = models.CharField(_("external ID"), max_length=1024)
    path = models.TextField(_("path at the time"))
    reason = models.CharField(
        _("reason"),
        max_length=16,
        choices=Reason.choices,
        default=Reason.MANUAL,
    )
    created = models.DateTimeField(_("created"), auto_now_add=True)

    class Meta:
        verbose_name = _("ignored file")
        verbose_name_plural = _("ignored files")
        constraints = [
            models.UniqueConstraint(
                fields=["drive", "external_id"],
                name="sources_ignored_unique_external_id",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.drive.short_name}:{self.path}"


class PhotoCheckExemption(models.Model):
    """A file the user re-included after the photo heuristic ignored it (#36).

    The heuristic never ignores it again. Keyed by external ID like
    ``IgnoredItem``.
    """

    drive = models.ForeignKey(
        SourceDrive,
        on_delete=models.CASCADE,
        related_name="photo_exemptions",
        verbose_name=_("drive"),
    )
    external_id = models.CharField(_("external ID"), max_length=1024)
    created = models.DateTimeField(_("created"), auto_now_add=True)

    class Meta:
        verbose_name = _("photo check exemption")
        verbose_name_plural = _("photo check exemptions")
        constraints = [
            models.UniqueConstraint(
                fields=["drive", "external_id"],
                name="sources_photo_exemption_unique_external_id",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.drive.short_name}:{self.external_id}"


class PhotoSearch(models.Model):
    """Search for photos among the indexed images of a drive (#217).

    One row per drive, for the latest search. It works through the locations by
    their ID, so it continues at ``position`` after a restart.
    """

    drive = models.OneToOneField(
        SourceDrive,
        on_delete=models.CASCADE,
        related_name="photo_search",
        verbose_name=_("drive"),
    )
    started_at = models.DateTimeField(_("started"))
    finished_at = models.DateTimeField(_("finished"), null=True, blank=True)
    # The last location that was looked at.
    position = models.PositiveBigIntegerField(_("position"), default=0)
    checked = models.PositiveIntegerField(_("checked images"), default=0)
    # Images that could not be read, e.g. damaged ones.
    failed = models.PositiveIntegerField(_("unreadable images"), default=0)
    # The source can't be reached or asked for a pause.
    not_before = models.DateTimeField(_("not before"), null=True, blank=True)

    class Meta:
        verbose_name = _("photo search")
        verbose_name_plural = _("photo searches")

    def __str__(self) -> str:
        return f"Photo search in {self.drive}"


class PhotoCheck(models.Model):
    """What the photo search found out about an indexed image (#217).

    Valid while the file has the same content, so it is read only once.
    """

    location = models.OneToOneField(
        DocumentLocation,
        on_delete=models.CASCADE,
        related_name="photo_check",
        verbose_name=_("document location"),
    )
    # The content that was checked, as in the location.
    sha256 = models.CharField(_("SHA-256"), max_length=64, blank=True)
    source_hash = models.CharField(_("source hash"), max_length=128, blank=True)
    ctag = models.CharField(_("cTag"), max_length=256, blank=True)
    # See sources.photos: from SUSPECT_SCORE on it looks like a photo.
    score = models.SmallIntegerField(_("score"))
    signals = models.JSONField(_("signals"), default=list)
    # In the text of the document.
    words = models.PositiveIntegerField(_("words"))
    checked_at = models.DateTimeField(_("checked"), auto_now=True)

    class Meta:
        verbose_name = _("photo check")
        verbose_name_plural = _("photo checks")

    def __str__(self) -> str:
        return f"{self.location}: score {self.score}, {self.words} words"


class FileOperation(SoftDeleteModel):
    """What happens to the file of a document in a source (#191).

    One row per document: created when it was uploaded or indexed, and used
    again for every later operation. It holds the last evaluated target, so a
    file only moves when its target changes, and the operation that is waiting
    or running. Recorded before anything is changed, so it can be resumed.
    Soft-deletable like ``Document``. See ``sources.fileops`` and
    ``_fork/FILE_OPERATIONS.md``.
    """

    class Status(models.TextChoices):
        #: Nothing to do: the file is where it belongs.
        IDLE = "idle", _("Nothing to do")
        #: The document has an inbox tag.
        WAITING = "waiting", _("Waiting for the inbox tag")
        #: Recorded; starts with the next dispatch, or once a source is indexed.
        COLLECTED = "collected", _("Planned")
        #: Part of a large change that an admin has to confirm.
        CONFIRM = "confirm", _("Waiting for confirmation")
        QUEUED = "queued", _("Queued")
        #: Started. After a crash it is resumed from here.
        RUNNING = "running", _("Running")
        DONE = "done", _("Done")
        #: The target is invalid or the source refused the operation.
        FAILED = "failed", _("Failed")
        #: The mode of the source does not allow it: only changed in paperless.
        REFUSED = "refused", _("Not allowed by the mode")

    class Kind(models.TextChoices):
        UPLOAD = "upload", _("Upload")
        MOVE = "move", _("Move or rename")
        #: From one source to another one.
        TRANSFER = "transfer", _("Move to another source")
        #: From a source into paperless' own storage.
        STORE = "store", _("Move into Paperless")

    class Cause(models.TextChoices):
        CHANGE = "change", _("Change of a document")
        INDEXING = "indexing", _("Indexing")

    document = models.OneToOneField(
        "documents.Document",
        on_delete=models.CASCADE,
        related_name="file_operation",
        verbose_name=_("document"),
    )
    status = models.CharField(
        _("status"),
        max_length=16,
        choices=Status.choices,
        default=Status.IDLE,
        db_index=True,
    )
    kind = models.CharField(
        _("kind"),
        max_length=16,
        choices=Kind.choices,
        default=Kind.MOVE,
    )
    cause = models.CharField(
        _("cause"),
        max_length=16,
        choices=Cause.choices,
        default=Cause.CHANGE,
    )
    # The last evaluated target (sources.targets.Wanted). NULL: not known yet.
    base_path = models.TextField(_("evaluated path"), null=True, blank=True)
    base_name = models.TextField(_("evaluated name"), null=True, blank=True)
    # The target this operation is for; becomes the evaluated one at its end.
    wanted_path = models.TextField(_("wanted path"), blank=True)
    wanted_name = models.TextField(_("wanted name"), blank=True)
    # Being indexed: evaluated once all workflows ran.
    indexing = models.BooleanField(_("being indexed"), default=False)
    # Target. For STORE the source of the file: every operation belongs to the
    # queue of one source.
    drive = models.ForeignKey(
        SourceDrive,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="file_operations",
        verbose_name=_("target drive"),
    )
    folder = models.TextField(_("target folder"), blank=True)
    file_name = models.CharField(_("target file name"), max_length=1024, blank=True)
    # Where the file was before: source path, empty for uploads.
    old_drive = models.ForeignKey(
        SourceDrive,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("old drive"),
    )
    old_path = models.TextField(_("old path"), blank=True)
    # The document already uses the copy at the target; this file (a
    # sources.consumer.LocationSpec) still has to be removed.
    old_file = models.JSONField(_("file to remove"), null=True, blank=True)
    # The path being tried, stored before; the final one afterwards.
    path = models.TextField(_("new path"), blank=True)
    external_id = models.CharField(_("external ID"), max_length=1024, blank=True)
    # The document at the target this one is merged into (identical files).
    merged_into = models.PositiveIntegerField(_("merged into"), null=True, blank=True)
    error = models.TextField(_("error"), blank=True)
    attempts = models.PositiveIntegerField(_("attempts"), default=0)
    # Confirmed by an admin: not counted again.
    confirmed = models.BooleanField(_("confirmed"), default=False)
    collected_at = models.DateTimeField(_("planned at"), null=True, blank=True)
    queued_at = models.DateTimeField(_("queued at"), null=True, blank=True)
    not_before = models.DateTimeField(_("not before"), null=True, blank=True)
    # Waits because the source can't be reached; continues after its next sync.
    source_down = models.BooleanField(_("source not reachable"), default=False)
    created = models.DateTimeField(_("created"), auto_now_add=True)
    modified = models.DateTimeField(_("modified"), auto_now=True)
    finished_at = models.DateTimeField(_("finished"), null=True, blank=True)

    class Meta:
        verbose_name = _("file operation")
        verbose_name_plural = _("file operations")
        ordering = ("created", "pk")
        indexes = [
            models.Index(fields=["drive", "status"], name="sources_fileop_drive"),
        ]

    def __str__(self) -> str:
        return f"File operation of document {self.document_id} ({self.status})"


class DeletedFile(models.Model):
    """The file of a document in the trash: to be deleted, or where it went (#194).

    One row per document, from the deletion until the file is back or purged. It
    outlives the document (no foreign key): emptying the trash must not cancel a
    deletion that waits for an offline source. See :mod:`sources.deletion`.
    """

    class Wanted(models.TextChoices):
        """What the document asks for; may change at any time."""

        DELETED = "deleted", _("Deleted")
        #: The document left the trash.
        RESTORED = "restored", _("Restored")
        #: The document was deleted permanently.
        PURGED = "purged", _("Deleted for good")

    class Place(models.TextChoices):
        """Where the file is."""

        SOURCE = "source", _("In its place in the source")
        RECYCLE_BIN = "recycle_bin", _("Recycle bin of the source")
        TRASH_FOLDER = "trash_folder", _("Paperless trash folder")
        GONE = "gone", _("Deleted for good")

    class Status(models.TextChoices):
        COLLECTED = "collected", _("Planned")
        CONFIRM = "confirm", _("Waiting for confirmation")
        QUEUED = "queued", _("Queued")
        RUNNING = "running", _("Running")
        DONE = "done", _("Done")
        #: Not possible; the file stays where it is.
        FAILED = "failed", _("Failed")

    document_id = models.PositiveIntegerField(_("document"), unique=True)
    title = models.CharField(_("title"), max_length=128, blank=True)
    drive = models.ForeignKey(
        SourceDrive,
        on_delete=models.CASCADE,
        related_name="deleted_files",
        verbose_name=_("drive"),
    )
    wanted = models.CharField(
        _("wanted"),
        max_length=16,
        choices=Wanted.choices,
        default=Wanted.DELETED,
    )
    place = models.CharField(
        _("place"),
        max_length=16,
        choices=Place.choices,
        default=Place.SOURCE,
    )
    status = models.CharField(
        _("status"),
        max_length=16,
        choices=Status.choices,
        default=Status.COLLECTED,
        db_index=True,
    )
    # The file as it was in the source (sources.consumer.LocationSpec).
    file = models.JSONField(_("file"), default=dict)
    path = models.TextField(_("path in the source"))
    # In the recycle bin or trash folder (sources.adapters.RemovedFile).
    removed = models.JSONField(_("removed file"), null=True, blank=True)
    # The document of the same file this one was merged into: its file is copied
    # if the own one can't be restored.
    merged_into = models.PositiveIntegerField(_("merged into"), null=True, blank=True)
    # The adapter was asked to remove the file; its answer may have been lost.
    started = models.BooleanField(_("started"), default=False)
    # The path tried last when restoring, stored before.
    restore_path = models.TextField(_("restored to"), blank=True)
    error = models.TextField(_("error"), blank=True)
    attempts = models.PositiveIntegerField(_("attempts"), default=0)
    # Confirmed by an admin: not counted again.
    confirmed = models.BooleanField(_("confirmed"), default=False)
    created = models.DateTimeField(_("created"), auto_now_add=True)
    modified = models.DateTimeField(_("modified"), auto_now=True)
    queued_at = models.DateTimeField(_("queued at"), null=True, blank=True)
    not_before = models.DateTimeField(_("not before"), null=True, blank=True)
    source_down = models.BooleanField(_("source not reachable"), default=False)
    finished_at = models.DateTimeField(_("finished"), null=True, blank=True)

    class Meta:
        verbose_name = _("file of a deleted document")
        verbose_name_plural = _("files of deleted documents")
        ordering = ("created", "pk")
        indexes = [
            models.Index(fields=["drive", "status"], name="sources_delfile_drive"),
        ]

    def __str__(self) -> str:
        return f"File of deleted document {self.document_id} ({self.status})"


class StoragePathTarget(models.Model):
    """Where the files of a storage path go: its storage location (#187).

    Kept outside upstream's ``StoragePath``. A storage path without a row stays
    where it is ("current location").
    """

    class Location(models.TextChoices):
        CURRENT = "current", _("Current location")
        SOURCE = "source", _("Source")
        PAPERLESS = "paperless", _("Paperless")

    class Review(models.TextChoices):
        """What the update did with a path that starts with a short name."""

        NONE = "", _("Nothing to review")
        #: The short name became the storage location.
        CONVERTED = "converted", _("Converted")
        #: Left alone, because uploads were switched off.
        CANDIDATE = "candidate", _("May mean a source")

    storage_path = models.OneToOneField(
        "documents.StoragePath",
        on_delete=models.CASCADE,
        related_name="source_target",
        verbose_name=_("storage path"),
    )
    location = models.CharField(
        _("storage location"),
        max_length=16,
        choices=Location.choices,
        default=Location.CURRENT,
    )
    # Only for SOURCE. Empty: the source was removed; files stay where they are
    # until another location is selected.
    drive = models.ForeignKey(
        SourceDrive,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="storage_path_targets",
        verbose_name=_("source"),
    )
    removed_drive_name = models.CharField(
        _("name of the removed source"),
        max_length=256,
        blank=True,
    )
    review = models.CharField(
        _("review after the update"),
        max_length=16,
        choices=Review.choices,
        default=Review.NONE,
        blank=True,
    )
    # The path before the update converted it.
    original_path = models.TextField(_("path before the update"), blank=True)

    class Meta:
        verbose_name = _("storage location of a storage path")
        verbose_name_plural = _("storage locations of storage paths")
        ordering = ("storage_path_id",)

    def __str__(self) -> str:
        return f"{self.storage_path}: {self.drive or self.location}"

    @property
    def source_removed(self) -> bool:
        return self.location == self.Location.SOURCE and self.drive_id is None


class WorkflowTriggerSourceFilter(models.Model):
    """Limits a workflow trigger to sources and to a path in them (#206).

    Kept outside upstream's ``WorkflowTrigger``. A trigger without a row is not
    limited. See :mod:`sources.workflows`.
    """

    trigger = models.OneToOneField(
        "documents.WorkflowTrigger",
        on_delete=models.CASCADE,
        related_name="source_filter",
        verbose_name=_("workflow trigger"),
    )
    # Stays set when the selected sources are removed: the trigger then matches
    # nothing instead of everything.
    only_drives = models.BooleanField(_("only selected sources"), default=False)
    drives = models.ManyToManyField(
        SourceDrive,
        blank=True,
        related_name="workflow_trigger_filters",
        verbose_name=_("sources"),
    )
    path = models.CharField(_("source path"), max_length=255, blank=True)

    class Meta:
        verbose_name = _("source filter of a workflow trigger")
        verbose_name_plural = _("source filters of workflow triggers")
        ordering = ("trigger_id",)

    def __str__(self) -> str:
        return f"Source filter of trigger {self.trigger_id}"


class PendingItem(models.Model):
    """A file waiting to be indexed (#35): the persisted backlog.

    The sync run only records what has to be consumed; downloading and
    consuming happen later, a few files at a time (:mod:`sources.backlog`).
    Rows survive restarts, so an interrupted initial indexing resumes
    without repeating finished work. Keyed by drive + external ID, so a file
    reported twice is queued once.
    """

    class Kind(models.TextChoices):
        NEW = "new", _("New file")
        MODIFIED = "modified", _("New version")

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        PROCESSING = "processing", _("Processing")
        FAILED = "failed", _("Failed")
        DONE = "done", _("Done")

    drive = models.ForeignKey(
        SourceDrive,
        on_delete=models.CASCADE,
        related_name="pending_items",
        verbose_name=_("drive"),
    )
    key = models.CharField(_("key"), max_length=1100)
    path = models.TextField(_("path"))
    # LocationSpec.as_dict() of the file as last reported by the sync.
    spec = models.JSONField(_("file"), default=dict)
    kind = models.CharField(
        _("kind"),
        max_length=16,
        choices=Kind.choices,
        default=Kind.NEW,
    )
    # The existing document for MODIFIED (new version).
    document_id = models.PositiveIntegerField(_("document"), null=True, blank=True)
    priority = models.SmallIntegerField(_("priority"), default=0)
    status = models.CharField(
        _("status"),
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    attempts = models.PositiveSmallIntegerField(_("attempts"), default=0)
    last_error = models.TextField(_("last error"), blank=True)
    # Changes on every (re)queue and claim; a consumption only completes
    # the row it was dispatched for.
    token = models.CharField(_("token"), max_length=32, blank=True)
    created = models.DateTimeField(_("created"), auto_now_add=True)
    claimed_at = models.DateTimeField(_("claimed"), null=True, blank=True)
    # First claim since the file was queued; retries keep it (standstill).
    first_claimed_at = models.DateTimeField(
        _("first claimed"),
        null=True,
        blank=True,
    )
    # Set by the consumption task itself: when it began and on which Celery
    # worker. Empty while the task still waits in the queue (#176).
    started_at = models.DateTimeField(_("started"), null=True, blank=True)
    worker = models.CharField(_("worker"), max_length=255, null=True, blank=True)
    # How often a worker restart interrupted this file; NULL = never.
    interruptions = models.PositiveSmallIntegerField(
        _("interruptions"),
        null=True,
        blank=True,
    )
    finished_at = models.DateTimeField(_("finished"), null=True, blank=True)
    # Not to be processed before; see waiting_for and sources.fileops.
    not_before = models.DateTimeField(_("not before"), null=True, blank=True)
    # The file may have been moved here from this source, which can't be
    # reached right now (sources.moves), and since when it waits for that.
    waiting_for = models.ForeignKey(
        SourceDrive,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("waiting for"),
    )
    waiting_since = models.DateTimeField(_("waiting since"), null=True, blank=True)

    class Meta:
        verbose_name = _("pending file")
        verbose_name_plural = _("pending files")
        constraints = [
            models.UniqueConstraint(
                fields=["drive", "key"],
                name="sources_pending_unique_key",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "-priority", "id"],
                name="sources_pending_next",
            ),
            models.Index(fields=["token"], name="sources_pending_token"),
        ]

    def __str__(self) -> str:
        return f"{self.drive.short_name}:{self.path} ({self.status})"


class TagTrigger(models.Model):
    """Tags of a "Tag Assigned" or "Tag Removed" workflow trigger (#207).

    Kept outside upstream's ``WorkflowTrigger``, see :mod:`sources.tag_triggers`.
    Without tags (all of them were deleted) the trigger never matches.
    """

    trigger = models.OneToOneField(
        "documents.WorkflowTrigger",
        on_delete=models.CASCADE,
        related_name="tag_trigger",
        verbose_name=_("workflow trigger"),
    )
    tags = models.ManyToManyField(
        "documents.Tag",
        blank=True,
        related_name="+",
        verbose_name=_("tags"),
    )

    class Meta:
        verbose_name = _("tag trigger")
        verbose_name_plural = _("tag triggers")

    def __str__(self) -> str:
        return f"Tags of workflow trigger {self.trigger_id}"


class StoragePathRule(models.Model):
    """When a storage path is assigned automatically (#214).

    Kept outside upstream's ``StoragePath``, whose matching fields are derived
    from this row, see :mod:`sources.storage_rules`. Every storage path has one.
    """

    class Assignment(models.TextChoices):
        #: Whenever the filter matches.
        ALWAYS = "always", _("Always")
        #: The most probable of all learned ones whose filter matches.
        LEARNED = "learned", _("Learned")

    storage_path = models.OneToOneField(
        "documents.StoragePath",
        on_delete=models.CASCADE,
        related_name="assignment_rule",
        verbose_name=_("storage path"),
    )
    enabled = models.BooleanField(_("assign automatically"), default=False)
    # The first rule that applies wins. Kept while the rule is switched off.
    position = models.PositiveIntegerField(_("position"), default=0)
    assignment = models.CharField(
        _("assignment"),
        max_length=16,
        choices=Assignment.choices,
        default=Assignment.ALWAYS,
    )
    # Only the conditions that are set. IDs instead of relations: deleting the
    # last correspondent of a condition must not make the rule match everything.
    filter = models.JSONField(_("filter"), default=dict, blank=True)

    class Meta:
        verbose_name = _("rule of a storage path")
        verbose_name_plural = _("rules of storage paths")
        ordering = ("position", "pk")

    def __str__(self) -> str:
        return f"Rule of storage path {self.storage_path_id}"


class StoragePathAssignment(models.Model):
    """Whether the storage path of a document follows the rules (#214).

    See :mod:`sources.storage_assignment`. A document without a row has none yet:
    it is fixed if it has a storage path, otherwise automatic.
    """

    document = models.OneToOneField(
        "documents.Document",
        on_delete=models.CASCADE,
        related_name="storage_path_assignment",
        verbose_name=_("document"),
    )
    automatic = models.BooleanField(_("automatic"), default=True)
    # The storage path when this row was written. If the document has another
    # one, somebody else set it: the document is fixed from then on.
    storage_path = models.ForeignKey(
        "documents.StoragePath",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("storage path"),
    )
    # The kind of rule that assigned it; empty if none did.
    assigned_by = models.CharField(
        _("assigned by"),
        max_length=16,
        choices=StoragePathRule.Assignment.choices,
        blank=True,
    )

    class Meta:
        verbose_name = _("storage path assignment")
        verbose_name_plural = _("storage path assignments")

    def __str__(self) -> str:
        mode = "automatic" if self.automatic else "fixed"
        return f"Storage path of document {self.document_id}: {mode}"


class SplitProgress(models.Model):
    """Progress of splitting documents that stand for several files (#188).

    One row for the current or last run, see :mod:`sources.splitting`.
    """

    total = models.PositiveIntegerField(_("files to split off"), default=0)
    done = models.PositiveIntegerField(_("documents created"), default=0)
    # Documents that could not be split (logged); they stay as they are.
    skipped = models.JSONField(_("skipped documents"), default=list, blank=True)
    started_at = models.DateTimeField(_("started"))
    finished_at = models.DateTimeField(_("finished"), null=True, blank=True)

    class Meta:
        verbose_name = _("document split")
        verbose_name_plural = _("document splits")

    def __str__(self) -> str:
        return f"{self.done} of {self.total} documents created"
