"""Dispatcher handlers for the plan half of a persistent recovery chain.

The chain is driven entirely by durable effects: ``prepare_plan`` turns an
investigated exception into a solved, approval-bound Odoo plan; a separate
approval command records the decision; ``apply_approved_plan`` executes exactly
that approved plan atomically; ``verify_execution`` reads the ERP independently
and closes the ticket only when every verification layer passes.

Nothing here trusts a previous step's optimistic return value.  The apply
handler re-loads the plan and requires the approval's execution identity; the
verify handler never reads the executor's ``succeeded`` flag as proof.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

from ..integrations.odoo20.adapter import NATIVE_AUTHORIZATION_ERRORS, Odoo20Error
from ..integrations.odoo20.business import Odoo20BusinessService, PlanPreparationError
from ..integrations.odoo20.procurement import (
    ProcurementError,
    collect_replacement_cases,
)
from ..planning.actions import ActionCompileError
from ..planning.replacement import plan_to_dict, replacement_actions
from .contracts import TERMINAL_TICKET_STATES, EffectKind, TicketState, normalize_ticket_state
from .engine import StateTransitionRejected
from .manufacturing import ManufacturingPlanError, prepare_manufacturing_plan
from .store import ControlStore
from .tasks import link_plan_to_ticket, plan_task


def _linked_plan(store: ControlStore, tenant_id: str,
                 ticket_id: str) -> dict[str, Any] | None:
    row = store.connection.execute(
        "SELECT l.plan_id, a.id AS attention_id, a.state AS attention_state "
        "FROM control_odoo_plan_links l "
        "JOIN control_attentions a ON a.id=l.attention_id AND a.tenant_id=l.tenant_id "
        "WHERE l.tenant_id=%s AND l.ticket_id=%s ORDER BY l.created_at DESC LIMIT 1",
        (tenant_id, ticket_id)).fetchone()
    store.connection.commit()
    if row is None:
        return None
    return {"plan_id": int(row["plan_id"]), "attention_id": str(row["attention_id"]),
            "attention_state": str(row["attention_state"])}


def _linked_plan_id(store: ControlStore, tenant_id: str, ticket_id: str) -> int | None:
    linked = _linked_plan(store, tenant_id, ticket_id)
    return int(linked["plan_id"]) if linked else None


class ReplacementPreparationError(ValueError):
    """A bounded preparation refusal shared by the dispatcher and the workbench."""

    def __init__(self, code: str, message: str, *, need: str = "failure",
                 detail: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.message = message
        self.need = need
        self.detail = detail or {}


def prepare_replacement_plan(business: Odoo20BusinessService, *, order_id: int,
                             tenant_id: str, name: str | None = None,
                             replacement_goal: str = "commitment",
                             time_limit_seconds: float = 10.0, ticket_id: str = "",
                             previous_plan_id: int = 0) -> dict[str, Any]:
    """Solve and prepare one replacement plan for every product on the order.

    Both the ``prepare_plan`` effect and the workbench API call this, so an
    operator's button and the dispatcher cannot produce different plans from the
    same commitment.
    """
    if replacement_goal not in {"commitment", "receipt"}:
        raise ReplacementPreparationError("replacement_goal_invalid", "Unknown supply objective.")
    try:
        facts = business.recovery_snapshot(order_id=int(order_id))
        cases = collect_replacement_cases(business.adapter, order_id=int(order_id), snapshot=facts)
    except (PlanPreparationError, ProcurementError) as error:
        code = str(error)
        raise ReplacementPreparationError(
            code, f"The commitment could not be read: {code}.",
            need="fact") from None
    plans: list[Any] = []
    actions: list[dict[str, Any]] = []
    for case in cases:
        try:
            plan = case.planner(time_limit_seconds=time_limit_seconds).solve()
        except ValueError as error:
            raise ReplacementPreparationError(
                "replacement_input_invalid",
                f"The replacement input was rejected: {error}"[:300],
                need="fact") from None
        if not plan.solved:
            raise ReplacementPreparationError(
                "replacement_unsolved",
                f"The replacement solver returned {plan.status.value}.")
        if plan.unmet > 0:
            raise ReplacementPreparationError(
                "replacement_shortfall",
                (f"No supplier or stock can cover {plan.unmet} of "
                 f"{plan.demand.quantity} {plan.demand.product_code} by "
                 f"{case.due_date.isoformat()}. Decide whether to accept a later "
                 "date or change the commitment."),
                detail={"plan": plan_to_dict(plan),
                        "product_id": plan.demand.product_id})
        try:
            compiled = replacement_actions(
                plan, origin_ref=f"purchase.order:{int(order_id)}", unit=case.unit,
                # A multi-product order can buy the same supplier in the same
                # period for different products; action ids must stay unique.
                identity_suffix=(f"-p{case.product['id']}" if len(cases) > 1 else ""))
        except ActionCompileError as error:
            raise ReplacementPreparationError(
                f"replacement_compile_failed:{error.code}",
                f"The solved plan cannot become an executable action set: {error.code}.",
                detail={"plan": plan_to_dict(plan)}) from None
        plans.append(plan)
        actions.extend(compiled["actions"])
    primary = cases[0]
    facts["affected_targets"] = sorted({
        f"{action['target_model']}:{action['target_id']}"
        for action in actions if int(action.get("target_id") or 0) > 0})
    facts["replacement_goal"] = replacement_goal
    facts["replacement"] = plan_to_dict(plans[0])
    facts["replacements"] = [plan_to_dict(plan) for plan in plans]
    facts["suppliers"] = [
        {"supplier_ref": offer.supplier_ref, "supplier_id": offer.supplier_id,
         "price": offer.price, "lead_periods": offer.lead_periods,
         "min_order_quantity": offer.min_order_quantity}
        for plan in plans for offer in plan.offers]
    # Inputs that change a replacement decision. Observation timestamps, solver
    # timing and trigger provenance are deliberately outside the revision.
    facts["replacement_inputs"] = {
        "goal": replacement_goal, "state": primary.order.get("state"),
        "order_due": primary.order.get("date_planned") or "",
        "lines": [[row.get("id"), row.get("product_qty"), row.get("qty_received") or 0,
                   row.get("date_planned") or "",
                   *(value[0] if isinstance(value, (list, tuple)) else value or 0
                     for value in (row.get("product_id"), row.get("uom_id")))]
                  for row in sorted(facts["lines"], key=lambda row: row["id"])
                  if not row.get("display_type")],
        "products": [{
            "id": case.product["id"], "unit": case.unit, "quantity": case.required_quantity,
            "currency": case.currency, "stock": case.stock,
            "commitments": [[item.line_id, item.quantity,
                             (case.today + timedelta(days=item.available_period)).isoformat()
                             if item.available_period else "available"]
                            for item in sorted(case.commitments, key=lambda item: item.line_id)],
            "offers": [{k: v for k, v in asdict(item).items() if v is not None} for item in sorted(
                case.offers, key=lambda item: (item.supplier_id, item.price,
                                               item.min_order_quantity, item.lead_periods))],
        } for case in sorted(cases, key=lambda case: case.product["id"])],
    }
    prepared = business.prepare_replacement(
        order_id=int(order_id), ticket_id=ticket_id, previous_plan_id=previous_plan_id,
        actions=list(actions), facts=facts, tenant_id=tenant_id,
        name=name or f"Replacement purchase for {primary.order.get('name') or order_id}",
        description="; ".join(
            f"{plan.demand.product_code} x{plan.demand.quantity}" for plan in plans))
    return {"prepared": prepared, "actions": list(prepared.actions), "plan": plans[0],
            "plans": plans, "case": primary, "cases": cases, "facts": prepared.facts}


def prepare_ticket_replacement(store, ctx, business, *, ticket_id: str, order_id: int,
                               replacement_goal: str | None = None, name: str | None = None,
                               time_limit_seconds: float = 10.0) -> dict[str, Any]:
    with store.ticket_command(ctx.tenant_id, ticket_id):
        prior = _linked_plan(store, ctx.tenant_id, ticket_id)
        if prior:
            saved = business.load_prepared(prior["plan_id"])
            if (saved.detail.get("execution_started") or saved.plan_state in {
                    "executing", "verifying", "executed", "partially_executed", "execution_failed"}):
                return {"prepared": saved, "facts": saved.facts, "actions": list(saved.actions),
                        "task": plan_task(store, tenant_id=ctx.tenant_id, plan_id=saved.plan_id),
                        "reused": True}
        with store.transaction() as cursor:
            ticket = cursor.execute(
                "SELECT state FROM control_tickets WHERE tenant_id=%s AND id=%s",
                (ctx.tenant_id, ticket_id)).fetchone()
        if not ticket or normalize_ticket_state(ticket["state"]) in TERMINAL_TICKET_STATES:
            raise ReplacementPreparationError(
                "plan_ticket_not_active", "The closed ticket cannot request another purchase review.")
        if replacement_goal is None:
            # Background preparation follows the operator's latest objective,
            # including a request whose HTTP process died before linking its plan.
            with store.transaction() as cursor:
                manual = cursor.execute(
                    "SELECT i.body->'facts'->>'replacement_goal' AS goal "
                    "FROM control_inputs i JOIN control_triggers t ON t.id=i.trigger_id "
                    "AND t.tenant_id=i.tenant_id WHERE i.tenant_id=%s AND i.ticket_id=%s "
                    "AND t.source_id='workbench.purchase_cancellation' "
                    "ORDER BY i.created_at DESC, i.id DESC LIMIT 1",
                    (ctx.tenant_id, ticket_id)).fetchone()
            replacement_goal = (manual["goal"] if manual else
                                saved.facts.get("replacement_goal") if prior else None) or "commitment"
        result = prepare_replacement_plan(
            business, order_id=order_id, tenant_id=ctx.tenant_id, name=name,
            replacement_goal=replacement_goal, time_limit_seconds=time_limit_seconds,
            ticket_id=ticket_id, previous_plan_id=prior["plan_id"] if prior else 0)
        prepared = result["prepared"]
        reused = bool(prior and prior["plan_id"] == prepared.plan_id)
        if not reused:
            plans = prepared.facts["replacements"]
            quantities = ", ".join(f"{plan['required_quantity']} {plan['product_code']}"
                                   for plan in plans)
            suppliers = sorted({supplier for plan in plans for supplier in plan["buy"]})
            question = (f"Approve the replacement purchase of {quantities} from "
                        f"{', '.join(suppliers) or 'stock'}.")
            link_plan_to_ticket(
                store, ctx, plan_id=prepared.plan_id, ticket_id=ticket_id, question=question,
                event_payload={"plan_hash": prepared.plan_hash, "snapshot_hash": prepared.snapshot_hash,
                               "actions": list(prepared.actions), "plans": plans,
                               "plan": plans if len(plans) > 1 else plans[0],
                               "order_ref": f"purchase.order:{order_id}"})
        return {**result, "reused": reused,
                "task": plan_task(store, tenant_id=ctx.tenant_id, plan_id=prepared.plan_id)}


class PlanEffects:
    """The three plan effects plus their exact preconditions."""

    def __init__(self, business: Odoo20BusinessService, *,
                 time_limit_seconds: float = 10.0) -> None:
        self.business = business
        self.time_limit_seconds = float(time_limit_seconds)

    # -- registration --------------------------------------------------------
    def register(self, dispatcher) -> None:
        dispatcher.register_handler(EffectKind.PREPARE_PLAN.value, self.prepare_plan)
        dispatcher.register_handler(EffectKind.APPLY_APPROVED_PLAN.value,
                                    self.apply_approved_plan)
        dispatcher.register_handler(EffectKind.VERIFY_EXECUTION.value,
                                    self.verify_execution)
        dispatcher.register_handler(EffectKind.RECONCILE_EXECUTION.value,
                                    self.reconcile_execution)

    # -- prepare -------------------------------------------------------------
    def prepare_plan(self, context) -> dict[str, Any]:
        store = context.engine.store
        object_ref = str(context.payload.get("object_ref") or "")
        model, _, identifier = object_ref.partition(":")
        if (model == "mrp.production" and identifier
                and all(part.isdigit() for part in identifier.split(","))):
            existing = _linked_plan(store, context.tenant_id, context.ticket_id)
            if existing is not None:
                # A retried preparation must not create a second plan for one ticket.
                return {"status": "completed", "plan_id": existing["plan_id"],
                        "attention_id": existing["attention_id"], "reused": True}
            try:
                manufacturing = prepare_manufacturing_plan(
                    self.business, mo_ids=[int(part) for part in identifier.split(",")],
                    tenant_id=context.tenant_id,
                    time_limit_seconds=self.time_limit_seconds)
            except ManufacturingPlanError as error:
                return self._blocked(context, error.code, error.message,
                                     need=error.need, detail=error.detail)
            prepared = manufacturing["prepared"]
            actions = manufacturing["actions"]
            facts = manufacturing["facts"]
            produced = facts["manufacturing"]["produced"]
            question = (f"Approve the replacement manufacturing order and component "
                        f"purchases for {sum(produced.values())} units "
                        f"({', '.join(f'{v} {k}' for k, v in produced.items())}).")
            attention_id = link_plan_to_ticket(
                store, context.ctx, plan_id=prepared.plan_id,
                ticket_id=context.ticket_id, question=question)
            context.engine.append_event(
                context.ctx, ticket_id=context.ticket_id, kind="plan_prepared",
                payload={"plan_id": prepared.plan_id, "plan_hash": prepared.plan_hash,
                         "snapshot_hash": prepared.snapshot_hash,
                         "attention_id": attention_id, "actions": list(actions),
                         "plan": facts.get("manufacturing"), "order_ref": object_ref})
            return {"status": "completed", "plan_id": prepared.plan_id,
                    "plan_hash": prepared.plan_hash, "attention_id": attention_id,
                    "action_count": len(actions), "plan": facts.get("manufacturing")}
        if model != "purchase.order" or not identifier.isdigit():
            return self._blocked(context, "replacement_object_unsupported",
                                 f"The replacement planner cannot treat {object_ref!r} "
                                 "as a purchase commitment.", need="failure")
        try:
            result = prepare_ticket_replacement(
                store, context.ctx, self.business, order_id=int(identifier),
                ticket_id=context.ticket_id,
                replacement_goal=context.payload.get("replacement_goal"),
                time_limit_seconds=self.time_limit_seconds)
        except ReplacementPreparationError as error:
            return self._blocked(context, error.code, error.message,
                                 need=error.need, detail=error.detail)
        prepared = result["prepared"]
        plans = prepared.facts["replacements"]
        return {"status": "completed", "plan_id": prepared.plan_id,
                "plan_hash": prepared.plan_hash, "attention_id": result["task"].attention_id,
                "action_count": len(prepared.actions), "reused": result["reused"],
                "plan": plans if len(plans) > 1 else plans[0]}

    # -- apply ---------------------------------------------------------------
    def apply_approved_plan(self, context) -> dict[str, Any]:
        with context.engine.store.ticket_command(context.tenant_id, context.ticket_id):
            return self._apply_approved_plan(context)

    def _apply_approved_plan(self, context) -> dict[str, Any]:
        plan_id = self._plan_id(context)
        if plan_id is None:
            return {"status": "blocked", "reason": "plan_missing"}
        if context.cancel_check():
            return {"status": "cancelled", "reason": "execution_cancelled"}
        prepared = self.business.load_prepared(plan_id)
        if prepared.plan_state == "stale":
            return {"status": "cancelled", "reason": "approval_superseded"}
        requested_identity = context.payload.get("execution_identity")
        if requested_identity and requested_identity != prepared.execution_identity:
            # A late handler from a revoked approval must never execute a later
            # approval or disturb that approval's new attention/effect.
            return {"status": "cancelled", "reason": "approval_superseded"}
        if not prepared.execution_identity:
            return self._blocked(
                context, "approval_missing",
                ("The plan has no approval decision bound to its digest; execution "
                 "is refused."), need="approval")
        try:
            self._mark(context, TicketState.EXECUTING.value, "execution_started")
        except StateTransitionRejected:
            return {"status": "cancelled", "reason": "ticket_not_active"}
        if context.cancel_check():
            return {"status": "cancelled", "reason": "execution_cancelled"}
        try:
            result = self.business.apply_plan(prepared)
        except Exception as error:  # noqa: BLE001 - the write may have happened
            if isinstance(error, Odoo20Error) and error.code == "plan_review_stale":
                return self._blocked(context, error.code, "Prepare the changed purchase commitment again.",
                                     need="fact")
            if context.cancel_check():
                return {"status": "cancelled", "reason": "execution_cancelled"}
            self._mark(context, TicketState.BLOCKED.value, "execution_result_unknown")
            self._attention(
                context, "result_unknown",
                ("The ERP write raised before a confirmed receipt. The operation "
                 "result is unknown; reconcile it against the original receipt."),
                {"plan_id": plan_id, "error": type(error).__name__})
            reconcile_effect = self._request_reconcile(context, prepared)
            return {"status": "failed", "plan_id": plan_id, "state": "unknown",
                    "reconcile_effect": reconcile_effect,
                    "odoo_error": (error.code if isinstance(error, Odoo20Error) and
                                   error.code in NATIVE_AUTHORIZATION_ERRORS else None)}
        if context.cancel_check():
            return {"status": "cancelled", "reason": "execution_cancelled"}
        operations = [{"action_id": str(item.get("action_id")),
                       "state": str(item.get("state"))}
                      for item in result.actions]
        if not result.succeeded:
            self._mark(context, TicketState.BLOCKED.value, "execution_failed")
            self._attention(context, "failure",
                            f"The approved plan could not be executed: {result.state}.",
                            {"operations": operations})
            reconcile_effect = (self._request_reconcile(context, prepared)
                                if result.needs_reconcile else None)
            return {"status": "failed", "plan_id": plan_id, "state": result.state,
                    "operations": operations, "reconcile_effect": reconcile_effect}
        self._mark(context, TicketState.VERIFYING.value, "execution_committed")
        verification = self._request_verification(context, prepared)
        return {"status": "completed", "plan_id": plan_id, "state": result.state,
                "operations": operations, "verify_effect": verification}

    # -- verify --------------------------------------------------------------
    def verify_execution(self, context) -> dict[str, Any]:
        plan_id = self._plan_id(context)
        if plan_id is None:
            return {"status": "blocked", "reason": "plan_missing"}
        prepared = self.business.load_prepared(plan_id)
        readback = self.business.executor.readback(plan_id)
        verification = self.business.verify_plan(prepared)
        checks = [{"code": check.code, "status": check.status} for check in verification.checks]
        failed = [check.code for check in verification.checks
                  if check.status == "failed"]
        context.engine.append_event(
            context.ctx, ticket_id=context.ticket_id, kind="plan_verified",
            payload={"plan_id": plan_id, "status": verification.status,
                     "layers": verification.layers, "failed": failed,
                     "readback_targets": sorted(readback),
                     "check_count": len(checks)})
        if verification.verified:
            self._mark(context, TicketState.COMPLETED.value, "recovery_verified")
            return {"status": "completed", "plan_id": plan_id,
                    "verification": "verified", "checks": len(checks), "check_results": checks,
                    "readback_targets": sorted(readback)}
        outstanding = (verification.layers.get("business_detail") or {}).get("outstanding_goal")
        if verification.status == "unknown" and outstanding:
            result = {"plan_id": plan_id, "verification": "unknown", "check_results": checks,
                      "outstanding_goal": outstanding}
            if outstanding.get("next_due") and outstanding["next_due"] >= datetime.now(UTC).date().isoformat():
                return {"status": "awaiting_evidence", **result}
            # The due date passed, or the frozen source is incomplete. Only a
            # fresh readback or a separately reviewed plan can resolve the gap.
            self._mark(context, TicketState.BLOCKED.value, "replacement_evidence_needed")
            gaps = "; ".join(outstanding.get("gaps", []))
            self._attention(context, "failure", f"Update Odoo and retry verification. {gaps}",
                            {"plan_id": plan_id, "verify_effect_id": str(context.effect["id"]),
                             "outstanding_goal": outstanding})
            return {"status": "blocked", **result}
        self._mark(context, TicketState.BLOCKED.value,
                   f"verification_{verification.status}")
        self._attention(
            context, "failure",
            (f"Independent verification returned {verification.status}: "
             + (", ".join(failed[:5]) if failed else "no failed check reported")),
            {"plan_id": plan_id, "failed": failed[:20]})
        return {"status": "failed", "plan_id": plan_id,
                "verification": verification.status, "failed": failed[:20], "check_results": checks}

    # -- reconcile -----------------------------------------------------------
    def reconcile_execution(self, context) -> dict[str, Any]:
        """Read the original operations back; never dispatch a second write."""
        plan_id = self._plan_id(context)
        if plan_id is None:
            return {"status": "blocked", "reason": "plan_missing"}
        prepared = self.business.load_prepared(plan_id)
        operations = self.business.adapter.search_read(
            "forgeflow.execution_operation", [("plan_id", "=", int(plan_id))],
            ["id", "action_id", "state", "idempotency_key"], limit=100)
        if not operations:
            return self._blocked(
                context, "operation_missing",
                "No execution operation exists for this plan; there is nothing to "
                "reconcile.", need="failure")
        outcomes: list[dict[str, Any]] = []
        unknown: list[str] = []
        for operation in operations:
            state = str(operation.get("state"))
            if state in {"unknown", "dispatched", "reconciling"}:
                key = str(operation.get("idempotency_key") or "")
                result = self.business.reconcile(prepared, idempotency_key=key)
                state = str(result.state)
            outcomes.append({"action_id": str(operation.get("action_id")),
                             "state": state})
            if state not in {"succeeded", "verified", "failed", "cancelled"}:
                unknown.append(str(operation.get("action_id")))
        if unknown:
            self._mark(context, TicketState.BLOCKED.value, "reconcile_unknown")
            self._attention(
                context, "result_unknown",
                ("Reconciliation could not confirm the ERP write. Check the original "
                 "receipt before retrying."),
                {"plan_id": plan_id, "operations": outcomes, "unknown": unknown})
            return {"status": "failed", "plan_id": plan_id, "state": "unknown",
                    "operations": outcomes}
        self._mark(context, TicketState.VERIFYING.value, "execution_reconciled")
        verification = self._request_verification(context, prepared)
        return {"status": "completed", "plan_id": plan_id, "state": "reconciled",
                "operations": outcomes, "verify_effect": verification}

    def _request_reconcile(self, context, prepared) -> str | None:
        return context.engine.request_effect(
            context.ctx, ticket_id=context.ticket_id,
            kind=EffectKind.RECONCILE_EXECUTION.value,
            payload={"plan_id": prepared.plan_id}, reuse_active=True,
            idempotency_key=(f"reconcile:{prepared.plan_id}:"
                             f"{str(prepared.plan_hash)[:12]}"))

    # -- helpers -------------------------------------------------------------
    def _plan_id(self, context) -> int | None:
        raw = context.payload.get("plan_id")
        if raw is not None:
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None
        return _linked_plan_id(context.engine.store, context.tenant_id,
                               context.ticket_id)

    def _mark(self, context, state: str, reason: str) -> None:
        stages = {TicketState.EXECUTING.value: "executing",
                  TicketState.VERIFYING.value: "verifying",
                  TicketState.COMPLETED.value: "completed",
                  TicketState.BLOCKED.value: "blocked"}
        context.engine.mark_execution(context.ctx, ticket_id=context.ticket_id,
                                      stage=stages[state], reason=reason)

    def _attention(self, context, need: str, question: str,
                   detail: dict[str, Any] | None = None) -> str | None:
        try:
            return context.engine.open_attention(
                context.ctx, ticket_id=context.ticket_id, need_type=need,
                question=question[:500], detail=detail)
        except StateTransitionRejected:
            return None

    def _blocked(self, context, code: str, question: str, *, need: str,
                 detail: dict[str, Any] | None = None) -> dict[str, Any]:
        attention = self._attention(context, need, question, detail)
        return {"status": "blocked", "reason": code, "attention_id": attention}

    def _request_verification(self, context, prepared) -> str | None:
        return context.engine.request_effect(
            context.ctx, ticket_id=context.ticket_id,
            kind=EffectKind.VERIFY_EXECUTION.value,
            payload={"plan_id": prepared.plan_id}, reuse_active=True,
            idempotency_key=(f"verify:{prepared.plan_id}:"
                             f"{str(prepared.plan_hash)[:12]}"))
