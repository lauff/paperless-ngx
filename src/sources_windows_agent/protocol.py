"""Wire format of protocol v1 (``_fork/WINDOWS_AGENT_PROTOCOL.md``).

Pure helpers without Django or I/O, shared by the consumer, the bridge and
the simulated agent.
"""

from __future__ import annotations

import json
import struct
import uuid
from typing import Any

VERSION = 1
#: Largest JSON text frame.
MAX_TEXT_BYTES = 1024 * 1024
#: Largest payload of one binary chunk.
MAX_CHUNK = 256 * 1024
#: Credit a receiver grants implicitly with ``download``/``upload_ready``.
INITIAL_CREDIT = 1024 * 1024
#: Stream id (16 bytes) + seq (uint32 big endian).
HEADER = struct.Struct(">16sI")

# Message types
HELLO = "hello"
WELCOME = "welcome"
HEARTBEAT = "heartbeat"
HEARTBEAT_ACK = "heartbeat_ack"
SHARES_CHANGED = "shares_changed"
SHARES_STATE = "shares_state"
CHANGES_AVAILABLE = "changes_available"
LIST = "list"
LIST_RESULT = "list_result"
CHANGES = "changes"
CHANGES_RESULT = "changes_result"
STAT = "stat"
STAT_RESULT = "stat_result"
DOWNLOAD = "download"
UPLOAD = "upload"
UPLOAD_READY = "upload_ready"
UPLOAD_RESULT = "upload_result"
LIST_FOLDER = "list_folder"
LIST_FOLDER_RESULT = "list_folder_result"
MOVE = "move"
MOVE_RESULT = "move_result"
DELETE = "delete"
DELETE_RESULT = "delete_result"
FIND_DELETED = "find_deleted"
FIND_DELETED_RESULT = "find_deleted_result"
RESTORE = "restore"
RESTORE_RESULT = "restore_result"
PURGE = "purge"
PURGE_RESULT = "purge_result"
STREAM_START = "stream_start"
STREAM_END = "stream_end"
STREAM_CREDIT = "stream_credit"
STREAM_CANCEL = "stream_cancel"
CONFIGURE = "configure"
CONFIGURE_ACK = "configure_ack"
ROTATE_TOKEN = "rotate_token"
ROTATE_ACK = "rotate_ack"
REVOKED = "revoked"
ERROR = "error"

#: Requests the server may send on behalf of an adapter (bridge → agent).
#: There is deliberately no type that overwrites a file or changes its content.
SERVER_REQUESTS = frozenset(
    {
        LIST,
        CHANGES,
        STAT,
        LIST_FOLDER,
        DOWNLOAD,
        UPLOAD,
        MOVE,
        DELETE,
        FIND_DELETED,
        RESTORE,
        PURGE,
        CONFIGURE,
    },
)
#: Requests that need the share to be enabled on the server.
SHARE_REQUESTS = SERVER_REQUESTS - {CONFIGURE}
#: Requests that change an existing file; the mode of the share must allow them.
MOVE_REQUESTS = frozenset({MOVE, DELETE, RESTORE, PURGE})
#: Stream control messages the bridge may send while a stream is open.
SERVER_STREAM_MESSAGES = frozenset({STREAM_CREDIT, STREAM_CANCEL, STREAM_END})
#: Answers that keep a request open (more messages follow).
INTERIM_REPLIES = frozenset({STREAM_START, UPLOAD_READY, STREAM_CREDIT})

# Error codes
NOT_FOUND = "not_found"
CHANGED = "changed"
ACCESS_DENIED = "access_denied"
OUTSIDE_SHARE = "outside_share"
SHARE_UNKNOWN = "share_unknown"
BUSY = "busy"
NO_SPACE = "no_space"
UPLOAD_NOT_ALLOWED = "upload_not_allowed"
HASH_MISMATCH = "hash_mismatch"
INVALID_REQUEST = "invalid_request"
NAME_TAKEN = "name_taken"
LOCKED = "locked"
MODE_NOT_ALLOWED = "mode_not_allowed"
OTHER_VOLUME = "other_volume"
REFUSED = "refused"

# Reasons of ``delete``
REASON_MOVED = "moved"
REASON_UNDO_UPLOAD = "undo_upload"
REASON_IDENTICAL = "identical"
REASON_DOCUMENT = "document"

# Places of deleted files (``location``)
RECYCLE_BIN = "recycle_bin"
TRASH_FOLDER = "trash_folder"
DELETED = "deleted"

#: Feature of agents that know ``identical``, ``document``, ``find_deleted``,
#: ``restore`` and ``purge``.
FEATURE_DELETE = "delete"

# Close codes
CLOSE_PROTOCOL_ERROR = 4400
CLOSE_UNAUTHORIZED = 4401
CLOSE_REPLACED = 4409
CLOSE_UNSUPPORTED_VERSION = 4426
CLOSE_TOO_MANY_CONNECTS = 4429
CLOSE_SHUTDOWN = 1001


class ProtocolError(ValueError):
    """A frame that violates the protocol (answered with close ``4400``)."""


def new_id() -> str:
    return str(uuid.uuid4())


def envelope(
    type_: str,
    body: dict[str, Any] | None = None,
    *,
    reply_to: str | None = None,
    id_: str | None = None,
) -> dict[str, Any]:
    return {
        "v": VERSION,
        "type": type_,
        "id": id_ or new_id(),
        "reply_to": reply_to,
        "body": body or {},
    }


def error(
    reply_to: str,
    code: str,
    message: str = "",
    retry_after: int | None = None,
) -> dict[str, Any]:
    return envelope(
        ERROR,
        {"code": code, "message": message, "retry_after": retry_after},
        reply_to=reply_to,
    )


def dumps(message: dict[str, Any]) -> str:
    return json.dumps(message, separators=(",", ":"), ensure_ascii=False)


def loads(text: str) -> dict[str, Any]:
    """Parse and check a text frame (size, JSON object, version, type, id)."""
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise ProtocolError("text frame too large")
    try:
        message = json.loads(text)
    except ValueError as exc:
        raise ProtocolError("invalid JSON") from exc
    if not isinstance(message, dict):
        raise ProtocolError("message is no JSON object")
    if message.get("v") != VERSION:
        raise ProtocolError("unsupported envelope version")
    if not isinstance(message.get("type"), str) or not message["type"]:
        raise ProtocolError("missing type")
    if not isinstance(message.get("id"), str) or not message["id"]:
        raise ProtocolError("missing id")
    reply_to = message.get("reply_to")
    if reply_to is not None and not isinstance(reply_to, str):
        raise ProtocolError("invalid reply_to")
    body = message.get("body")
    if body is None:
        message["body"] = {}
    elif not isinstance(body, dict):
        raise ProtocolError("body is no JSON object")
    return message


def stream_id_of(message: dict[str, Any]) -> str | None:
    """The stream a stream message belongs to: ``body.stream_id`` or ``reply_to``."""
    value = message.get("body", {}).get("stream_id") or message.get("reply_to")
    return value if isinstance(value, str) else None


def encode_chunk(stream_id: str, seq: int, payload: bytes) -> bytes:
    if len(payload) > MAX_CHUNK:
        msg = "chunk payload too large"
        raise ValueError(msg)
    return HEADER.pack(uuid.UUID(stream_id).bytes, seq) + payload


def decode_chunk(frame: bytes) -> tuple[str, int, bytes]:
    """``(stream id, seq, payload)`` of a binary frame."""
    if len(frame) < HEADER.size or len(frame) > HEADER.size + MAX_CHUNK:
        raise ProtocolError("invalid binary frame size")
    raw_id, seq = HEADER.unpack_from(frame)
    return str(uuid.UUID(bytes=raw_id)), seq, frame[HEADER.size :]
