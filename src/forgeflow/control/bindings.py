"""Server-side binding between an authenticated principal and an Odoo user."""
from __future__ import annotations

from .store import ControlStore


def bind_demo_workspace(store: ControlStore, *, principal_id: str, operator: str,
                        tenant_id: str) -> None:
    """Copy the designated sandbox operator's existing authority to a new browser."""
    with store.transaction() as cursor:
        bound = cursor.execute(
            "WITH template AS (SELECT b.tenant_id,b.odoo_user_id,b.role FROM control_odoo_bindings b "
            "JOIN control_principals p ON (p.id,p.tenant_id,p.role)=(b.principal_id,b.tenant_id,b.role) "
            "WHERE b.principal_id=%s AND b.tenant_id=%s), "
            "workspace AS (INSERT INTO control_principals(id,tenant_id,display_name,role) "
            "SELECT %s,tenant_id,'Demo workspace',role FROM template RETURNING id) "
            "INSERT INTO control_odoo_bindings(principal_id,tenant_id,odoo_user_id,role) "
            "SELECT workspace.id,template.tenant_id,template.odoo_user_id,template.role "
            "FROM workspace CROSS JOIN template RETURNING principal_id",
            (operator, tenant_id, principal_id)).fetchone()
        if bound is None:
            raise ValueError("demo_operator_unavailable")


def bind_odoo_user(store: ControlStore, *, principal_id: str, tenant_id: str,
                   odoo_user_id: int, role: str = "approver") -> None:
    if not principal_id or not tenant_id or int(odoo_user_id) <= 0:
        raise ValueError("invalid_binding")
    if role not in {"planner", "approver", "admin", "observer"}:
        raise ValueError("invalid_role")
    with store.transaction() as cursor:
        existing = cursor.execute(
            "SELECT tenant_id FROM control_odoo_bindings WHERE principal_id=%s",
            (principal_id,)).fetchone()
        if existing is not None and str(existing["tenant_id"]) != str(tenant_id):
            # The binding table is keyed by principal alone; moving a bound login
            # to another tenant would make principal_context ambiguous.
            raise ValueError("principal_tenant_conflict")
        cursor.execute(
            "INSERT INTO control_odoo_bindings(principal_id, tenant_id, odoo_user_id, role) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (principal_id) DO UPDATE SET "
            "tenant_id=EXCLUDED.tenant_id, odoo_user_id=EXCLUDED.odoo_user_id, role=EXCLUDED.role",
            (principal_id, tenant_id, int(odoo_user_id), role))
        cursor.execute(
            "INSERT INTO control_principals(id, tenant_id, display_name, role) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, id) DO UPDATE SET "
            "display_name=EXCLUDED.display_name, role=EXCLUDED.role",
            (principal_id, tenant_id, f"Odoo user {int(odoo_user_id)}", role))


def tenant_for_principal(store: ControlStore, *, principal_id: str) -> str | None:
    row = store.connection.execute(
        "SELECT tenant_id FROM control_odoo_bindings WHERE principal_id=%s",
        (principal_id,)).fetchone()
    value = str(row["tenant_id"]) if row else None
    store.connection.commit()
    return value


def role_for_principal(store: ControlStore, *, principal_id: str) -> str | None:
    row = store.connection.execute(
        "SELECT role FROM control_odoo_bindings WHERE principal_id=%s", (principal_id,)).fetchone()
    value = str(row["role"]) if row else None
    store.connection.commit()
    return value


def odoo_user_id_for(store: ControlStore, *, principal_id: str,
                     tenant_id: str) -> int | None:
    row = store.connection.execute(
        "SELECT odoo_user_id FROM control_odoo_bindings "
        "WHERE principal_id=%s AND tenant_id=%s", (principal_id, tenant_id)).fetchone()
    value = int(row["odoo_user_id"]) if row else None
    store.connection.commit()
    return value
