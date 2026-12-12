"""Resolve the authenticated tenant, ERP user and company before HTTP business operations."""

import os

from fastapi import HTTPException

from ..control import bindings
from ..control import store as control_store


def odoo_service():
    from ..integrations.odoo20 import Odoo20Adapter, Odoo20BusinessService, Odoo20Config
    names = ("FORGEFLOW_ODOO20_URL", "FORGEFLOW_ODOO20_DB",
             "FORGEFLOW_ODOO20_LOGIN", "FORGEFLOW_ODOO20_PASSWORD")
    if not all(os.environ.get(name) for name in names):
        raise HTTPException(status_code=503, detail="odoo20_unavailable")
    adapter = Odoo20Adapter(Odoo20Config(
        os.environ[names[0]], os.environ[names[1]],
        os.environ[names[2]], os.environ[names[3]]))
    return Odoo20BusinessService(adapter)


def bound_company_ids(uid: str, adapter) -> tuple[int, ...]:
    """Resolve a bound principal's companies; a failed lookup grants no scope."""
    store = None
    try:
        store = open_control_store()
        if store is None:
            raise HTTPException(status_code=503, detail="odoo_company_scope_unavailable")
        ctx = principal_context_for(store, uid)
        odoo_user_id = bindings.odoo_user_id_for(
            store, principal_id=uid, tenant_id=ctx.tenant_id)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="odoo_company_scope_unavailable") from None
    finally:
        if store is not None:
            store.close()
    if odoo_user_id is None:
        raise HTTPException(status_code=403, detail="odoo_company_scope_missing")
    try:
        companies = adapter.user_company_ids(odoo_user_id)
    except Exception:  # noqa: BLE001 - an unavailable scope is not a wildcard
        raise HTTPException(status_code=503, detail="odoo_company_scope_unavailable") from None
    if not companies:
        raise HTTPException(status_code=403, detail="odoo_company_scope_missing")
    return companies


def odoo_access(uid: str, *, roles: tuple[str, ...] = ()):
    """Resolve server-owned identity and company authority before ERP access."""

    try:
        store, ctx = require_context(uid)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="control_store_unavailable") from None
    try:
        if roles and not {role.value for role in ctx.roles}.intersection(roles):
            raise HTTPException(status_code=403, detail="odoo20_role_denied")
        actor = bindings.odoo_user_id_for(store, principal_id=uid, tenant_id=ctx.tenant_id)
        if actor is None:
            raise HTTPException(status_code=403, detail="odoo20_approval_binding_required")
        service = odoo_service()
        try:
            companies = service.adapter.user_company_ids(actor)
        except Exception:
            raise HTTPException(status_code=503, detail="odoo_company_scope_unavailable") from None
        if not companies:
            raise HTTPException(status_code=403, detail="odoo_company_scope_missing")
        return store, ctx, actor, service, companies
    except HTTPException:
        store.close()
        raise
    except Exception:
        store.close()
        raise HTTPException(status_code=503, detail="odoo_company_scope_unavailable") from None


def plan_access(uid: str, plan_id: int, *, roles: tuple[str, ...] = ()):
    """A guessed ERP id grants neither another tenant's facts nor writes."""
    from ..integrations.odoo20 import Odoo20BusinessService
    from ..superagent.tasks import plan_task

    store, ctx, actor, service, companies = odoo_access(uid, roles=roles)
    try:
        linked = plan_task(store, tenant_id=ctx.tenant_id, plan_id=plan_id)
        if linked is None:
            raise HTTPException(status_code=404, detail="plan_task_missing")
        rows = service.adapter.search_read(
            "forgeflow.recovery_plan", [("id", "=", int(plan_id)),
                ("company_id", "in", list(companies)),
                ("tenant_ref", "in", [f"{ctx.tenant_id}:company:{company}"
                                       for company in companies])],
            ["id", "company_id", "tenant_ref"], limit=1)
        if not rows:
            raise HTTPException(status_code=404, detail="recovery_plan_not_found")
        company_id = int(rows[0]["company_id"][0])
        if rows[0]["tenant_ref"] != f"{ctx.tenant_id}:company:{company_id}":
            raise HTTPException(status_code=404, detail="recovery_plan_not_found")
        scoped = Odoo20BusinessService(service.adapter.for_company(company_id))
        return store, ctx, actor, scoped, linked
    except HTTPException:
        store.close()
        raise
    except Exception:
        store.close()
        raise HTTPException(status_code=503, detail="odoo20_unavailable") from None


def open_control_store():
    url = os.environ.get("FORGEFLOW_CONTROL_DATABASE_URL", "")
    if not url:
        return None
    store = control_store.ControlStore(url)
    try:
        store.migrate()
    except Exception:
        store.close()
        raise
    return store


def principal_context_for(store, principal_id: str):
    """Resolve the authenticated principal into a server-derived context."""
    from ..superagent.bindings import principal_context

    ctx = principal_context(store, principal_id=principal_id)
    if ctx is None:
        raise HTTPException(status_code=403, detail="tenant_binding_required")
    return ctx


def require_context(uid: str):
    store = open_control_store()
    if store is None:
        raise HTTPException(status_code=503, detail="control_store_unavailable")
    try:
        return store, principal_context_for(store, uid)
    except Exception:
        store.close()
        raise
