"""Models of the Windows agent adapter.

* :class:`AgentDevice` - a paired PC; 1:1 with a ``SourceAccount`` of type
  ``windows_agent``.
* :class:`AgentShare` - a folder the agent shares; becomes a ``SourceDrive``
  once an admin enables it.
* :class:`PairingCode` - a short-lived single-use code that pairs a PC.

Tokens and codes are stored as SHA-256 hashes only.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from sources.models import SourceAccount
from sources.models import SourceDrive
from sources_windows_agent import protocol


class AgentDevice(models.Model):
    account = models.OneToOneField(
        SourceAccount,
        on_delete=models.CASCADE,
        related_name="agent_device",
        verbose_name=_("account"),
    )
    # Chosen by the agent at installation, stable across reconnects.
    device_id = models.CharField(_("device ID"), max_length=128, unique=True)
    hostname = models.CharField(_("host name"), max_length=256, blank=True)
    os = models.CharField(_("operating system"), max_length=256, blank=True)
    agent_version = models.CharField(_("agent version"), max_length=64, blank=True)
    protocol_version = models.PositiveSmallIntegerField(
        _("protocol version"),
        null=True,
        blank=True,
    )
    # What the connected agent can do (``features`` of ``hello``).
    features = models.JSONField(_("features"), default=list, blank=True)
    # For drives without a recycle bin, one per PC, set in the tray app.
    trash_folder = models.CharField(_("trash folder"), max_length=1024, blank=True)
    # The agent speaks no protocol version this server supports.
    update_required = models.BooleanField(_("update required"), default=False)
    # SHA-256 of the current device token; empty = revoked.
    token_hash = models.CharField(
        _("token hash"),
        max_length=64,
        blank=True,
        db_index=True,
        editable=False,
    )
    token_created = models.DateTimeField(_("token created"), null=True, blank=True)
    # During rotation the old token stays valid until the agent acknowledges
    # the new one or until ``previous_token_valid_until``.
    previous_token_hash = models.CharField(
        _("previous token hash"),
        max_length=64,
        blank=True,
        db_index=True,
        editable=False,
    )
    previous_token_valid_until = models.DateTimeField(
        _("previous token valid until"),
        null=True,
        blank=True,
    )
    online = models.BooleanField(_("online"), default=False)
    paused = models.BooleanField(_("paused"), default=False)
    last_seen = models.DateTimeField(_("last seen"), null=True, blank=True)
    connected_since = models.DateTimeField(_("connected since"), null=True, blank=True)
    # Counters of the last heartbeat (queued_changes, hashing_pending).
    stats = models.JSONField(_("statistics"), default=dict, blank=True)
    revoked = models.DateTimeField(_("revoked"), null=True, blank=True)
    created = models.DateTimeField(_("created"), auto_now_add=True)

    class Meta:
        verbose_name = _("Windows agent")
        verbose_name_plural = _("Windows agents")
        ordering = ("account__name", "pk")

    def __str__(self) -> str:
        return self.account.name if self.account_id else self.device_id

    def __repr__(self) -> str:
        # Deliberately without token hashes
        return f"<AgentDevice pk={self.pk} device_id={self.device_id!r}>"

    @property
    def name(self) -> str:
        return self.account.name

    @property
    def is_revoked(self) -> bool:
        return not self.token_hash

    @property
    def can_delete(self) -> bool:
        """Whether the agent deletes and restores files of documents (#194)."""
        return protocol.FEATURE_DELETE in self.features

    def accepts_previous_token(self) -> bool:
        return bool(
            self.previous_token_hash
            and self.previous_token_valid_until
            and self.previous_token_valid_until > timezone.now(),
        )


class AgentShare(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", _("Pending")
        ENABLED = "enabled", _("Enabled")
        DISABLED = "disabled", _("Disabled")

    device = models.ForeignKey(
        AgentDevice,
        on_delete=models.CASCADE,
        related_name="shares",
        verbose_name=_("device"),
    )
    # Chosen by the agent, stable for the lifetime of the share on that PC.
    share_id = models.CharField(_("share ID"), max_length=128)
    name = models.CharField(_("name"), max_length=256)
    native_root = models.CharField(_("folder on the PC"), max_length=1024, blank=True)
    file_system = models.CharField(_("file system"), max_length=32, blank=True)
    # Set by the user per folder in the tray app, read-only on the server. Empty
    # if the agent does not know modes; then ``uploads_allowed`` decides.
    mode = models.CharField(_("mode"), max_length=32, blank=True)
    uploads_allowed = models.BooleanField(_("uploads allowed"), default=False)
    # Deleted files go to the recycle bin of Windows. Null: not reported.
    recycle_bin = models.BooleanField(_("recycle bin"), null=True, blank=True)
    state = models.CharField(
        _("state"),
        max_length=16,
        choices=State.choices,
        default=State.PENDING,
    )
    # False when the agent no longer reports the share (removed on the PC).
    present = models.BooleanField(_("reported by the agent"), default=True)
    drive = models.OneToOneField(
        SourceDrive,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_share",
        verbose_name=_("drive"),
    )
    first_seen = models.DateTimeField(_("first seen"), auto_now_add=True)
    last_reported = models.DateTimeField(_("last reported"), null=True, blank=True)

    class Meta:
        verbose_name = _("shared folder")
        verbose_name_plural = _("shared folders")
        ordering = ("device_id", "name", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=["device", "share_id"],
                name="sources_agent_share_unique_per_device",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.device}: {self.name}"


class PairingCode(models.Model):
    # SHA-256 of the normalized code.
    code_hash = models.CharField(
        _("code hash"),
        max_length=64,
        unique=True,
        editable=False,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="+",
        verbose_name=_("created by"),
    )
    created = models.DateTimeField(_("created"), auto_now_add=True)
    expires = models.DateTimeField(_("expires"))
    used = models.DateTimeField(_("used"), null=True, blank=True)
    device = models.ForeignKey(
        AgentDevice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("paired device"),
    )

    class Meta:
        verbose_name = _("pairing code")
        verbose_name_plural = _("pairing codes")
        ordering = ("-created",)

    def __str__(self) -> str:
        return f"Pairing code {self.pk}"

    @property
    def is_valid(self) -> bool:
        return self.used is None and self.expires > timezone.now()
