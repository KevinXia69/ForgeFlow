"""HTTP bindings, approval, execution and reconciliation of Odoo 20 plans."""
from __future__ import annotations

import hmac
import logging
import os
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from ..control import bindings
from .auth import require_principal
from .odoo_access import odoo_access, open_control_store, plan_access, principal_context_for
from .settings import Settings

logger = logging.getLogger(__name__)


class Odoo20PlanRequest(BaseModel):
    purchase_order_id: int = Field(gt=0)
    replacement_goal: Literal["commitment", "receipt"] = "commitment"
    reason: str = Field(min_length=2, max_length=1000)


class Odoo20ApprovalRequest(BaseModel):
    expected_plan_version: int = Field(gt=0)
    expected_plan_digest: str = Field(min_length=64, max_length=64)
    expected_action_digest: str = Field(min_length=64, max_length=64)
    comment: str = Field(default="", max_length=1000)


class Odoo20ApplyRequest(BaseModel):
    idempotency_key: str = Field(min_length=2, max_length=160)


class Odoo20RevokeRequest(BaseModel):
    reason: str = Field(default="", max_length=500)


class Odoo20ReconcileRequest(BaseModel):
    idempotency_key: str = Field(default="", max_length=200)
    attention_id: str | None = Field(default=None, max_length=64)


class Odoo20BindingRequest(BaseModel):
    odoo_user_id: int = Field(gt=0)
    role: Literal["planner", "approver", "admin", "observer"] = "approver"
    admin_token: str = Field(min_length=1, max_length=512)


def _plan_response(prepared, task) -> dict[str, Any]:
    lines = prepared.facts.get("lines", [])
    return {"plan_id": prepared.plan_id, "exception_id": prepared.exception_id,
            "plan_hash": prepared.plan_hash, "snapshot_hash": prepared.snapshot_hash,
            "plan_version": prepared.plan_version, "expires_at": prepared.expires_at,
            "plan_digest": prepared.plan_digest, "action_digest": prepared.action_digest,
            "plan_state": prepared.plan_state, "facts": prepared.facts,
            "line_count": len(lines), "order": prepared.facts.get("order"), "lines": lines,
            "actions": list(prepared.actions), "action_count": len(prepared.actions),
            "task": {"attention": task.attention_state, "need": task.need_type,
                     "ticket_id": task.ticket_id}}


def install_odoo_plan_routes(app: FastAPI, settings: Settings) -> None:
    @app.get("/api/odoo20/binding")
    def get_odoo20_binding(uid: str = Depends(require_principal)) -> dict[str, Any]:
        store = open_control_store()
        if store is None:
            return {"bound": False, "role": None}
        try:
            tenant_id = bindings.tenant_for_principal(store, principal_id=uid)
            role = bindings.role_for_principal(store, principal_id=uid) if tenant_id else None
        finally:
            store.close()
        return {"bound": bool(tenant_id), "role": role}

    @app.post("/api/odoo20/binding")
    def bind_odoo20_user(body: Odoo20BindingRequest,
                         uid: str = Depends(require_principal)) -> dict[str, Any]:
        if settings.deployment == "review":
            raise HTTPException(status_code=403, detail="binding_review_read_only")
        configured = os.environ.get("FORGEFLOW_ODOO20_BINDING_ADMIN_TOKEN", "")
        if not configured or not hmac.compare_digest(configured, body.admin_token):
            raise HTTPException(status_code=403, detail="binding_admin_token_invalid")
        store = open_control_store()
        if store is None:
            raise HTTPException(status_code=503, detail="control_store_unavailable")
        tenant = os.environ.get("FORGEFLOW_CONTROL_TENANT_ID", "forgeflow-project")
        try:
            bindings.bind_odoo_user(store, principal_id=uid, tenant_id=tenant,
                           odoo_user_id=body.odoo_user_id, role=body.role)
        finally:
            store.close()
        return {"bound": True, "role": body.role}

    @app.post("/api/odoo20/plans")
    def create_odoo20_plan(body: Odoo20PlanRequest,
                           uid: str = Depends(require_principal)) -> dict[str, Any]:
        if settings.deployment == "review":
            raise HTTPException(status_code=403, detail="review_read_only")
        from ..integrations.odoo20 import Odoo20BusinessService
        from ..integrations.odoo20.adapter import NATIVE_AUTHORIZATION_ERRORS, Odoo20Error
        from ..superagent.engine import ControlEngine, TriggerConflict
        from ..superagent.plan_effects import ReplacementPreparationError, prepare_ticket_replacement
        from ..superagent.sources import admit_purchase_cancellation

        store, ctx, _actor, service, companies = odoo_access(
            uid, roles=("admin", "planner"))
        try:
            orders = service.adapter.search_read(
                "purchase.order", [("id", "=", body.purchase_order_id),
                    ("company_id", "in", list(companies))],
                ["id", "name", "company_id", "state", "date_approve", "write_date"], limit=1)
            if not orders:
                raise HTTPException(status_code=404, detail="purchase_order_not_found")
            order = orders[0]
            company_id = int(order["company_id"][0])
            service = Odoo20BusinessService(service.adapter.for_company(company_id))
            admission = admit_purchase_cancellation(
                ControlEngine(store), ctx, order=order, reason=body.reason,
                replacement_goal=body.replacement_goal, adapter=service.adapter)
            result = prepare_ticket_replacement(
                store, ctx, service, ticket_id=admission.ticket_id, order_id=body.purchase_order_id,
                replacement_goal=body.replacement_goal,
                name=f"Replacement purchase for PO {body.purchase_order_id}")
            prepared = result["prepared"]
            return {**_plan_response(prepared, result["task"]),
                    "plan_status": prepared.facts["replacement"]["status"]}
        except HTTPException:
            raise
        except ReplacementPreparationError as error:
            raise HTTPException(status_code=409, detail=error.code) from None
        except TriggerConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        except Odoo20Error as error:
            status = NATIVE_AUTHORIZATION_ERRORS.get(error.code, 503)
            raise HTTPException(status_code=status, detail=error.code if status != 503
                                else "odoo20_unavailable") from None
        except ValueError as error:
            if str(error) in {"legacy_cancellation_ambiguous", "plan_already_linked_to_another_ticket",
                              "purchase_observation_stale"}:
                raise HTTPException(status_code=409, detail=str(error)) from None
            logger.exception("Purchase cancellation preparation failed")
            raise HTTPException(status_code=503, detail="odoo20_unavailable") from None
        except Exception:
            logger.exception("Purchase cancellation preparation failed")
            raise HTTPException(status_code=503, detail="odoo20_unavailable") from None
        finally:
            store.close()

    @app.get("/api/odoo20/tasks")
    def list_odoo20_tasks(uid: str = Depends(require_principal)) -> list[dict[str, Any]]:
        from ..superagent.tasks import list_plan_tasks
        store = open_control_store()
        if store is None:
            return []
        try:
            ctx = principal_context_for(store, uid)
            return list_plan_tasks(store, tenant_id=ctx.tenant_id, principal_id=uid)
        finally:
            store.close()

    @app.post("/api/odoo20/plans/{plan_id}/approve")
    def approve_odoo20_plan(plan_id: int, body: Odoo20ApprovalRequest,
                            uid: str = Depends(require_principal)) -> dict[str, Any]:
        from ..integrations.odoo20.adapter import NATIVE_AUTHORIZATION_ERRORS, Odoo20Error

        if settings.deployment == "review":
            raise HTTPException(status_code=403, detail="review_read_only")
        store, ctx, _actor, service, linked = plan_access(
            uid, plan_id, roles=("admin", "approver"))
        try:
            from ..superagent.execution import approve_plan, request_execution

            approval = approve_plan(
                store, ctx, service, plan_id=plan_id, comment=body.comment,
                expected_review={"plan_version": body.expected_plan_version,
                                 "plan_digest": body.expected_plan_digest,
                                 "action_digest": body.expected_action_digest})
            task = {"attention": approval["attention"], "need": linked.need_type,
                    "ticket_id": linked.ticket_id}
            try:
                execution = request_execution(store, ctx, service, plan_id=plan_id)
            except PermissionError as error:
                execution = {"error": str(error)}
            return {"plan_id": plan_id, "decision_id": approval["decision_id"], "state": "approved",
                    "already_approved": approval["already_approved"],
                    "task": task, "execution": execution}
        except HTTPException:
            raise
        except Odoo20Error as error:
            raise HTTPException(
                status_code=NATIVE_AUTHORIZATION_ERRORS.get(error.code, 503),
                detail=error.code if error.code in NATIVE_AUTHORIZATION_ERRORS
                else "odoo20_unavailable") from None
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from None
        except LookupError:
            raise HTTPException(status_code=404, detail="plan_task_missing") from None
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        except Exception:
            raise HTTPException(status_code=503, detail="odoo20_unavailable") from None
        finally:
            store.close()

    @app.post("/api/odoo20/plans/{plan_id}/revoke")
    def revoke_odoo20_plan(plan_id: int, body: Odoo20RevokeRequest,
                           uid: str = Depends(require_principal)) -> dict[str, Any]:
        if settings.deployment == "review":
            raise HTTPException(status_code=403, detail="review_read_only")
        store, ctx, _actor, service, _linked = plan_access(
            uid, plan_id, roles=("admin", "approver"))
        try:
            from ..superagent.execution import revoke_approval

            return revoke_approval(store, ctx, service, plan_id=plan_id,
                                   reason=body.reason)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from None
        except LookupError:
            raise HTTPException(status_code=404, detail="plan_task_missing") from None
        except Exception:
            raise HTTPException(status_code=503, detail="odoo20_unavailable") from None
        finally:
            store.close()

    @app.post("/api/odoo20/plans/{plan_id}/reconcile")
    def reconcile_odoo20_plan(plan_id: int, body: Odoo20ReconcileRequest,
                              uid: str = Depends(require_principal)) -> dict[str, Any]:
        if settings.deployment == "review":
            raise HTTPException(status_code=403, detail="review_read_only")
        store, ctx, _actor, service, _linked = plan_access(
            uid, plan_id, roles=("admin", "approver", "planner"))
        try:
            from ..superagent.execution import reconcile_execution

            return reconcile_execution(store, ctx, service, plan_id=plan_id,
                                       idempotency_key=body.idempotency_key.strip(),
                                       attention_id=body.attention_id)
        except HTTPException:
            raise
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from None
        except LookupError as error:
            detail = "attention_missing" if error.args == ("attention_missing",) else "plan_task_missing"
            raise HTTPException(status_code=404, detail=detail) from None
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        except Exception:
            logger.exception("odoo20 reconcile failed")
            raise HTTPException(status_code=503, detail="odoo20_unavailable") from None
        finally:
            store.close()

    @app.post("/api/odoo20/plans/{plan_id}/apply")
    def apply_odoo20_plan(plan_id: int, body: Odoo20ApplyRequest,
                          uid: str = Depends(require_principal)) -> dict[str, Any]:
        from ..integrations.odoo20.adapter import NATIVE_AUTHORIZATION_ERRORS, Odoo20Error

        if settings.deployment == "review":
            raise HTTPException(status_code=403, detail="review_read_only")
        store, ctx, _actor, service, linked = plan_access(
            uid, plan_id, roles=("admin", "approver"))
        try:
            from ..superagent.execution import apply_plan_now

            applied, verified = apply_plan_now(store, ctx, service, task=linked)
        except HTTPException:
            raise
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from None
        except Odoo20Error as error:
            raise HTTPException(
                status_code=NATIVE_AUTHORIZATION_ERRORS.get(error.code, 503),
                detail=error.code if error.code in NATIVE_AUTHORIZATION_ERRORS
                else "odoo20_unavailable") from None
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        except Exception:
            raise HTTPException(status_code=503, detail="odoo20_unavailable") from None
        finally:
            store.close()
        return {"plan_id": plan_id, "state": "succeeded",
                "applied_state": applied.state,
                "verification": verified.status, "ticket_id": linked.ticket_id,
                "operations": [{"action_id": item.get("action_id"),
                                "state": item.get("state")}
                               for item in applied.actions],
                "checks": [{"code": c.code, "status": c.status} for c in verified.checks]}

    @app.get("/api/odoo20/plans/{plan_id}")
    def get_odoo20_plan(plan_id: int,
                        uid: str = Depends(require_principal)) -> dict[str, Any]:
        store, _ctx, _actor, service, linked = plan_access(uid, plan_id)
        try:
            prepared = service.load_prepared(plan_id)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from None
        except Exception:
            raise HTTPException(status_code=503, detail="odoo20_unavailable") from None
        finally:
            store.close()
        return _plan_response(prepared, linked)
