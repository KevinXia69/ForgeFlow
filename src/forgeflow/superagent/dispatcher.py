"""Persistent effect dispatcher bridging Control Engine leases to Router workers.

The dispatcher no longer fabricates an administrator identity.  For each claimed
effect it resolves the ticket's persisted mandate and runs the work as a service
acting *for* that principal.  It also no longer turns every successful worker
result into a human approval prompt: a completed investigation becomes a result,
and only a genuine decision, missing fact or unknown outcome asks for a person.
"""
from __future__ import annotations

import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Protocol

from .contracts import (
    AttentionNeed,
    EffectKind,
    EffectState,
)
from .engine import (
    ControlEngine,
    FencingError,
    LateResultRejected,
    MandateDenied,
    StateTransitionRejected,
)
from .heartbeat import beat
from .identity import TenantContext
from .lease import LeaseKeeper
from .store import ControlStore
from .workers import Router, WorkerCancelled, WorkerRequest, WorkerResult


@dataclass(slots=True)
class EffectContext:
    """Everything an effect handler is allowed to know."""

    effect: dict[str, Any]
    ticket: dict[str, Any]
    payload: dict[str, Any]
    ctx: TenantContext
    tenant_id: str
    ticket_id: str
    fencing_token: str
    cancel_check: Callable[[], bool]
    engine: ControlEngine = field(repr=False, default=None)  # type: ignore[assignment]
    committed: bool = False


class EffectHandler(Protocol):
    def __call__(self, context: EffectContext) -> dict[str, Any]:
        ...


#: A notification interrupts a person only for these needs; ordinary progress
#: stays in the ticket timeline (v3 plan section 13.1).
NOTIFY_NEEDS = frozenset({
    AttentionNeed.FACT.value,
    AttentionNeed.RULE.value,
    AttentionNeed.APPROVAL.value,
    AttentionNeed.FAILURE.value,
    AttentionNeed.RESULT_UNKNOWN.value,
})


class Dispatcher:
    def __init__(self, store: ControlStore, router: Router, *,
                 handlers: dict[str, EffectHandler] | None = None,
                 notifier: Callable[[dict], None] | None = None,
                 resolver: Any | None = None,
                 quotas: Any | None = None) -> None:
        self.store = store
        self.engine = ControlEngine(store)
        self.router = router
        self.notifier = notifier
        # The resolver is the only way a free-text reference becomes a record.
        # It is injected rather than looked up here: a dispatcher without a
        # business connection must report "unavailable", never guess an id.
        self.resolver = resolver
        # Optional quota guard: absent keeps existing deployments unlimited.
        self.quotas = quotas
        if self.router.store is None:
            self.router.store = store
        self.handlers: dict[str, EffectHandler] = {
            EffectKind.LAUNCH_WORKER.value: self._handle_launch_worker,
            EffectKind.ROUTE_DECISION.value: self._handle_route_decision,
            EffectKind.SEND_NOTIFICATION.value: self._handle_notification,
        }
        if handlers:
            self.handlers.update(handlers)

    # -- public API ----------------------------------------------------------
    def register_handler(self, kind: str, handler: EffectHandler) -> None:
        self.handlers[str(kind)] = handler

    def tick(self, worker_id: str, *, tenant_id: str | None = None,
             lease_seconds: int = 60, effect_id: str | None = None) -> dict[str, Any] | None:
        effect = self.engine.claim_effect(worker_id, lease_seconds=lease_seconds,
                                          tenant_id=tenant_id, effect_id=effect_id)
        if effect is None:
            return None
        kind = str(effect["kind"])
        handler = self.handlers.get(kind)
        if handler is None:
            self.engine.complete_effect(
                effect_id=effect["id"], tenant_id=effect["tenant_id"],
                fencing_token=effect["fencing_token"], state=EffectState.FAILED.value,
                detail={"error": "unsupported_effect", "kind": kind})
            return {"effect_id": effect["id"], "status": "failed",
                    "error": "unsupported_effect", "kind": kind}
        return self._run_effect(effect, handler, worker_id=worker_id,
                                lease_seconds=lease_seconds)

    # -- effect execution ----------------------------------------------------
    def _run_effect(self, effect: dict, handler: EffectHandler, *, worker_id: str,
                    lease_seconds: int) -> dict[str, Any]:
        tenant_id = str(effect["tenant_id"])
        ticket_id = str(effect["ticket_id"])
        payload = dict(effect.get("payload") or {})
        try:
            ctx = self.engine.service_context_for_ticket(
                tenant_id=tenant_id, ticket_id=ticket_id,
                service_id=f"dispatcher:{worker_id}")
        except (MandateDenied, LookupError) as error:
            # The claim-time precondition should have caught this; if it did not,
            # fail closed rather than inventing authority.
            code = getattr(error, "code", "mandate_unavailable")
            self._fail(effect, code)
            return {"effect_id": effect["id"], "status": "blocked", "error": code}

        keeper = LeaseKeeper(
            self.store, effect_id=effect["id"], tenant_id=tenant_id,
            fencing_token=str(effect["fencing_token"]),
            interval_seconds=lease_seconds / 3,
            lease_seconds=float(lease_seconds))
        keeper.start()
        context = EffectContext(
            effect=effect, ticket=self._ticket(tenant_id, ticket_id), payload=payload,
            ctx=ctx, tenant_id=tenant_id, ticket_id=ticket_id,
            fencing_token=str(effect["fencing_token"]),
            cancel_check=lambda: keeper.lost.is_set() or self._cancelled(
                tenant_id, ticket_id, str(effect["id"]), str(effect["fencing_token"])),
            engine=self.engine)
        try:
            outcome = handler(context)
        except WorkerCancelled:
            if effect["kind"] == EffectKind.LAUNCH_WORKER.value:
                self._fail(effect, "worker_cancelled", state=EffectState.CANCELLED.value)
            return {"effect_id": effect["id"], "status": "cancelled",
                    "error": "worker_cancelled"}
        except (LateResultRejected, StateTransitionRejected, FencingError) as error:
            if isinstance(error, StateTransitionRejected) and effect["kind"] == "launch_worker":
                self._fail(effect, error.code)
            return {"effect_id": effect["id"], "status": "discarded",
                    "error": getattr(error, "code", str(error))}
        except Exception as error:  # noqa: BLE001 - classified below
            detail = {"error": type(error).__name__ + ":" + str(error)[:180]}
            self._fail(effect, detail["error"])
            return {"effect_id": effect["id"], "status": "failed", **detail}
        finally:
            keeper.stop()
        if context.committed:
            return {"effect_id": effect["id"], **outcome}
        if keeper.lost.is_set():
            return {"effect_id": effect["id"], "status": "cancelled",
                    "error": "lease_lost"}
        state = EffectState.COMPLETED.value
        if outcome.get("status") == "cancelled":
            state = EffectState.CANCELLED.value
        elif outcome.get("status") in {"failed", "blocked"}:
            state = EffectState.FAILED.value
        try:
            if (effect["kind"] == EffectKind.VERIFY_EXECUTION.value
                    and outcome.get("status") == "awaiting_evidence"):
                self.engine.release_effect(
                    effect_id=effect["id"], tenant_id=tenant_id,
                    fencing_token=str(effect["fencing_token"]),
                    delay_seconds=min(3600, 300 * int(effect["attempt"])),
                    code="awaiting_replacement_evidence", detail=outcome)
                return {"effect_id": effect["id"], **outcome}
            self.engine.complete_effect(
                effect_id=effect["id"], tenant_id=tenant_id,
                fencing_token=str(effect["fencing_token"]), state=state,
                detail=outcome)
        except FencingError:
            return {"effect_id": effect["id"], "status": "discarded",
                    "error": "fencing_token_rejected"}
        return {"effect_id": effect["id"], **outcome}

    def _ticket(self, tenant_id: str, ticket_id: str) -> dict[str, Any]:
        row = self.store.connection.execute(
            "SELECT t.*, th.object_ref FROM control_tickets t JOIN control_threads th "
            "ON th.id=t.thread_id AND th.tenant_id=t.tenant_id WHERE t.id=%s AND t.tenant_id=%s",
            (ticket_id, tenant_id)).fetchone()
        self.store.connection.commit()
        return dict(row) if row else {}

    def _cancelled(self, tenant_id: str, ticket_id: str, effect_id: str, token: str) -> bool:
        with self.store.transaction() as cursor:
            row = cursor.execute(
                "SELECT 1 FROM control_effects e JOIN control_tickets t "
                "ON t.id=e.ticket_id AND t.tenant_id=e.tenant_id "
                "WHERE e.id=%s AND e.tenant_id=%s AND e.ticket_id=%s AND e.fencing_token=%s "
                "AND e.state='running' AND e.lease_expires_at > clock_timestamp() "
                "AND t.state NOT IN ('cancelled','closed') "
                "AND (e.worker_binding IS NULL OR ("
                "  (t.deadline_at IS NULL OR t.deadline_at > clock_timestamp()) "
                "  AND t.version::text=e.worker_binding->>'version' AND EXISTS ("
                "    SELECT 1 FROM control_mandates m JOIN control_tenants c ON c.id=m.tenant_id "
                "    JOIN control_principals p ON p.tenant_id=m.tenant_id AND p.id=m.principal_id "
                "    WHERE m.id=t.mandate_id AND m.tenant_id=t.tenant_id AND m.state='active' "
                "    AND m.policy_version=c.policy_version AND m.revision::text=e.worker_binding->>'revision' "
                "    AND (m.deadline_at IS NULL OR m.deadline_at > clock_timestamp()))))",
                (effect_id, tenant_id, ticket_id, token)).fetchone()
            return row is None

    def _fail(self, effect: dict, code: str, *, state: str = EffectState.FAILED.value) -> None:
        try:
            self.engine.complete_effect(
                effect_id=effect["id"], tenant_id=effect["tenant_id"],
                fencing_token=effect["fencing_token"],
                state=state, detail={"error": code})
        except FencingError:
            pass

    # -- built-in handlers ---------------------------------------------------
    def _investigation_command(self, context: EffectContext):
        if context.ticket.get("cancellation_key"):
            return self.store.ticket_command(context.tenant_id, context.ticket_id)
        return nullcontext()

    def _purchase_plan_ready(self, context: EffectContext) -> bool:
        if not context.ticket.get("cancellation_key"):
            return False
        with self.store.transaction() as cursor:
            return cursor.execute(
                "SELECT 1 FROM control_odoo_plan_links WHERE tenant_id=%s AND ticket_id=%s LIMIT 1",
                (context.tenant_id, context.ticket_id)).fetchone() is not None

    def _handle_launch_worker(self, context: EffectContext) -> dict[str, Any]:
        payload = context.payload
        capability = str(payload.get("capability") or payload.get("capability_hint")
                         or "assess")
        request = WorkerRequest(
            tenant_id=context.tenant_id, ticket_id=context.ticket_id,
            goal=str(payload.get("goal") or context.ticket.get("goal") or "investigate"),
            input=dict(payload.get("input") or {}),
            capability=capability,
            budget_seconds=int(payload.get("budget_seconds", 120)),
            budget_tokens=int(payload.get("budget_tokens", 16000)),
            mandate_id=(str(context.ticket["mandate_id"])
                        if context.ticket.get("mandate_id") else None),
            run_token=context.fencing_token,
            object_ref=payload.get("object_ref") or context.ticket.get("object_ref"),
            principal_id=context.ctx.principal_id,
            tools=tuple(payload.get("tools") or ()))
        # Reserve quota *before* consuming inputs: a blocked launch must not
        # swallow facts that could never be delivered again.
        with self._investigation_command(context):
            if self._purchase_plan_ready(context):
                return {"status": "completed", "skipped": "purchase_plan_already_prepared"}
            blocked, quota_window = self._reserve_quota(context, request)
            if blocked is not None:
                return blocked
            try:
                attempt = self.engine.begin_worker_attempt(
                    context.ctx, ticket_id=context.ticket_id, capability=capability,
                    runner=self._runner_name(capability), fencing_token=context.fencing_token,
                    object_ref=request.object_ref)
            except Exception:
                self._consume_usage(context, request, WorkerResult("failed", "", usage_complete=True),
                                    window_start=quota_window)
                raise

        def authorize_tool(tool: str) -> None:
            if request.tools and tool not in request.tools:
                raise MandateDenied("mandate_tool_denied")
            self.engine.authorize_tool_call(
                context.ctx, mandate_id=request.mandate_id, ticket_id=context.ticket_id,
                fencing_token=context.fencing_token, capability=capability,
                tool=tool, object_ref=request.object_ref)

        started = time.monotonic()
        try:
            tools = frozenset(request.tools)
            if attempt.tools:
                tools = (tools & attempt.tools) if tools else attempt.tools
                if not tools:
                    raise MandateDenied("mandate_tool_denied")
            bound = replace(
                request, assignment_id=attempt.assignment_id, inputs=attempt.inputs,
                object_scope=context.ctx.objects, knowledge_scopes=attempt.knowledge_scopes,
                tools=tuple(sorted(tools)), should_stop=context.cancel_check,
                authorize_tool=authorize_tool,
                budget_tokens=min(request.budget_tokens, attempt.remaining_tokens or request.budget_tokens))
            result = self.router.dispatch(context.ctx, bound, record=False)
        except Exception:
            self._settle_failed(context, request, time.monotonic() - started, quota_window)
            raise
        elapsed = time.monotonic() - started
        try:
            with self._investigation_command(context):
                if self._purchase_plan_ready(context):
                    return {"status": "completed", "skipped": "purchase_plan_already_prepared"}
                report = result.as_report(assignment_id=bound.assignment_id,
                                          fencing_token=context.fencing_token,
                                          ticket_id=context.ticket_id)
                self.engine.record_worker_result(
                    context.ctx, ticket_id=context.ticket_id, assignment_id=bound.assignment_id,
                    report=report, fencing_token=context.fencing_token)
                context.committed = True
        finally:
            self._consume_usage(context, request, result, elapsed=elapsed,
                                window_start=quota_window)
        return {"status": result.status, "assignment_id": bound.assignment_id,
                "worker": capability, "summary": result.summary,
                "usage": dict(result.usage), "usage_complete": result.usage_complete}

    def _quota_block(self, context, request) -> dict[str, Any] | None:
        blocked, _window = self._reserve_quota(context, request)
        return blocked

    def _reserve_quota(self, context, request) -> tuple[dict[str, Any] | None, str | None]:
        """Atomically reserve before starting; return the reservation window."""
        if self.quotas is None:
            return None, None
        reservation = self.quotas.reserve_many(context.tenant_id, [
            ("wall_seconds", request.budget_seconds),
            ("model_tokens", request.budget_tokens)])
        checks = reservation.get("items") or []
        denied = [item for item in checks if not item.get("allowed")]
        if not denied:
            return None, reservation.get("window_start")
        try:
            self.engine.open_attention(
                context.ctx, ticket_id=context.ticket_id,
                need_type=AttentionNeed.BUDGET.value,
                question=("The model or wall-clock quota for this tenant is exhausted. "
                          "Review the quota or wait for the next UTC day."),
                detail={"quota": denied})
        except StateTransitionRejected:
            pass
        return ({"status": "blocked", "reason": "quota_exhausted", "quota": denied},
                None)

    def _settle_failed(self, context, request, elapsed: float,
                       window_start: str | None) -> None:
        self._consume_usage(context, request, WorkerResult("failed", ""),
                            elapsed=elapsed, window_start=window_start)

    def _consume_usage(self, context, request, result, *, elapsed: float = 0.0,
                       window_start: str | None = None) -> None:
        if self.quotas is None:
            return
        usage = result.usage or {}
        if result.usage_complete:
            tokens = int(usage.get("tokens") or usage.get("total_tokens") or 0)
            self.quotas.settle(context.tenant_id, "model_tokens",
                               request.budget_tokens, tokens,
                               window_start=window_start)
        self.quotas.settle(context.tenant_id, "wall_seconds",
                           request.budget_seconds, int(max(0.0, elapsed) + 0.999),
                           window_start=window_start)

    def _runner_name(self, capability: str) -> str:
        worker = self.router.registry.get(capability)
        return worker.name if worker is not None else capability

    def _handle_route_decision(self, context: EffectContext) -> dict[str, Any]:
        from .workers import RouterRequest

        directive = None
        message = str((context.payload.get("input") or {}).get("message")
                      or context.payload.get("message") or "")
        if not message:
            return {"status": "completed", "skipped": "no_message"}
        directive = self.router.decide(RouterRequest(
            tenant_id=context.tenant_id, principal_id=context.ctx.principal_id,
            message=message, object_ref=context.payload.get("object_ref"),
            ticket_id=context.ticket_id,
            active_tickets=tuple(self._active_tickets(context.tenant_id))))
        resolution = None
        if directive.object_reference:
            resolution = self._resolve_reference(context, directive.object_reference)
        self.engine.append_event(
            context.ctx, ticket_id=context.ticket_id, kind="router_decision",
            payload={"decision": directive.decision,
                     "rationale": directive.rationale,
                     "confidence": directive.confidence,
                     "object_reference": directive.object_reference,
                     "resolution": resolution})
        return {"status": "completed", "decision": directive.decision,
                "resolution": resolution}

    def _resolve_reference(self, context: EffectContext,
                           reference: str) -> dict[str, Any] | None:
        """Turn "PO-123" into a record id, or say why that is impossible."""
        if self.resolver is None:
            return {"status": "unavailable", "reference": reference,
                    "reason": "no_business_adapter"}
        try:
            resolution = self.resolver.resolve(reference)
        except Exception as error:  # noqa: BLE001 - a lookup failure is reported
            return {"status": "error", "reference": reference,
                    "error": type(error).__name__}
        if resolution.ambiguous:
            self.engine.open_attention(
                context.ctx, ticket_id=context.ticket_id, need_type="fact",
                question=(f"{reference} matches {len(resolution.candidates)} records; "
                          "which one do you mean?"),
                detail={"reference": reference,
                        "options": [item.as_dict() for item in resolution.candidates]})
            return {"status": "ambiguous", **resolution.as_dict()}
        if resolution.resolved is None:
            return {"status": "not_found", **resolution.as_dict()}
        return {"status": "resolved", **resolution.as_dict()}

    def _active_tickets(self, tenant_id: str) -> list[dict]:
        rows = self.store.connection.execute(
            "SELECT t.id, t.state, th.object_ref FROM control_tickets t "
            "JOIN control_threads th ON th.id=t.thread_id AND th.tenant_id=t.tenant_id "
            "WHERE t.tenant_id=%s AND t.state NOT IN ('cancelled','closed') "
            "ORDER BY t.updated_at DESC LIMIT 50", (tenant_id,)).fetchall()
        self.store.connection.commit()
        return [{"ticket_id": str(row["id"]), "state": str(row["state"]),
                 "object_ref": str(row["object_ref"])} for row in rows]

    def _handle_notification(self, context: EffectContext) -> dict[str, Any]:
        need = context.payload.get("need")
        if need not in NOTIFY_NEEDS:
            # Progress, retries and ordinary model output remain timeline events.
            return {"status": "suppressed", "reason": "notification_policy",
                    "need": need}
        message = {
            "ticket_id": context.ticket_id,
            "need": need,
            "body": context.payload.get("body"),
            "message_id": self._stable_message_id(context),
        }
        if self.notifier is not None:
            # Notification failure must not roll back an already-committed
            # business fact; the effect records the attempt.
            try:
                self.notifier(message)
            except Exception as error:  # noqa: BLE001
                return {"status": "failed", "notification_error": type(error).__name__,
                        "message_id": message["message_id"]}
        return {"status": "completed", "message_id": message["message_id"]}

    def _stable_message_id(self, context: EffectContext) -> str:
        raw = f"{context.tenant_id}:{context.ticket_id}:{context.payload.get('need')}"
        return str(uuid.uuid5(uuid.NAMESPACE_URL, raw))


class DispatcherLoop:
    """Bounded single-process dispatcher loop; a supervisor can run one per host."""

    def __init__(self, dispatcher: Dispatcher, worker_id: str, *,
                 tenant_id: str | None = None, interval_seconds: float = 1.0) -> None:
        if not worker_id or interval_seconds <= 0:
            raise ValueError("invalid_dispatcher_loop")
        self.dispatcher = dispatcher
        self.worker_id = worker_id
        self.tenant_id = tenant_id
        self.interval_seconds = float(interval_seconds)

    def run(self, stop_event) -> int:
        processed = 0
        while not stop_event.is_set():
            store = getattr(self.dispatcher, "store", None)
            if store is not None:
                beat(store, service_id=f"dispatcher:{self.worker_id}",
                     tenant_id=self.tenant_id, kind="dispatcher")
            result = self.dispatcher.tick(self.worker_id, tenant_id=self.tenant_id)
            if result is None:
                stop_event.wait(self.interval_seconds)
                continue
            processed += 1
        return processed
