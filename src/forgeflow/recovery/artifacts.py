"""Plan identities, artifact names and source integrity shared by execution and legacy review."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from forgeflow.recovery.storage import read_json

PLAN_ID = re.compile(r"[a-f0-9]{64}")
ARTIFACTS = ("request", "snapshot", "blueprint", "plan", "change-set", "baseline", "binding")

# Existing durable plans bind the source files shipped with their own bundle.
LEGACY_RECOVERY_MODULES = (
    "service", "compiler", "readback", "scope_guard", "change_set", "journal", "odoo",
    "storage", "margin", "compatibility", "client", "index",
)
SPLIT_RECOVERY_MODULES = ("artifacts", "change_set_facts", "change_set_mapping", "change_set_documents")
RECOVERY_LAYOUTS = {
    1: LEGACY_RECOVERY_MODULES,
    2: LEGACY_RECOVERY_MODULES + SPLIT_RECOVERY_MODULES,
    3: LEGACY_RECOVERY_MODULES + SPLIT_RECOVERY_MODULES + ("wire",),
}
CURRENT_LAYOUT = max(RECOVERY_LAYOUTS)
CURRENT_RECOVERY_MODULES = RECOVERY_LAYOUTS[CURRENT_LAYOUT]


class RecoveryError(RuntimeError):
    pass


def verify_sources(bundle: Path):
    provenance = read_json(bundle / "provenance.json")
    files = provenance.get("files_sha256", {})
    if provenance.get("recovery_enabled") is not True or not files:
        raise RecoveryError("recovery_bundle_required")
    for name, expected in files.items():
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise RecoveryError("invalid_source_manifest")
        path = bundle / relative
        if path.is_symlink() or not path.is_file():
            raise RecoveryError("source_file_missing")
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise RecoveryError("source_bytes_changed")
    layout = provenance.get("recovery_source_layout", 1)
    if type(layout) is not int or layout not in RECOVERY_LAYOUTS:
        raise RecoveryError("invalid_source_manifest")
    modules = RECOVERY_LAYOUTS[layout]
    for name in set(CURRENT_RECOVERY_MODULES).difference(modules):
        source = Path("forgeflow/recovery") / f"{name}.py"
        if source.as_posix() in files or (bundle / source).exists():
            raise RecoveryError("invalid_source_manifest")
    required = {f"forgeflow/recovery/{name}.py" for name in modules}
    required.update({"recover.py", "forgeflow/approval.py", "forgeflow/contract.py",
                     "forgeflow/odoo_credentials.py"})
    required.update(f"forgeflow/executor/{name}.py" for name in
                    ("__init__", "bootstrap", "daemon", "handlers", "main", "peer", "protocol"))
    if not required <= files.keys():
        raise RecoveryError("incomplete_source_manifest")
    return provenance


def checked_id(value):
    if not isinstance(value, str) or not PLAN_ID.fullmatch(value):
        raise RecoveryError("invalid_plan_id")
    return value


def validate_retention_profile(value):
    if value is not None:
        from forgeflow.planning.retention import RETENTION_PROFILE

        if value != RETENTION_PROFILE:
            raise RecoveryError("invalid_retention_profile")
    return value


def verify_retention_binding(profile, plan):
    validate_retention_profile(profile)
    audit = plan.get("retention_refinement")
    if (profile is None and audit is not None) or (
        profile is not None and (not isinstance(audit, dict) or audit.get("profile") != profile)
    ):
        raise RecoveryError("retention_profile_binding_changed")
    if profile is not None:
        from forgeflow.planning.retention import validate_refinement_audit

        try:
            validate_refinement_audit(plan)
        except (KeyError, TypeError, ValueError):
            raise RecoveryError("retention_profile_binding_changed") from None
