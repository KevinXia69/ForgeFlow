"""Newline-delimited JSON transport and envelope validation for the executor.

These helpers never open a socket; callers pass a binary file-like object.  A
frame is one UTF-8 JSON object followed by ``\\n`` and must fit in
:data:`MAX_FRAME_BYTES`, including the newline.
"""

from __future__ import annotations

import json
import re
from typing import IO, Any

from forgeflow.recovery.failure import ERROR_CODES, failure_matches_error, failure_projection
from forgeflow.recovery.wire import MAX_FRAME_BYTES, encode_frame

SCHEMA_VERSION = 1
OPS = ("prepare", "apply", "status", "health", "reconcile", "product", "investigation")
PLAN_ID = re.compile(r"[a-f0-9]{64}")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")

_REASON = re.compile(r"[a-z0-9_:.;|-]{1,160}")
_ALLOWED_KEYS = {
    "prepare": frozenset({"schema_version", "op", "run_id", "request"}),
    "apply": frozenset({"schema_version", "op", "run_id", "plan_id", "approval"}),
    "status": frozenset({"schema_version", "op", "run_id", "plan_id"}),
    "reconcile": frozenset({"schema_version", "op", "run_id", "plan_id"}),
    "health": frozenset({"schema_version", "op"}),
    "product": frozenset({"schema_version", "op", "run_id", "action", "payload"}),
    "investigation": frozenset({"schema_version", "op", "run_id", "action", "payload"}),
}

class ProtocolError(Exception):
    """A fixed-code protocol failure with its safe-to-send details."""

    code: str
    status: int
    reason: str | None
    retryable: bool

    def __init__(
        self,
        code: str,
        status: int,
        reason: str | None = None,
        retryable: bool = False,
        failure: dict | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.reason = reason
        self.retryable = retryable
        self.failure = failure_projection(failure)

    def to_dict(self, op: str) -> dict[str, Any]:
        """Render the stable error envelope for ``op``."""
        return error_payload(op, self)


def _safe_reason(reason: str | None) -> str | None:
    if isinstance(reason, str) and _REASON.fullmatch(reason):
        return reason
    return None


def error_payload(op: str, error: ProtocolError) -> dict[str, Any]:
    """Build the stable wire response for a protocol error."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "ok": False,
        "op": op,
        "error": {
            "code": error.code,
            "status": error.status,
            "retryable": error.retryable,
            "reason": _safe_reason(error.reason),
        },
    }
    failure = failure_projection(error.failure)
    if op == "apply" and failure_matches_error(failure, code=error.code, status=error.status,
                                               reason=error.reason, retryable=error.retryable):
        payload["error"]["failure"] = failure
    return payload


def _reject_constant(value: str) -> None:
    # json.loads accepts NaN and Infinity by default; neither is valid JSON.
    raise ValueError(f"non-finite number: {value}")


def read_frame(stream: IO[bytes]) -> dict[str, Any]:
    """Read exactly one bounded JSON-object frame from ``stream``.

    Bytes after the first newline are left unread.  Rejections are ordered:
    oversized frame, missing newline, invalid UTF-8, invalid JSON, non-object.
    """
    raw = stream.readline(MAX_FRAME_BYTES + 1)
    if not isinstance(raw, bytes):
        raise ProtocolError("bad_request", 400)
    if len(raw) > MAX_FRAME_BYTES:
        raise ProtocolError("body_too_large", 413)
    if not raw.endswith(b"\n"):
        raise ProtocolError("bad_request", 400)
    try:
        text = raw[:-1].decode("utf-8")
    except UnicodeDecodeError:
        raise ProtocolError("bad_request", 400) from None
    try:
        body = json.loads(text, parse_constant=_reject_constant)
    except (TypeError, ValueError):
        raise ProtocolError("bad_request", 400) from None
    if not isinstance(body, dict):
        raise ProtocolError("bad_request", 400)
    return body


def write_frame(stream: IO[bytes], payload: dict[str, Any]) -> None:
    """Write one canonical, compact JSON frame, enforcing the byte limit."""
    try:
        frame = encode_frame(payload)
    except (TypeError, ValueError):
        raise ProtocolError("internal_error", 500) from None
    if len(frame) > MAX_FRAME_BYTES:
        raise ProtocolError("response_too_large", 500)
    stream.write(frame)


def validate_envelope(body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Validate and strip the common envelope from a request object.

    Returns the operation and the remaining operation-specific body.  Only the
    operation's declared keys are permitted; ``request`` internals are checked
    by the request validator, not here.
    """
    version = body.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ProtocolError("unsupported_schema_version", 400)
    op = body.get("op")
    if not isinstance(op, str) or op not in OPS:
        raise ProtocolError("unknown_operation", 404)
    if set(body) - _ALLOWED_KEYS[op]:
        raise ProtocolError("unknown_key", 400)
    if "run_id" in body:
        run_id = body["run_id"]
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
            raise ProtocolError("invalid_field", 400)
    if "plan_id" in body:
        plan_id = body["plan_id"]
        if not isinstance(plan_id, str) or not PLAN_ID.fullmatch(plan_id):
            raise ProtocolError("invalid_field", 400)
    if "approval" in body and body["approval"] is not None:
        if not isinstance(body["approval"], dict):
            raise ProtocolError("invalid_field", 400)
    if op == "product" and (not isinstance(body.get("action"), str)
                            or body.get("action") not in {"prepare", "decide", "authorize", "status", "cancel_unstarted", "artifact"}
                            or not isinstance(body.get("payload"), dict)):
        raise ProtocolError("invalid_field", 400)
    if op == "investigation" and (
            not isinstance(body.get("action"), str)
            or body.get("action") not in {"query", "validate", "prepare", "status", "finish"}
            or not isinstance(body.get("payload"), dict)):
        raise ProtocolError("invalid_field", 400)
    return op, {
        key: value for key, value in body.items() if key not in {"schema_version", "op"}
    }


def classify(op: str, reason: str) -> ProtocolError:
    """Map a recovery failure reason onto the closed executor error set."""
    spec = ERROR_CODES.get(reason)
    if spec is not None:
        code, status, retryable = spec
        return ProtocolError(code, status, reason=reason, retryable=retryable)
    if op == "prepare":
        return ProtocolError("plan_rejected", 422)
    return ProtocolError("execution_conflict", 409)
