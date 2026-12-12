"""Build a super-agent tenant context from the shared principal bindings."""
from __future__ import annotations

from ..control.bindings import (
    bind_odoo_user,
    odoo_user_id_for,
    role_for_principal,
    tenant_for_principal,
)
from ..control.store import ControlStore

__all__ = ["bind_odoo_user", "odoo_user_id_for", "principal_context", "role_for_principal", "tenant_for_principal"]


def principal_context(store: ControlStore, *, principal_id: str):
    """Resolve an authenticated principal into a server-derived tenant context.

    The role and tenant come from the control store binding, never from the
    request.  A principal with no binding gets no context at all.
    """
    from .identity import ObjectScope, Role, TenantContext

    row = store.connection.execute(
        "SELECT b.tenant_id, b.role, t.policy_version "
        "FROM control_odoo_bindings b JOIN control_tenants t ON t.id=b.tenant_id "
        "WHERE b.principal_id=%s", (principal_id,)).fetchone()
    store.connection.commit()
    if row is None:
        return None
    try:
        role = Role(str(row["role"]))
    except ValueError:
        return None
    return TenantContext(str(row["tenant_id"]), principal_id, frozenset({role}),
                         int(row["policy_version"]), ObjectScope.all_objects())
