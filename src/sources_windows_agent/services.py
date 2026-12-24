"""Pairing, device and share management of the Windows agent.

Everything here changes paperless' own records only. Enabling a share creates
a ``SourceDrive``; disabling or revoking never deletes drives, locations or
documents.
"""

from __future__ import annotations

import datetime
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from sources import services as source_services
from sources.models import SourceAccount
from sources.models import SourceDrive
from sources_windows_agent import conf
from sources_windows_agent import tokens
from sources_windows_agent.models import AgentDevice
from sources_windows_agent.models import AgentShare
from sources_windows_agent.models import PairingCode

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.contrib.auth.models import User

    from sources.services import RuleSpec

logger = logging.getLogger("paperless.sources.windows_agent")

#: Failed pairing attempts allowed per client IP and minute / hour.
PAIR_FAILURES_PER_MINUTE = 5
PAIR_FAILURES_PER_HOUR = 20


class PairingError(Exception):
    """The code is wrong, expired or already used."""


class PairingRateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after
        super().__init__(
            f"Too many failed pairing attempts, retry after {retry_after}s",
        )


class ShareMissing(Exception):
    """The agent no longer reports this share."""


class BeingRemoved(Exception):
    """The PC or the folder's source is being removed with its documents."""


# --------------------------------------------------------------------------
# Pairing codes
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class NewPairingCode:
    record: PairingCode
    #: Canonical code (8 characters); never stored in plain text.
    code: str

    @property
    def display(self) -> str:
        return tokens.format_pairing_code(self.code)


def create_pairing_code(user: User) -> NewPairingCode:
    """A new single-use code for ``user``; valid for ``conf.pairing_code_lifetime()``."""
    for _ in range(10):
        code = tokens.new_pairing_code()
        code_hash = tokens.hash_secret(code)
        if not PairingCode.objects.filter(code_hash=code_hash).exists():
            break
    else:  # pragma: no cover - 40 bits of randomness
        msg = "Could not create a unique pairing code"
        raise RuntimeError(msg)
    record = PairingCode.objects.create(
        code_hash=code_hash,
        created_by=user,
        expires=timezone.now() + conf.pairing_code_lifetime(),
    )
    PairingCode.objects.filter(
        expires__lt=timezone.now() - datetime.timedelta(days=1),
    ).delete()
    return NewPairingCode(record=record, code=code)


def _failure_keys(ip: str) -> tuple[tuple[str, int, int], ...]:
    now = int(time.time())
    return (
        (f"sources_agent:pair_fail:m:{ip}:{now // 60}", PAIR_FAILURES_PER_MINUTE, 60),
        (f"sources_agent:pair_fail:h:{ip}:{now // 3600}", PAIR_FAILURES_PER_HOUR, 3600),
    )


def check_pair_rate_limit(ip: str) -> None:
    """Raise :class:`PairingRateLimited` if ``ip`` failed too often."""
    for key, limit, window in _failure_keys(ip):
        if (cache.get(key) or 0) >= limit:
            raise PairingRateLimited(window - int(time.time()) % window)


def record_pair_failure(ip: str) -> None:
    for key, _limit, window in _failure_keys(ip):
        if not cache.add(key, 1, timeout=window + 5):
            try:
                cache.incr(key)
            except ValueError:  # expired between add and incr
                cache.set(key, 1, timeout=window + 5)


@dataclass(frozen=True)
class PairResult:
    device: AgentDevice
    #: Plain device token; returned to the agent once, never stored.
    token: str
    created: bool


def pair(
    *,
    code: str,
    device_id: str,
    device_name: str,
    agent_version: str = "",
    ip: str = "unknown",
) -> PairResult:
    """Exchange a pairing code for a device token.

    A device that was paired before (same ``device_id``) keeps its account,
    shares and drives and gets a new token; its old tokens stop working.
    Raises :class:`PairingRateLimited`, :class:`PairingError` or
    :class:`BeingRemoved`.
    """
    check_pair_rate_limit(ip)
    normalized = tokens.normalize_pairing_code(code)
    if normalized is None:
        record_pair_failure(ip)
        raise PairingError("invalid code")
    token = tokens.new_device_token()
    now = timezone.now()
    with transaction.atomic():
        record = (
            PairingCode.objects.select_for_update()
            .filter(code_hash=tokens.hash_secret(normalized))
            .first()
        )
        if record is None or not record.is_valid:
            record_pair_failure(ip)
            raise PairingError("invalid code")
        device = (
            AgentDevice.objects.select_for_update(of=("self",))
            .select_related("account")
            .filter(device_id=device_id)
            .first()
        )
        if device is not None and device.account.removing:
            raise BeingRemoved(device_id)
        created = device is None
        if device is None:
            account = SourceAccount.objects.create(
                adapter_type=conf.ADAPTER_TYPE,
                name=device_name,
                kind=SourceAccount.Kind.OTHER,
                username=device_name,
                owner=record.created_by,
            )
            device = AgentDevice(account=account, device_id=device_id)
        device.hostname = device_name
        device.agent_version = agent_version
        device.token_hash = tokens.hash_secret(token)
        device.token_created = now
        device.previous_token_hash = ""
        device.previous_token_valid_until = None
        device.revoked = None
        device.save()
        if device.account.status != SourceAccount.Status.OK:
            SourceAccount.objects.filter(pk=device.account_id).update(
                status=SourceAccount.Status.OK,
                status_message="",
            )
        record.used = now
        record.device = device
        record.save(update_fields=["used", "device"])
    logger.info(
        "Paired Windows agent %s (%s, device %s)",
        device.pk,
        device_name,
        "new" if created else "existing",
    )
    return PairResult(device=device, token=token, created=created)


# --------------------------------------------------------------------------
# Authentication and token rotation
# --------------------------------------------------------------------------


def authenticate(token: str) -> tuple[AgentDevice | None, bool]:
    """The device a bearer token belongs to, and whether it was the
    previous token of a rotation that is still in its grace period."""
    if not token or len(token) > 512:
        return None, False
    token_hash = tokens.hash_secret(token)
    device = (
        AgentDevice.objects.select_related("account")
        .filter(token_hash=token_hash)
        .first()
    )
    if device is not None and tokens.secrets_match(token, device.token_hash):
        return device, False
    device = (
        AgentDevice.objects.select_related("account")
        .filter(previous_token_hash=token_hash)
        .first()
    )
    if (
        device is not None
        and device.accepts_previous_token()
        and tokens.secrets_match(token, device.previous_token_hash)
    ):
        return device, True
    return None, False


def authenticate_token(token: str) -> AgentDevice | None:
    """The device a bearer token belongs to, or ``None``.

    Accepts the previous token during a rotation until it expires.
    """
    return authenticate(token)[0]


def rotation_due(device: AgentDevice) -> bool:
    age = conf.token_rotation_age()
    if age is None or device.is_revoked:
        return False
    created = device.token_created or device.created
    return created is not None and created + age <= timezone.now()


def begin_rotation(
    device: AgentDevice,
    *,
    grace: datetime.timedelta,
    agent_has_previous: bool = False,
) -> tuple[str, datetime.datetime]:
    """Store a new token hash; the agent's current token stays valid for ``grace``.

    The new hash is stored *before* the agent learns the token, so a
    disconnect between ``rotate_token`` and ``rotate_ack`` never locks the
    agent out: it still has its old token until ``valid_until``. If the agent
    connected with the previous token (it never received the last new one),
    ``agent_has_previous`` keeps that token as the one still accepted.
    """
    token = tokens.new_device_token()
    valid_until = timezone.now() + grace
    with transaction.atomic():
        locked = AgentDevice.objects.select_for_update().get(pk=device.pk)
        if not agent_has_previous:
            locked.previous_token_hash = locked.token_hash
        locked.previous_token_valid_until = valid_until
        locked.token_hash = tokens.hash_secret(token)
        locked.token_created = timezone.now()
        locked.save(
            update_fields=[
                "previous_token_hash",
                "previous_token_valid_until",
                "token_hash",
                "token_created",
            ],
        )
    device.refresh_from_db()
    return token, valid_until


def finish_rotation(device: AgentDevice) -> None:
    """The agent stored the new token: forget the old one."""
    AgentDevice.objects.filter(pk=device.pk).update(
        previous_token_hash="",
        previous_token_valid_until=None,
    )


def revoke(device: AgentDevice) -> None:
    """Invalidate all tokens of ``device`` and close its connection.

    The account, its drives and all documents stay; the PC has to be paired
    again to reconnect.
    """
    AgentDevice.objects.filter(pk=device.pk).update(
        token_hash="",
        previous_token_hash="",
        previous_token_valid_until=None,
        revoked=timezone.now(),
        online=False,
    )
    device.refresh_from_db()
    from sources_windows_agent import presence

    transaction.on_commit(lambda: presence.disconnect(device.pk, revoked=True))
    logger.info("Revoked Windows agent %s", device.pk)


# --------------------------------------------------------------------------
# Shares
# --------------------------------------------------------------------------


def update_shares(
    device: AgentDevice,
    reported: Iterable[dict[str, Any]],
) -> list[AgentShare]:
    """Store the share list from ``hello``/``shares_changed``.

    New shares become ``pending``; shares the agent no longer reports are
    marked ``present=False`` (their drives stay). Returns all shares of the
    device.
    """
    now = timezone.now()
    seen: set[str] = set()
    with transaction.atomic():
        existing = {s.share_id: s for s in device.shares.select_for_update()}
        for entry in reported:
            share_id = str(entry.get("share_id") or "")[:128]
            if not share_id or share_id in seen:
                continue
            seen.add(share_id)
            share = existing.get(share_id) or AgentShare(
                device=device,
                share_id=share_id,
            )
            share.name = str(entry.get("name") or share_id)[:256]
            share.native_root = str(entry.get("native_root") or "")[:1024]
            share.file_system = str(entry.get("file_system") or "")[:32]
            recycle_bin = entry.get("recycle_bin")
            share.recycle_bin = recycle_bin if isinstance(recycle_bin, bool) else None
            _update_mode(share, entry)
            share.present = True
            share.last_reported = now
            share.save()
            existing[share_id] = share
        for share_id, share in existing.items():
            if share_id not in seen and share.present:
                share.present = False
                share.save(update_fields=["present"])
    return sorted(existing.values(), key=lambda s: (s.name, s.pk))


#: Modes an agent can report. Any other value counts as not reported.
REPORTABLE_MODES = {
    "read_only": SourceDrive.Mode.READ_ONLY,
    "upload_only": SourceDrive.Mode.UPLOAD_ONLY,
    "move_rename": SourceDrive.Mode.MOVE_RENAME,
    "move_rename_delete": SourceDrive.Mode.MOVE_RENAME_DELETE,
}


def _update_mode(share: AgentShare, entry: dict[str, Any]) -> None:
    # Empty: an agent that is not updated yet, or a newer one
    mode = str(REPORTABLE_MODES.get(str(entry.get("mode")), ""))
    if mode == SourceDrive.Mode.MOVE_RENAME_DELETE and not share.device.can_delete:
        mode = str(SourceDrive.Mode.MOVE_RENAME)
    uploads_allowed = (
        mode != SourceDrive.Mode.READ_ONLY
        if mode
        else entry.get("uploads_allowed") is True
    )
    if (share.mode, share.uploads_allowed) != (mode, uploads_allowed):
        share.mode = mode
        share.uploads_allowed = uploads_allowed
        _apply_mode(share)


def reported_mode(share: AgentShare) -> str:
    """The mode set on the PC."""
    if share.mode:
        return share.mode
    return (
        SourceDrive.Mode.UPLOAD_ONLY
        if share.uploads_allowed
        else SourceDrive.Mode.READ_ONLY
    )


def _apply_mode(share: AgentShare) -> None:
    """The user changed the setting on the PC: it decides the mode (#187).

    Only a change counts: after the update a folder may be read only although
    the PC allows uploads, because uploads were switched off on the server.
    """
    if share.drive_id is not None:
        SourceDrive.objects.filter(pk=share.drive_id).update(mode=reported_mode(share))


def _drive_name(share: AgentShare) -> str:
    from sources import naming

    return naming.unique_name(f"{share.name} ({share.device.account.name})")


def enable_share(
    share: AgentShare,
    *,
    name: str | None = None,
    short_name: str | None = None,
    rules: list[RuleSpec] | None = None,
) -> SourceDrive:
    """Index ``share``: create its drive (once) or reactivate it, and sync.

    ``rules=None`` copies the default path rules for a new drive.
    """
    from sources.serialisers import unique_short_name

    if not share.present:
        raise ShareMissing(share.share_id)
    with transaction.atomic():
        share = (
            # of=("self",): PostgreSQL refuses FOR UPDATE on the nullable
            # side of the outer join to ``drive`` (500 on enable, #153)
            AgentShare.objects.select_for_update(of=("self",))
            .select_related(
                "device__account",
                "drive",
            )
            .get(pk=share.pk)
        )
        drive = share.drive
        if share.device.account.removing or (drive is not None and drive.removing):
            raise BeingRemoved(share.share_id)
        if drive is None:
            drive_name = name or _drive_name(share)
            drive = source_services.create_drive(
                share.device.account,
                rules=[],
                kind=SourceDrive.Kind.OTHER,
                external_id=share.share_id,
                root_path="/",
                name=drive_name,
                short_name=short_name or unique_short_name(drive_name),
                mode=reported_mode(share),
            )
            share.drive = drive
            share.save(update_fields=["drive"])
            # after linking: native rules (D:\...) need the share's folder
            source_services.replace_rules(
                drive,
                source_services.DEFAULT_PATH_RULES if rules is None else rules,
            )
        elif not drive.active:
            drive.active = True
            drive.save(update_fields=["active"])
        share.state = AgentShare.State.ENABLED
        share.save(update_fields=["state", "drive"])
        source_services.queue_sync(drive)
        device_pk = share.device_id
        transaction.on_commit(lambda: _push_states(device_pk))
    return drive


def disable_share(share: AgentShare) -> None:
    """Stop indexing ``share``. The drive and its documents stay."""
    with transaction.atomic():
        share = AgentShare.objects.select_for_update().get(pk=share.pk)
        share.state = AgentShare.State.DISABLED
        share.save(update_fields=["state"])
        if share.drive_id:
            SourceDrive.objects.filter(pk=share.drive_id).update(active=False)
        device_pk = share.device_id
        transaction.on_commit(lambda: _push_states(device_pk))


def _push_states(device_pk: int) -> None:
    from sources_windows_agent import presence

    presence.push_states(device_pk)


def share_for_drive(drive: Any) -> AgentShare | None:
    """The share behind an agent drive (``None`` for unsaved or foreign drives)."""
    if getattr(drive, "pk", None) is None:
        return None
    return (
        AgentShare.objects.select_related("device", "device__account")
        .filter(drive_id=drive.pk)
        .first()
    )


def share_for_unsaved_drive(drive: Any) -> AgentShare | None:
    """The share an unsaved drive of the agent's account would index.

    Unsaved drives come from the rule preview and path test before a share
    is enabled: ``external_id`` is the share ID, the account is the PC's.
    """
    account_pk = getattr(getattr(drive, "account", None), "pk", None)
    share_id = getattr(drive, "external_id", None)
    if account_pk is None or not share_id:
        return None
    return (
        AgentShare.objects.select_related("device", "device__account")
        .filter(device__account_id=account_pk, share_id=share_id)
        .first()
    )


# --------------------------------------------------------------------------
# Connection state (called by the consumer)
# --------------------------------------------------------------------------


def update_trash_folder(device: AgentDevice, body: dict[str, Any]) -> None:
    """The trash folder in ``hello`` or ``shares_changed``."""
    device.trash_folder = str(body.get("trash_folder") or "")[:1024]
    device.save(update_fields=["trash_folder"])


def mark_connected(device: AgentDevice, hello: dict[str, Any]) -> list[AgentShare]:
    """Store what ``hello`` reports and mark the device online."""
    now = timezone.now()
    features = hello.get("features")
    device.features = (
        [str(f)[:64] for f in features[:64]] if isinstance(features, list) else []
    )
    device.save(update_fields=["features"])
    update_trash_folder(device, hello)
    shares = hello.get("shares")
    reported = update_shares(device, shares if isinstance(shares, list) else [])
    AgentDevice.objects.filter(pk=device.pk).update(
        hostname=str(hello.get("hostname") or device.hostname)[:256],
        os=str(hello.get("os") or "")[:256],
        agent_version=str(hello.get("agent_version") or "")[:64],
        protocol_version=1,
        update_required=False,
        online=True,
        paused=False,
        last_seen=now,
        connected_since=now,
    )
    return reported


def mark_update_required(device: AgentDevice, hello: dict[str, Any]) -> None:
    AgentDevice.objects.filter(pk=device.pk).update(
        agent_version=str(hello.get("agent_version") or "")[:64],
        update_required=True,
        online=False,
        last_seen=timezone.now(),
    )


def mark_heartbeat(device_pk: int, body: dict[str, Any]) -> None:
    stats = {
        key: body[key]
        for key in ("queued_changes", "hashing_pending")
        if isinstance(body.get(key), int)
    }
    AgentDevice.objects.filter(pk=device_pk).update(
        online=True,
        paused=body.get("paused") is True,
        last_seen=timezone.now(),
        stats=stats,
    )


def mark_disconnected(device_pk: int) -> None:
    AgentDevice.objects.filter(pk=device_pk).update(
        online=False,
        paused=False,
        last_seen=timezone.now(),
    )


def share_states(device: AgentDevice) -> list[dict[str, Any]]:
    """``welcome``/``shares_state`` entries: state, drive and mode per share.

    An updated agent takes over ``mode`` once, see the protocol.
    """
    result = []
    for share in device.shares.filter(present=True).select_related("drive"):
        entry: dict[str, Any] = {"share_id": share.share_id, "state": share.state}
        if share.state == AgentShare.State.ENABLED and share.drive_id:
            entry["drive_id"] = share.drive_id
        if share.drive is not None:
            entry["mode"] = share.drive.mode
        result.append(entry)
    return result


def share_hints(device: AgentDevice) -> dict[str, dict[str, list[str]]]:
    """Exclude rules per enabled share, so the agent can skip hashing."""
    from sources.models import PathRule

    hints: dict[str, dict[str, list[str]]] = {}
    for share in device.shares.filter(
        state=AgentShare.State.ENABLED,
        drive__isnull=False,
    ).select_related("drive"):
        excludes = list(
            share.drive.path_rules.filter(kind=PathRule.Kind.EXCLUDE).values_list(
                "expression",
                flat=True,
            ),
        )
        if excludes:
            hints[share.share_id] = {"exclude": excludes}
    return hints


@dataclass(frozen=True)
class ShareAccess:
    enabled: bool
    uploads_allowed: bool
    may_move: bool
    may_delete: bool


def share_access(device_pk: int, share_id: str) -> ShareAccess:
    """Whether the server may send requests for ``share_id`` of a device."""
    share = (
        AgentShare.objects.filter(device_id=device_pk, share_id=share_id)
        .select_related("drive")
        .first()
    )
    enabled = bool(
        share
        and share.present
        and share.state == AgentShare.State.ENABLED
        and share.drive is not None
        and share.drive.active,
    )
    delete = SourceDrive.Mode.MOVE_RENAME_DELETE
    return ShareAccess(
        enabled=enabled,
        uploads_allowed=enabled and share.uploads_allowed and share.drive.accepts_files,
        may_move=enabled
        and share.mode in {SourceDrive.Mode.MOVE_RENAME, delete}
        and share.drive.may_move,
        may_delete=enabled and share.mode == delete and share.drive.may_delete,
    )


def enabled_drives(device: AgentDevice) -> list[SourceDrive]:
    return list(
        SourceDrive.objects.filter(
            agent_share__device=device,
            agent_share__state=AgentShare.State.ENABLED,
            active=True,
        ),
    )
