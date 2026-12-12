"""Signed browser workspaces and compatibility sessions with durable revocation."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request, Response

from .settings import Settings, _host_parts

UID = re.compile(r"[0-9a-f]{26}")
#: The account session cookie is separate from the legacy invite cookie.
ACCOUNT_COOKIE = "forgeflow_account"
MAX_COOKIE_LEN = 4096
Now = datetime | float | int | None


class InvalidInviteCode(ValueError):
    """The supplied invite code matches no configured code."""


def _session_token_hash(value: str) -> str:
    # The signature's equivalent base64 padding must not create a second token
    # identity that evades revocation. The signed payload is exact HMAC input.
    return hashlib.sha256(value.partition(".")[0].encode()).hexdigest()


class InviteSessionRevocations:
    """Store only revoked token hashes until their signed expiry.

    Connections are per operation so HTTP threads and API workers share the
    same SQLite transaction boundary. Removing an expired row never revives a
    session: signature verification rejects its expiry first.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._connection() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS revoked_sessions ("
                               "token_hash TEXT PRIMARY KEY, expires_at INTEGER NOT NULL)")
            connection.execute("CREATE INDEX IF NOT EXISTS revoked_expiry "
                               "ON revoked_sessions(expires_at)")
            connection.execute("DELETE FROM revoked_sessions WHERE expires_at <= ?", (_epoch(None),))
        path.chmod(0o600)

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def revoked(self, value: str) -> bool:
        with self._connection() as connection:
            row = connection.execute("SELECT 1 FROM revoked_sessions WHERE token_hash=?",
                                     (_session_token_hash(value),)).fetchone()
        return row is not None

    def revoke(self, settings: Settings, value: str | None, *, audience: str) -> None:
        if verify_cookie(settings, value, audience=audience) is None:
            return
        payload = json.loads(_decode(value.split(".", 1)[0]))
        with self._connection() as connection:
            connection.execute("DELETE FROM revoked_sessions WHERE expires_at <= ?", (_epoch(None),))
            connection.execute("INSERT OR IGNORE INTO revoked_sessions(token_hash, expires_at) "
                               "VALUES (?, ?)",
                               (_session_token_hash(value), payload["exp"]))


def end_browser_session(request: Request, response: Response) -> Response:
    """Revoke both supported cookies; repeated logout is harmless.

    The response confirms logout only after durable revocation succeeds. A
    storage failure leaves the browser able to retry instead of claiming that
    deleting a cookie invalidated an otherwise reusable server session.
    """
    settings = request.app.state.settings
    expected = request.headers.get("x-forgeflow-workspace")
    if expected is not None:
        principal = optional_principal(request)
        if principal is not None and expected != workspace_scope(settings, principal):
            # A stale tab must not revoke the replacement identity's cookie.
            # Missing/expired identity still permits idempotent cookie cleanup.
            raise HTTPException(status_code=409, detail="workspace_changed",
                                headers={"X-ForgeFlow-Workspace-Changed": "1"})
    accounts = getattr(request.app.state, "accounts", None)
    if accounts is not None:
        accounts.logout(request.cookies.get(ACCOUNT_COOKIE))
    revocations = getattr(request.app.state, "invite_revocations", None)
    if revocations is not None:
        try:
            revocations.revoke(settings, request.cookies.get(settings.cookie_name),
                               audience=request.headers.get("host") or request.url.netloc)
        except (sqlite3.Error, OSError):
            raise HTTPException(status_code=503, detail="session_revocation_unavailable") from None
    response.delete_cookie(settings.cookie_name, path="/", secure=settings.secure_cookie,
                           httponly=True, samesite="lax")
    response.delete_cookie(ACCOUNT_COOKIE, path="/", secure=settings.secure_cookie,
                           httponly=True, samesite="strict")
    response.status_code = 204
    return response


def _epoch(now: Now) -> int:
    if now is None:
        return int(time.time())
    return int(now.timestamp()) if isinstance(now, datetime) else int(now)


def session_expiry(settings: Settings, *, now: Now = None) -> int:
    """Return the absolute expiry stamped into a newly issued session."""
    return _epoch(now) + settings.session_ttl_sec


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode(value: str) -> bytes | None:
    if not value or len(value) > MAX_COOKIE_LEN:
        return None
    try:
        return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except ValueError:
        return None


def _matches(settings: Settings, invite_code: str) -> bool:
    if not isinstance(invite_code, str):
        return False
    candidate = hashlib.sha256(invite_code.encode()).digest()
    matched = False
    for configured in settings.invite_codes:  # compare every code, never stop early
        expected = hashlib.sha256(configured.encode()).digest()
        matched |= hmac.compare_digest(candidate, expected)
    return matched


def invite_principal_id(settings: Settings, invite_code: str) -> str:
    code_digest = hashlib.sha256(invite_code.encode()).hexdigest()
    message = f"uid:{code_digest}".encode("ascii")
    return hmac.new(
        settings.session_secret.encode(), message, hashlib.sha256
    ).hexdigest()[:26]


def _signature(settings: Settings, payload: str) -> bytes:
    return hmac.new(
        settings.session_secret.encode(), payload.encode(), hashlib.sha256
    ).digest()


def _sign(settings: Settings, claims: dict[str, object]) -> str:
    payload = _encode(json.dumps(claims, separators=(",", ":")).encode("ascii"))
    return f"{payload}.{_encode(_signature(settings, payload))}"


def _browser_scope(settings: Settings) -> str:
    # A configuration change retires the old authority without publishing the
    # server's demo template principal or internal tenant in browser cookies.
    material = json.dumps([settings.deployment, settings.local_operator, settings.demo_tenant,
                           settings.demo_operator, settings.environment_generation]).encode()
    return hmac.new(settings.session_secret.encode(), material, hashlib.sha256).hexdigest()


def new_workspace_cookie(settings: Settings, audience: str, uid: str) -> str:
    return _sign(settings, {"v": 2, "uid": uid, "scope": _browser_scope(settings),
                            "aud": audience, "exp": session_expiry(settings),
                            "sid": secrets.token_hex(16)})


def local_workspace_request(request: Request, *, opening: bool = False) -> bool:
    """The installer publishes this API on loopback. Never accept a proxied operator."""
    authority = request.headers.get("host", "")
    host = _host_parts(authority)
    if not host or host[0] not in {"localhost", "127.0.0.1", "::1"}:
        return False
    if any(key in request.headers for key in ("forwarded", "x-forwarded-for", "x-forwarded-host")):
        return False
    origin = request.headers.get("origin")
    if opening or origin is not None:
        return origin == f"{request.url.scheme}://{authority}"
    return True


def issue_cookie(
    settings: Settings, invite_code: str, *, now: Now = None, audience: str | None = None,
) -> str:
    """Return a signed ``payload.signature`` cookie for a valid invite code."""
    if not _matches(settings, invite_code):
        raise InvalidInviteCode("invite code is not valid")
    claims: dict[str, object] = {
        "v": 1,
        "uid": invite_principal_id(settings, invite_code),
        "exp": session_expiry(settings, now=now),
        "sid": secrets.token_hex(16),
    }
    if isinstance(audience, str) and audience:
        claims["aud"] = audience[:255]
    return _sign(settings, claims)


def _verified_claims(
    settings: Settings, value: str | None, *, now: Now = None, audience: str | None = None,
) -> dict | None:
    if not isinstance(value, str) or len(value) > MAX_COOKIE_LEN:
        return None
    payload, separator, signature = value.partition(".")
    if not separator or not payload or not signature:
        return None
    supplied = _decode(signature)
    if supplied is None or not hmac.compare_digest(_signature(settings, payload), supplied):
        return None
    raw = _decode(payload)
    if raw is None:
        return None
    try:
        claims: Any = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(claims, dict) or type(claims.get("v")) is not int or claims["v"] not in (1, 2):
        return None
    uid = claims.get("uid")
    expiry = claims.get("exp")
    if not isinstance(uid, str) or UID.fullmatch(uid) is None:
        return None
    if type(expiry) is not int or expiry <= _epoch(now):
        return None
    recorded_audience = claims.get("aud")
    if audience is not None:
        if not isinstance(recorded_audience, str) or not hmac.compare_digest(
            recorded_audience, audience[:255]
        ):
            return None
    elif recorded_audience is not None:
        return None
    if claims["v"] == 2:
        if not audience or claims.get("scope") != _browser_scope(settings):
            return None
        if settings.local_operator and uid != settings.local_operator:
            return None
    else:
        # Rotating an invite also invalidates existing cookies issued with it.
        active = False
        for invite_code in settings.invite_codes:
            active |= hmac.compare_digest(uid, invite_principal_id(settings, invite_code))
        if not active:
            return None
    return claims


def verify_cookie(
    settings: Settings, value: str | None, *, now: Now = None, audience: str | None = None,
) -> str | None:
    claims = _verified_claims(settings, value, now=now, audience=audience)
    return claims["uid"] if claims else None


def optional_principal(request: Request) -> str | None:
    """Prefer existing accounts and honor only browser cookies valid for this host."""
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        return None
    accounts = getattr(request.app.state, "accounts", None)
    if accounts is not None:
        verified = accounts.verify_session(request.cookies.get(ACCOUNT_COOKIE))
        if verified is not None:
            account, _session_id = verified
            return account.principal_id
    value = request.cookies.get(settings.cookie_name)
    host = request.headers.get("host") or request.url.netloc
    claims = _verified_claims(settings, value, audience=host) if value else None
    if not claims or (accounts is not None and claims["v"] == 1):
        return None
    if claims["v"] == 2 and settings.local_operator and not local_workspace_request(request):
        return None
    revocations = getattr(request.app.state, "invite_revocations", None)
    if revocations is not None:
        try:
            if revocations.revoked(value):
                return None
        except (sqlite3.Error, OSError):
            return None  # An unavailable denylist must not restore revoked access.
    if claims["v"] == 2:
        request.state.browser_workspace = True
    return claims["uid"]


def workspace_scope(settings: Settings, uid: str) -> str:
    material = f"{settings.deployment}\0{settings.data_root.resolve()}\0{uid}"
    return hmac.new(settings.session_secret.encode(), material.encode(), hashlib.sha256).hexdigest()


def require_principal(request: Request) -> str:
    """Accept any established browser workspace, including the unbound landing page."""
    uid = optional_principal(request)
    if uid is None:
        raise HTTPException(status_code=401, detail="authentication required")
    expected = request.headers.get("x-forgeflow-workspace")
    # Native EventSource cannot attach a custom header to the progress subscription.
    if expected is None and request.method == "GET" and request.url.path.endswith("/events"):
        expected = request.query_params.get("workspace_scope")
    if expected is not None and expected != workspace_scope(request.app.state.settings, uid):
        raise HTTPException(status_code=409, detail="workspace_changed",
                            headers={"X-ForgeFlow-Workspace-Changed": "1"})
    return uid


def public_workspace(request: Request) -> bool:
    """A browser workspace has product access, not deployment operator authority."""
    return (getattr(request.state, "browser_workspace", False)
            and not request.app.state.settings.local_operator)
