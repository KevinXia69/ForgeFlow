"""Environment-backed settings for the read-only ForgeFlow product API.

Error messages name the offending variable but never echo its value, and
``repr(Settings)`` hides the secret and the invite codes.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from ..model_providers import PROVIDER_PRESETS

DATA_ROOT_KEY = "FORGEFLOW_DATA_ROOT"
SECRET_KEY = "FORGEFLOW_SESSION_SECRET"
INVITE_KEY = "FORGEFLOW_INVITE_CODES"
LOCAL_OPERATOR_KEY = "FORGEFLOW_LOCAL_OPERATOR_PRINCIPAL"
DEMO_OPERATOR_KEY = "FORGEFLOW_DEMO_OPERATOR_PRINCIPAL"
TTL_KEY = "FORGEFLOW_SESSION_TTL_SEC"
SECURE_KEY = "FORGEFLOW_SECURE_COOKIE"
APPROVALS_KEY = "FORGEFLOW_APPROVALS_ROOT"
RUNNER_KEY = "FORGEFLOW_RUNNER_ENABLED"
KNOWLEDGE_KEY = "FORGEFLOW_KNOWLEDGE_ROOT"
DEPLOYMENT_KEY = "FORGEFLOW_DEPLOYMENT"
PUBLIC_RUNS_KEY = "FORGEFLOW_PUBLIC_RUNS"
TRUSTED_HOSTS_KEY = "FORGEFLOW_TRUSTED_HOSTS"
GENERATION_KEY = "FORGEFLOW_ENVIRONMENT_GENERATION"
REVIEW_MODEL_HOSTS_KEY = "FORGEFLOW_REVIEW_MODEL_HOSTS"
COOKIE_NAME = "ff_session"
DEFAULT_TTL_SEC = 12 * 60 * 60
MIN_SECRET_LEN = 32
MIN_INVITE_LEN = 16
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _host_parts(value: str) -> tuple[str, int | None] | None:
    """Parse an exact DNS/IP authority, never a URL or wildcard."""
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        return None
    try:
        parsed = urlsplit("//" + value)
        hostname, port = parsed.hostname, parsed.port
    except ValueError:
        return None
    if (not hostname or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment
            or (port is not None and not 0 < port < 65536)
            or re.fullmatch(r"[a-zA-Z0-9.:-]+", hostname) is None):
        return None
    return hostname.lower(), port


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated configuration shared by the auth and app modules."""

    data_root: Path = Path("./runs")
    session_secret: str = field(default="", repr=False)
    invite_codes: tuple[str, ...] = field(default=(), repr=False)
    session_ttl_sec: int = DEFAULT_TTL_SEC
    cookie_name: str = COOKIE_NAME
    secure_cookie: bool = True
    approvals_root: Path | None = None
    runner_enabled: bool = False
    knowledge_root: Path | None = None
    deployment: str = "local"
    public_runs: tuple[str, ...] = ()
    trusted_hosts: tuple[str, ...] = ()
    environment_generation: str | None = None
    review_model_hosts: tuple[str, ...] = ()
    local_operator: str = ""
    demo_operator: str = ""
    demo_tenant: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "data_root", Path(self.data_root).expanduser())
        knowledge = self.knowledge_root or (Path(__file__).resolve().parents[3])
        object.__setattr__(self, "knowledge_root", Path(knowledge).expanduser())
        root = self.approvals_root or (self.data_root.parent / "approvals")
        object.__setattr__(self, "approvals_root", Path(root).expanduser())
        object.__setattr__(self, "invite_codes", tuple(self.invite_codes))
        object.__setattr__(self, "public_runs", tuple(self.public_runs))
        object.__setattr__(self, "trusted_hosts", tuple(self.trusted_hosts))
        object.__setattr__(self, "review_model_hosts", tuple(
            str(host).strip().lower() for host in self.review_model_hosts if str(host).strip()
        ))
        if not all(_host_parts(host) is not None for host in self.review_model_hosts):
            raise ValueError(f"{REVIEW_MODEL_HOSTS_KEY} must contain exact hostnames or IPs.")
        if not isinstance(self.session_secret, str) or len(self.session_secret) < MIN_SECRET_LEN:
            raise ValueError(f"{SECRET_KEY} must be set to at least {MIN_SECRET_LEN} characters.")
        if self.local_operator and (self.deployment != "local" or
                not re.fullmatch(r"[0-9a-f]{26}", self.local_operator)):
            raise ValueError(f"{LOCAL_OPERATOR_KEY} requires a local operator principal.")
        if self.demo_operator and (self.deployment != "hosted" or not self.demo_tenant or
                not re.fullmatch(r"[0-9a-f]{26}", self.demo_operator)):
            raise ValueError(f"{DEMO_OPERATOR_KEY} requires a hosted demo operator and tenant.")
        if not all(
            isinstance(code, str) and len(code) >= MIN_INVITE_LEN
            for code in self.invite_codes
        ):
            raise ValueError(
                f"Every {INVITE_KEY} entry must be at least {MIN_INVITE_LEN} characters."
            )
        if type(self.session_ttl_sec) is not int or self.session_ttl_sec <= 0:
            raise ValueError(f"{TTL_KEY} must be a positive integer.")
        if not isinstance(self.secure_cookie, bool):
            raise ValueError(f"{SECURE_KEY} must be a boolean.")
        if self.deployment not in ("local", "review", "hosted"):
            raise ValueError(f"{DEPLOYMENT_KEY} must be local, review, or hosted.")
        if not all(
            isinstance(entry, str) and entry and entry != "**" for entry in self.public_runs
        ):
            raise ValueError(f"{PUBLIC_RUNS_KEY} entries must be run ids or '*'.")
        if not isinstance(self.cookie_name, str) or not self.cookie_name:
            raise ValueError("cookie_name must not be empty.")
        if self.deployment == "hosted":
            if (not isinstance(self.environment_generation, str)
                    or re.fullmatch(r"[0-9a-f]{32}", self.environment_generation) is None):
                raise ValueError(f"{GENERATION_KEY} must identify the initialized ERP generation.")
            if not self.secure_cookie:
                raise ValueError(f"{SECURE_KEY} must be true for hosted deployments.")
            if not self.trusted_hosts or not all(
                _host_parts(host) is not None for host in self.trusted_hosts
            ):
                raise ValueError(f"{TRUSTED_HOSTS_KEY} must contain exact hostnames or IPs.")
            if "*" in self.public_runs:
                raise ValueError(f"{PUBLIC_RUNS_KEY} cannot expose all runs when hosted.")
            object.__setattr__(self, "trusted_hosts", tuple(
                host.lower() for host in self.trusted_hosts
            ))

    def allows_review_model(self, base_url: str) -> bool:
        """Only administrator-approved model authorities are reachable in review."""
        if self.deployment == "local":
            return True
        try:
            parsed = urlsplit(base_url)
            host, port = parsed.hostname, parsed.port
        except ValueError:
            return False
        if (parsed.scheme != "https" or not isinstance(host, str) or not host or parsed.username
                or parsed.password or parsed.query or parsed.fragment):
            return False
        allowed_hosts = self.review_model_hosts
        if self.deployment == "hosted":
            official = tuple({urlsplit(url).hostname for preset in PROVIDER_PRESETS.values()
                              for url in preset["endpoints"].values() if url.startswith("https://")})
            if host.lower() in official and port in (None, 443):
                return True
        for entry in allowed_hosts:
            allowed = _host_parts(entry)
            if allowed is not None and host.lower() == allowed[0] and (
                    allowed[1] is None or port == allowed[1]):
                return True
        return False

    def allows_host(self, authority: str) -> bool:
        """Match a request Host against explicit hosts, including IPv4/IPv6."""
        candidate = _host_parts(authority)
        if candidate is None:
            return False
        for host in self.trusted_hosts:
            allowed = _host_parts(host)
            if allowed is not None and candidate[0] == allowed[0]:
                if allowed[1] is None or candidate[1] == allowed[1]:
                    return True
        return False


def create_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build validated settings from ``env`` (the process environment by default)."""
    source = os.environ if env is None else env
    codes = tuple(
        part.strip() for part in source.get(INVITE_KEY, "").split(",") if part.strip()
    )
    ttl_raw = source.get(TTL_KEY, "").strip()
    try:
        ttl = int(ttl_raw) if ttl_raw else DEFAULT_TTL_SEC
    except ValueError:
        raise ValueError(f"{TTL_KEY} must be a positive integer.") from None
    runner_raw = source.get(RUNNER_KEY, "").strip().lower()
    if not runner_raw or runner_raw in _FALSE:
        runner = False
    elif runner_raw in _TRUE:
        runner = True
    else:
        raise ValueError(f"{RUNNER_KEY} must be a boolean (true or false).")
    secure_raw = source.get(SECURE_KEY, "").strip().lower()
    if not secure_raw or secure_raw in _TRUE:
        secure = True
    elif secure_raw in _FALSE:
        secure = False
    else:
        raise ValueError(f"{SECURE_KEY} must be a boolean (true or false).")
    public_runs = tuple(
        part.strip() for part in source.get(PUBLIC_RUNS_KEY, "").split(",") if part.strip()
    )
    trusted_hosts = tuple(
        part.strip() for part in source.get(TRUSTED_HOSTS_KEY, "").split(",") if part.strip()
    )
    review_model_hosts = tuple(
        part.strip() for part in source.get(REVIEW_MODEL_HOSTS_KEY, "").split(",") if part.strip()
    )
    render_host = source.get("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if render_host and render_host not in trusted_hosts:
        trusted_hosts += (render_host,)
    return Settings(
        session_secret=source.get(SECRET_KEY, "").strip(),
        invite_codes=codes,
        local_operator=source.get(LOCAL_OPERATOR_KEY, "").strip(),
        demo_operator=source.get(DEMO_OPERATOR_KEY, "").strip(),
        demo_tenant=source.get("FORGEFLOW_CONTROL_TENANT_ID", "").strip(),
        data_root=Path(source.get(DATA_ROOT_KEY, "").strip() or "./runs"),
        session_ttl_sec=ttl,
        secure_cookie=secure,
        approvals_root=source.get(APPROVALS_KEY, "").strip() or None,
        runner_enabled=runner,
        knowledge_root=source.get(KNOWLEDGE_KEY, "").strip() or None,
        deployment=source.get(DEPLOYMENT_KEY, "").strip() or "local",
        public_runs=public_runs,
        trusted_hosts=trusted_hosts,
        environment_generation=source.get(GENERATION_KEY, "").strip() or None,
        review_model_hosts=review_model_hosts,
    )
