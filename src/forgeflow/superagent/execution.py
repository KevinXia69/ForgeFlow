"""Explicit approval and execution commands for an Odoo 20 recovery plan.

The Control Engine deliberately does not execute a plan when an approval
attention is answered: answering means "a person decided", not "a business write
may now happen".  These two commands keep that separation:

* :func:`approve_plan` records the Odoo decision bound to the plan digest, then
  answers the approval attention;
* :func:`request_execution` asks for the durable ``apply_approved_plan`` effect,
  which a dispatcher can execute in a later process.

Both are idempotent: repeating an approval returns the existing decision, and
requesting execution twice returns the same queued effect.
"""
from __future__ import annotations

import hashlib
import time
from datetime import UTC, datetime
from typing import Any

from ..integrations.odoo20.business import Odoo20BusinessService, require_complete_review_snapshot
from .bindings import odoo_user_id_for
from .contracts import AttentionNeed, EffectKind, TicketState, normalize_ticket_state
from .engine import ControlEngine, ControlNotFound, StateTransitionRejected
from .identity import Role, TenantContext
from .store import ControlStore
from .tasks import PlanTask, answer_attention, plan_task


def _linked(store: ControlStore, tenant_id: str, plan_id: int):
    return plan_task(store, tenant_id=tenant_id, plan_id=int(plan_id))


def _require_current_approval(prepared) -> None:
    detail = getattr(prepared, "detail", {}) or {}
    # The real ERP loader always supplies this field. Older in-process business
    # implementations have no expiry metadata and still use the native gate.
    if "approval_expires_at" not in detail:
        return
    raw = detail["approval_expires_at"]
    try:
        expires = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        expires = expires.replace(tzinfo=expires.tzinfo or UTC)
    except (ValueError, TypeError):
        raise ValueError("approval_expiry_unverified") from None
    if expires <= datetime.now(UTC):
        raise ValueError("approval_expired")


def approve_plan(store: ControlStore, ctx: TenantContext,
                 business: Odoo20BusinessService, *, plan_id: int,
                 comment: str = "", expires_in_hours: int = 24,
                 expected_review: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record an approval by an authorised approver bound to an Odoo user."""
    ctx.require(Role.APPROVER, Role.ADMIN)
    linked = _linked(store, ctx.tenant_id, plan_id)
    if linked is None:
        raise LookupError("plan_task_missing")
    with store.ticket_command(ctx.tenant_id, linked.ticket_id):
        return _approve_linked_plan(
            store, ctx, business, plan_id=plan_id, comment=comment,
            expires_in_hours=expires_in_hours, expected_review=expected_review)


def _approve_linked_plan(store, ctx, business, *, plan_id, comment, expires_in_hours,
                         expected_review):
    linked = _linked(store, ctx.tenant_id, plan_id)
    if linked is None:
        raise LookupError("plan_task_missing")
    prepared = business.load_prepared(int(plan_id))
    if prepared.plan_state == "stale" or linked.attention_state == "dismissed":
        raise ValueError("plan_review_stale")
    require_complete_review_snapshot(prepared.facts)
    if expected_review is not None and any(
            not value or getattr(prepared, key, None) != value
            for key, value in expected_review.items()):
        raise ValueError("plan_review_stale")
    if prepared.execution_identity:
        _require_current_approval(prepared)
        # The plan already carries an approval.  Repeating the command must not
        # create a second decision or a second execution identity. Finish the
        # attention step if the original request stopped after the ERP approval.
        attention_state = linked.attention_state
        if attention_state == "open":
            try:
                answer_attention(store, ctx, plan_id=int(plan_id))
            except (ControlNotFound, LookupError):
                pass
            attention_state = "answered"
        return {"plan_id": int(plan_id), "decision_id": None,
                "attention": attention_state, "already_approved": True}
    approver_uid = odoo_user_id_for(store, principal_id=ctx.principal_id,
                                    tenant_id=ctx.tenant_id)
    if approver_uid is None:
        raise PermissionError("odoo_approval_binding_required")
    decision_id = business.approve(prepared, approver_uid=int(approver_uid),
                                   comment=comment,
                                   expires_in_hours=expires_in_hours)
    attention_state = linked.attention_state
    if linked.attention_state == "open":
        try:
            answer_attention(store, ctx, plan_id=int(plan_id))
        except (ControlNotFound, LookupError):
            # A concurrent approval already answered it; the Odoo decision above
            # is still the authoritative record.
            pass
        attention_state = "answered"
    ControlEngine(store).append_event(
        ctx, ticket_id=linked.ticket_id, kind="plan_approved",
        payload={"plan_id": int(plan_id), "decision_id": int(decision_id),
                 "approver": ctx.principal_id,
                 "odoo_user_id": int(approver_uid), "comment": comment[:500]})
    return {"plan_id": int(plan_id), "decision_id": int(decision_id),
            "attention": attention_state, "already_approved": False,
            "approver_odoo_user_id": int(approver_uid)}


def request_execution(store: ControlStore, ctx: TenantContext,
                      business: Odoo20BusinessService, *, plan_id: int) -> dict[str, Any]:
    """Queue the durable execution effect for an approved plan.

    Only an approved plan may be requested: the approval's execution identity is
    read from Odoo, never supplied by the caller.
    """
    queued, _prepared = _queue_approved_execution(store, ctx, business, plan_id=plan_id)
    return queued


def _queue_approved_execution(store, ctx, business, *, plan_id: int, read_finished: bool = False):
    ctx.require(Role.APPROVER, Role.ADMIN)
    linked = _linked(store, ctx.tenant_id, plan_id)
    if linked is None:
        raise LookupError("plan_task_missing")
    prepared = business.load_prepared(int(plan_id))
    if prepared.plan_state == "stale":
        raise ValueError("plan_review_stale")
    require_complete_review_snapshot(prepared.facts)
    if not prepared.execution_identity:
        raise PermissionError("approval_required")
    approval_hash = hashlib.sha256(prepared.execution_identity.encode()).hexdigest()
    key = f"apply:{int(plan_id)}:{prepared.plan_hash}:{approval_hash}"
    legacy_key = f"apply:{int(plan_id)}:{str(prepared.plan_hash)[:12]}"
    engine = ControlEngine(store)
    with store.transaction() as cursor:
        engine._authorize(cursor, ctx)  # noqa: SLF001
        # The ticket lock also serializes revocation. Lookup and enqueue must be
        # one transaction: two concurrent requests must promise only one effect.
        ticket = cursor.execute(
            "SELECT state, mandate_id FROM control_tickets WHERE tenant_id=%s AND id=%s "
            "FOR UPDATE", (ctx.tenant_id, linked.ticket_id)).fetchone()
        if ticket is None:
            raise ControlNotFound("ticket_not_found")
        if normalize_ticket_state(ticket["state"]) in {
                TicketState.CANCELLED.value, TicketState.CLOSED.value}:
            raise StateTransitionRejected("ticket_not_active")
        attention = cursor.execute(
            "SELECT a.state FROM control_odoo_plan_links l JOIN control_attentions a "
            "ON a.tenant_id=l.tenant_id AND a.id=l.attention_id "
            "WHERE l.tenant_id=%s AND l.plan_id=%s",
            (ctx.tenant_id, int(plan_id))).fetchone()
        if attention is None or attention["state"] != "answered":
            raise PermissionError("approval_attention_required")
        row = cursor.execute(
            "SELECT e.id, e.state FROM control_effects e WHERE e.tenant_id=%s AND e.ticket_id=%s "
            "AND (e.idempotency_key=%s OR (e.idempotency_key=%s AND (e.state<>'cancelled' OR %s) "
            "AND NOT EXISTS (SELECT 1 FROM control_events v WHERE v.tenant_id=e.tenant_id "
            "AND v.ticket_id=e.ticket_id AND v.kind='plan_approval_revoked' "
            "AND v.created_at>=e.created_at))) ORDER BY e.created_at DESC LIMIT 1",
            (ctx.tenant_id, linked.ticket_id, key, legacy_key, read_finished)).fetchone()
        if not (read_finished and row and row["state"] not in {"pending", "running"}):
            _require_current_approval(prepared)
        if row is not None:
            return {"effect_id": str(row["id"]), "state": str(row["state"]),
                    "reused": True, "ticket_id": linked.ticket_id}, prepared
        if normalize_ticket_state(ticket["state"]) == TicketState.COMPLETED.value:
            raise ValueError("completed_plan_receipt_missing")
        effect_id = engine.promise_effect(
            cursor, tenant_id=ctx.tenant_id, ticket_id=linked.ticket_id,
            kind=EffectKind.APPLY_APPROVED_PLAN.value,
            payload={"plan_id": int(plan_id),
                     "execution_identity": prepared.execution_identity},
            idempotency_key=key,
            mandate_id=str(ticket["mandate_id"]) if ticket["mandate_id"] else None)
        engine._append_event(cursor, ctx.tenant_id, linked.ticket_id, "effect_requested", {  # noqa: SLF001
            "effect_id": effect_id, "kind": EffectKind.APPLY_APPROVED_PLAN.value,
            "plan_id": int(plan_id), "execution_identity": prepared.execution_identity})
    return {"effect_id": effect_id, "state": "pending", "reused": False,
            "ticket_id": linked.ticket_id}, prepared


def revoke_approval(store: ControlStore, ctx: TenantContext,
                    business: Odoo20BusinessService, *, plan_id: int,
                    reason: str = "") -> dict[str, Any]:
    """Withdraw an approval that has not produced an execution operation.

    Revocation is not a weaker approval: the Odoo decision is marked revoked,
    pending execution effects are cancelled, and the task returns to approval so
    a person must decide again.  A plan that already dispatched a business write
    cannot be revoked here; it needs reconciliation instead.
    """
    ctx.require(Role.APPROVER, Role.ADMIN)
    linked = _linked(store, ctx.tenant_id, plan_id)
    if linked is None:
        raise LookupError("plan_task_missing")
    prepared = business.load_prepared(int(plan_id))
    if not prepared.execution_identity:
        raise PermissionError("approval_not_found")
    if str(prepared.plan_state) not in {"approved", "awaiting_approval"}:
        raise PermissionError("plan_not_revocable")
    operations = business.adapter.search_read(
        "forgeflow.execution_operation", [("plan_id", "=", int(plan_id))],
        ["id"], limit=1)
    if operations:
        raise PermissionError("plan_already_executing")
    result = business.revoke(prepared, reason=reason)
    engine = ControlEngine(store)
    with store.transaction() as cursor:
        engine._authorize(cursor, ctx)  # noqa: SLF001
        cursor.execute("SELECT id FROM control_tickets WHERE tenant_id=%s AND id=%s "
                       "FOR UPDATE", (ctx.tenant_id, linked.ticket_id)).fetchone()
        cancelled = cursor.execute(
            "UPDATE control_effects SET state='cancelled', updated_at=now() "
            "WHERE tenant_id=%s AND ticket_id=%s AND kind=%s "
            "AND state IN ('pending','running') RETURNING id",
            (ctx.tenant_id, linked.ticket_id, EffectKind.APPLY_APPROVED_PLAN.value)
        ).fetchall()
        attention = engine._open_attention(  # noqa: SLF001
            cursor, ctx.tenant_id, linked.ticket_id, AttentionNeed.APPROVAL.value,
            question=("The previous approval was withdrawn. Review this exact plan "
                      "version again before execution."),
            detail={"plan_id": int(plan_id), "revoked": True,
                    "revoked_execution_identity": prepared.execution_identity})
        if attention is not None:
            cursor.execute(
                "UPDATE control_odoo_plan_links SET attention_id=%s "
                "WHERE tenant_id=%s AND plan_id=%s AND ticket_id=%s",
                (attention, ctx.tenant_id, int(plan_id), linked.ticket_id))
        engine._append_event(  # noqa: SLF001
            cursor, ctx.tenant_id, linked.ticket_id, "plan_approval_revoked",
            {"plan_id": int(plan_id), "reason": reason[:500],
             "revoked_execution_identity": prepared.execution_identity,
             "cancelled_effects": [str(row["id"]) for row in cancelled],
             "attention_id": attention})
    return {"plan_id": int(plan_id), "revoked": not result.get("already_revoked", False),
            "already_revoked": bool(result.get("already_revoked")),
            "cancelled_effects": len(cancelled), "attention_id": attention,
            "ticket_id": linked.ticket_id}


def _run_or_read_effect(dispatcher, ctx, task, effect_id: str, kind: EffectKind) -> dict:
    """Serve the same fenced result whether HTTP or a worker wins the claim."""
    deadline = time.monotonic() + 15
    while True:
        with dispatcher.store.transaction() as cursor:
            row = cursor.execute(
                "SELECT e.state, e.available_at > now() AS delayed, (SELECT v.payload->'detail' FROM control_events v "
                "WHERE v.tenant_id=e.tenant_id AND v.ticket_id=e.ticket_id "
                "AND (v.kind='effect_completed' OR (e.state IN ('pending','running') AND v.kind='effect_released' "
                "AND v.payload->>'reason'='awaiting_replacement_evidence')) "
                "AND v.payload->>'effect_id'=e.id::text "
                "ORDER BY v.sequence DESC LIMIT 1) AS outcome "
                "FROM control_effects e WHERE e.id=%s AND e.tenant_id=%s "
                "AND e.ticket_id=%s AND e.kind=%s",
                (effect_id, ctx.tenant_id, task.ticket_id, kind.value)).fetchone()
        if row is None:
            raise ValueError("plan_effect_missing")
        if row["state"] not in {"pending", "running"}:
            # A lost business-write lease or an old sync call can leave no
            # completion event. Neither state authorizes a replacement write.
            return row["outcome"] or {"state": row["state"], "status": "unconfirmed"}
        if row["state"] == "pending" and row["delayed"] and row["outcome"]:
            return row["outcome"]
        if row["state"] == "pending":
            ran = dispatcher.tick("http-plan", tenant_id=ctx.tenant_id, effect_id=effect_id)
            if ran is not None:
                continue
        if time.monotonic() >= deadline:
            raise ValueError("plan_execution_in_progress")
        time.sleep(0.1)


def apply_plan_now(store: ControlStore, ctx: TenantContext, business: Odoo20BusinessService,
                   *, task: PlanTask):
    """Drive the approved plan's existing apply and verify jobs to a sync receipt."""
    from ..integrations.odoo20.adapter import Odoo20Error
    from ..integrations.odoo20.executor import PlanExecutionResult
    from ..integrations.odoo20.verifier import VerificationCheck, VerificationResult
    from .dispatcher import Dispatcher
    from .plan_effects import PlanEffects
    from .workers import Router

    queued, prepared = _queue_approved_execution(store, ctx, business, plan_id=task.plan_id,
                                               read_finished=True)
    if queued["ticket_id"] != task.ticket_id:
        raise ValueError("plan_task_changed")
    dispatcher = Dispatcher(store, Router())
    PlanEffects(business).register(dispatcher)
    applied = _run_or_read_effect(dispatcher, ctx, task, queued["effect_id"],
                                  EffectKind.APPLY_APPROVED_PLAN)
    if applied.get("odoo_error"):
        raise Odoo20Error(applied["odoo_error"])
    if applied.get("status") != "completed" or not applied.get("verify_effect"):
        ticket = ControlEngine(store).get_ticket(ctx, task.ticket_id)
        if ticket["state"] == TicketState.COMPLETED.value and ticket["stop_reason"] in {
                "verification_verified", "recovery_verified"}:
            # Pre-upgrade synchronous applies retired the queued job without a
            # completion event. A reconciled write can have the same shape.
            # Reconstruct a receipt only from the exact authorized operation set.
            previous = business.verifier.previous_execution(prepared)
            if previous is not None:
                return previous
            raise ValueError("plan_receipt_unconfirmed_reconcile_required")
        reason = applied.get("state") or applied.get("reason") or "unconfirmed"
        raise ValueError(f"plan_apply_failed:{reason}")
    verdict = _run_or_read_effect(dispatcher, ctx, task, applied["verify_effect"],
                                  EffectKind.VERIFY_EXECUTION)
    if not verdict.get("verification"):
        raise ValueError("plan_verification_unconfirmed")
    # Older dispatcher receipts recorded the verdict and check count only.
    checks = tuple(VerificationCheck(item["code"], item["status"])
                   for item in verdict.get("check_results", ()))
    return (PlanExecutionResult(task.plan_id, applied["state"], tuple(applied["operations"])),
            VerificationResult(verdict["verification"], checks).require_supply_goal(prepared.facts))


def _require_reconcilable_attention(store, ctx, plan_id, attention_id):
    attention = store.connection.execute(
        "SELECT ticket_id, need_type, state, detail FROM control_attentions "
        "WHERE tenant_id=%s AND id=%s",
        (ctx.tenant_id, attention_id)).fetchone()
    store.connection.commit()
    if attention is None:
        raise LookupError("attention_missing")
    if str(attention["need_type"]) != "result_unknown":
        raise ValueError("attention_not_reconcilable")
    if str(attention["state"]) != "open":
        raise ValueError("attention_not_open")
    link = store.connection.execute(
        "SELECT plan_id FROM control_odoo_plan_links "
        "WHERE tenant_id=%s AND ticket_id=%s AND plan_id=%s",
        (ctx.tenant_id, attention["ticket_id"], int(plan_id))).fetchone()
    store.connection.commit()
    if link is None:
        raise ValueError("attention_plan_mismatch")
    return attention["detail"] or {}


def reconcile_execution(store: ControlStore, ctx: TenantContext,
                        business: Odoo20BusinessService, *, plan_id: int,
                        idempotency_key: str, attention_id: str | None = None) -> dict[str, Any]:
    """Read an in-flight operation back; never dispatch it again."""
    ctx.require(Role.PLANNER, Role.APPROVER, Role.ADMIN)
    if attention_id:
        detail = _require_reconcilable_attention(store, ctx, plan_id, attention_id)
        recorded_key = detail.get("idempotency_key")
        if recorded_key and idempotency_key and recorded_key != idempotency_key:
            raise ValueError("attention_operation_mismatch")
        idempotency_key = idempotency_key or recorded_key
    linked = _linked(store, ctx.tenant_id, plan_id)
    if linked is None:
        raise LookupError("plan_task_missing")
    prepared = business.load_prepared(int(plan_id))
    if not idempotency_key:
        operations = business.adapter.search_read(
            "forgeflow.execution_operation", [("plan_id", "=", int(plan_id))],
            ["idempotency_key", "state"], limit=100)
        idempotency_key = next(
            (str(row["idempotency_key"]) for row in operations
             if str(row["state"]) in {"unknown", "dispatched", "reconciling"}
             and row.get("idempotency_key")), "")
        if not idempotency_key:
            raise ValueError("reconcile_identity_missing")
    result = business.reconcile(prepared, idempotency_key=idempotency_key)
    state = str(result.state)
    engine = ControlEngine(store)
    verify_effect = None
    if state in {"succeeded", "verified"}:
        # ERP readback happens outside the DB transaction. Recheck the link under
        # lock so a concurrent rebind cannot resume verification on a stale ticket.
        with store.transaction() as cursor:
            ticket = cursor.execute(
                "SELECT t.id, t.state, t.stop_reason, t.mandate_id FROM control_tickets t "
                "JOIN control_odoo_plan_links l ON l.ticket_id=t.id AND l.tenant_id=t.tenant_id "
                "WHERE t.tenant_id=%s AND t.id=%s AND l.plan_id=%s "
                "FOR UPDATE OF t FOR SHARE OF l", (ctx.tenant_id, linked.ticket_id, plan_id)
            ).fetchone()
            if ticket is None:
                raise LookupError("plan_task_missing")
            verify_effect = engine.queue_reconciled_verification(
                cursor, ctx, locked_ticket=ticket, attention_id=attention_id,
                receipt={"plan_id": int(plan_id), "operation_id": int(result.operation_id),
                         "idempotency_key": idempotency_key},
                verification={"plan_id": int(plan_id)},
                verification_key=f"verify:{plan_id}:{prepared.plan_hash[:12]}")
        action = "continue_verification"
    elif state in {"unknown", "dispatched", "reconciling"}:
        from .engine import StateTransitionRejected
        try:
            engine.mark_execution(ctx, ticket_id=linked.ticket_id, stage="blocked",
                                  reason="execution_result_unknown")
            engine.open_attention(
                ctx, ticket_id=linked.ticket_id,
                need_type=AttentionNeed.RESULT_UNKNOWN.value,
                question=("The reconciliation could not confirm whether the ERP write "
                          "was applied. Check the original receipt before retrying."),
                detail={"plan_id": int(plan_id), "idempotency_key": idempotency_key,
                        "operation_id": int(result.operation_id)})
            action = "needs_investigation"
        except StateTransitionRejected:
            # A completed ticket cannot be moved back to blocked. The read-only
            # reconciliation is still returned; callers must not replay the write.
            action = "needs_investigation_completed_ticket"
    else:
        engine.mark_execution(ctx, ticket_id=linked.ticket_id, stage="blocked",
                              reason=f"execution_reconcile_{state}")
        action = "blocked"
    engine.append_event(
        ctx, ticket_id=linked.ticket_id, kind="execution_reconciled",
        payload={"plan_id": int(plan_id), "operation_id": int(result.operation_id),
                 "state": state, "next": action})
    ticket = engine.get_ticket(ctx, linked.ticket_id)
    return {"plan_id": int(plan_id), "operation_id": int(result.operation_id),
            "state": state, "next": action, "ticket_state": ticket["state"],
            "verify_effect": verify_effect, "readback": result.readback}
