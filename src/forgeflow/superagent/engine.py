"""Authoritative control engine: the single writer of task-domain state.

Every state change in the Super-agent control layer goes through a command
method on this object.  ``tasks.py``, the dispatcher, the watchdog, the source
service and the Router submit *requests* here; none of them may write
``control_tickets``, ``control_assignments``, ``control_attentions``,
``control_effects`` or ``control_events`` directly.

What that buys, per the target architecture:

* a state change and its event commit in the same transaction;
* completing an effect, storing a worker result, moving a ticket and opening an
  attention can no longer half-apply;
* a late assignment result cannot win a race against a newer state, because the
  fencing token is checked inside the same transaction that writes the result;
* event sequence numbers are allocated atomically, so two processes never pick
  the same ``MAX(sequence)+1``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Iterable
from uuid import uuid4

from psycopg.types.json import Jsonb

from .contracts import (
    ACTIVE_TICKET_STATES,
    TERMINAL_TICKET_STATES,
    Admission,
    AssignmentState,
    AttentionNeed,
    EffectKind,
    EffectState,
    Mandate,
    MandateGrant,
    MandateScopeMode,
    MandateState,
    TicketState,
    WorkerReport,
    normalize_ticket_state,
    phase_for,
    side_effect_for,
    user_state_for,
)
from .identity import Role, TenantContext, TenantError
from .store import ControlStore


class StalePolicy(RuntimeError):
    pass


class TriggerConflict(RuntimeError):
    pass


class FencingError(RuntimeError):
    pass


class ControlNotFound(LookupError):
    pass


class MandateDenied(TenantError):
    """A per-call authorization failure.  Raised before any work is dispatched."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class StateTransitionRejected(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


class LateResultRejected(RuntimeError):
    """A result arrived from an attempt that no longer owns the work."""


class BudgetExhausted(RuntimeError):
    def __init__(self, code: str = "task_budget_exhausted") -> None:
        super().__init__(code)
        self.code = code


#: Legal ticket transitions.  Everything else is a programming error and is
#: rejected instead of silently persisted.
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    TicketState.QUEUED.value: frozenset({
        TicketState.RUNNING.value, TicketState.WAITING_INPUT.value,
        TicketState.WAITING_EVENT.value, TicketState.RESULT_READY.value,
        TicketState.AWAITING_APPROVAL.value,
        # A plan may be prepared and approved before any investigation effect runs.
        TicketState.EXECUTING.value,
        TicketState.BLOCKED.value, TicketState.FAILED.value,
        TicketState.CANCELLED.value, TicketState.CLOSED.value}),
    TicketState.RUNNING.value: frozenset({
        TicketState.QUEUED.value, TicketState.RESULT_READY.value,
        TicketState.WAITING_INPUT.value, TicketState.WAITING_EVENT.value,
        TicketState.AWAITING_APPROVAL.value, TicketState.EXECUTING.value,
        TicketState.BLOCKED.value, TicketState.FAILED.value,
        TicketState.CANCELLED.value, TicketState.COMPLETED.value,
        TicketState.CLOSED.value}),
    TicketState.WAITING_INPUT.value: frozenset({
        TicketState.QUEUED.value, TicketState.RUNNING.value,
        TicketState.WAITING_EVENT.value, TicketState.RESULT_READY.value,
        TicketState.BLOCKED.value, TicketState.FAILED.value,
        TicketState.CANCELLED.value, TicketState.CLOSED.value}),
    TicketState.WAITING_EVENT.value: frozenset({
        TicketState.QUEUED.value, TicketState.RUNNING.value,
        TicketState.WAITING_INPUT.value, TicketState.RESULT_READY.value,
        TicketState.BLOCKED.value, TicketState.FAILED.value,
        TicketState.CANCELLED.value, TicketState.CLOSED.value}),
    TicketState.RESULT_READY.value: frozenset({
        TicketState.QUEUED.value, TicketState.RUNNING.value,
        TicketState.WAITING_EVENT.value, TicketState.AWAITING_APPROVAL.value,
        TicketState.EXECUTING.value, TicketState.COMPLETED.value,
        TicketState.BLOCKED.value, TicketState.FAILED.value,
        TicketState.CANCELLED.value, TicketState.CLOSED.value}),
    TicketState.AWAITING_APPROVAL.value: frozenset({
        TicketState.QUEUED.value, TicketState.RUNNING.value,
        TicketState.RESULT_READY.value, TicketState.EXECUTING.value,
        TicketState.VERIFYING.value, TicketState.BLOCKED.value,
        TicketState.FAILED.value, TicketState.CANCELLED.value,
        TicketState.CLOSED.value}),
    TicketState.EXECUTING.value: frozenset({
        TicketState.VERIFYING.value, TicketState.BLOCKED.value,
        TicketState.FAILED.value, TicketState.COMPLETED.value,
        TicketState.CANCELLED.value, TicketState.CLOSED.value}),
    TicketState.VERIFYING.value: frozenset({
        TicketState.EXECUTING.value, TicketState.BLOCKED.value,
        TicketState.FAILED.value, TicketState.COMPLETED.value,
        TicketState.CANCELLED.value, TicketState.CLOSED.value}),
    TicketState.BLOCKED.value: frozenset({
        TicketState.QUEUED.value, TicketState.RUNNING.value,
        TicketState.WAITING_INPUT.value, TicketState.WAITING_EVENT.value,
        TicketState.RESULT_READY.value, TicketState.FAILED.value,
        TicketState.CANCELLED.value, TicketState.CLOSED.value}),
    # A failed task may be retried by an operator, never by a normal event.
    TicketState.FAILED.value: frozenset({
        TicketState.QUEUED.value, TicketState.BLOCKED.value,
        TicketState.CANCELLED.value, TicketState.CLOSED.value}),
    TicketState.COMPLETED.value: frozenset({TicketState.CLOSED.value}),
    TicketState.CANCELLED.value: frozenset({TicketState.CLOSED.value}),
    TicketState.CLOSED.value: frozenset(),
}


def _uuid() -> str:
    return str(uuid4())


def _now() -> datetime:
    return datetime.now(UTC)


def _goal_kind(goal: str) -> str:
    return " ".join(str(goal).lower().split())[:120]


@dataclass(frozen=True, slots=True)
class WorkerAttempt:
    assignment_id: str
    inputs: tuple[dict, ...]
    tools: frozenset[str]
    knowledge_scopes: frozenset[str] | None
    remaining_tokens: int | None


class ControlEngine:
    def __init__(self, store: ControlStore) -> None:
        self.store = store

    # ------------------------------------------------------------------ auth
    def _authorize(self, cursor, ctx: TenantContext) -> None:
        row = cursor.execute(
            "SELECT policy_version FROM control_tenants WHERE id=%s", (ctx.tenant_id,)).fetchone()
        if row is None:
            raise TenantError("tenant_not_found")
        if row["policy_version"] != ctx.policy_version:
            raise StalePolicy("policy_version_stale")
        membership = cursor.execute(
            "SELECT 1 FROM control_principals WHERE tenant_id=%s AND id=%s AND role=ANY(%s)",
            (ctx.tenant_id, ctx.principal_id, [role.value for role in ctx.roles])).fetchone()
        if membership is None:
            raise TenantError("principal_scope_denied")

    def _policy_version(self, cursor, tenant_id: str) -> int:
        row = cursor.execute(
            "SELECT policy_version FROM control_tenants WHERE id=%s", (tenant_id,)).fetchone()
        if row is None:
            raise TenantError("tenant_not_found")
        return int(row["policy_version"])

    # ------------------------------------------------------------- sequences
    def _next_sequence(self, cursor, tenant_id: str, ticket_id: str) -> int:
        """Allocate the next per-ticket event sequence atomically.

        ``ON CONFLICT DO UPDATE`` serialises concurrent writers on the ticket's
        sequence row, which the previous ``MAX(sequence)+1`` read could not.
        """
        # Serialise every writer for this ticket, not only the sequence row update:
        # a transaction-scoped advisory lock also covers a writer whose sequence
        # row was inserted by another path.
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                       (f"events:{tenant_id}:{ticket_id}",))
        row = cursor.execute(
            "INSERT INTO control_ticket_sequences(tenant_id, ticket_id, last_sequence) "
            "VALUES (%s, %s, 1) "
            "ON CONFLICT (tenant_id, ticket_id) DO UPDATE "
            "SET last_sequence = control_ticket_sequences.last_sequence + 1 "
            "RETURNING last_sequence",
            (tenant_id, ticket_id)).fetchone()
        return int(row["last_sequence"])

    def _append_event(self, cursor, tenant_id: str, ticket_id: str, kind: str,
                      payload: dict | None = None) -> int:
        sequence = self._next_sequence(cursor, tenant_id, ticket_id)
        cursor.execute(
            "INSERT INTO control_events(tenant_id, ticket_id, sequence, kind, payload) "
            "VALUES (%s, %s, %s, %s, %s)",
            (tenant_id, ticket_id, sequence, kind, Jsonb(payload or {})))
        return sequence

    # --------------------------------------------------------------- mandates
    def _mandate_from_row(self, row) -> Mandate:
        return Mandate(
            id=str(row["id"]), tenant_id=str(row["tenant_id"]),
            principal_id=str(row["principal_id"]),
            policy_version=int(row["policy_version"]),
            capabilities=frozenset(row["capabilities"] or ()),
            tools=frozenset(row["tools"] or ()),
            knowledge_scopes=frozenset(row["knowledge_scopes"] or ()),
            scope_mode=str(row["scope_mode"]),
            object_refs=frozenset(row["object_refs"] or ()),
            budget_tokens=(int(row["budget_tokens"]) if row["budget_tokens"] is not None else None),
            budget_effects=(int(row["budget_effects"])
                            if row["budget_effects"] is not None else None),
            deadline_at=row["deadline_at"], state=str(row["state"]),
            revision=int(row["revision"]))

    def issue_mandate(self, ctx: TenantContext, *, capabilities: Iterable[str] = (),
                      tools: Iterable[str] = (), knowledge_scopes: Iterable[str] = (),
                      scope_mode: str = MandateScopeMode.OBJECTS.value,
                      object_refs: Iterable[str] = (), budget_tokens: int | None = None,
                      budget_effects: int | None = None, ttl_seconds: int | None = None,
                      metadata: dict | None = None,
                      ticket_id: str | None = None) -> Mandate:
        ctx.require(Role.ADMIN, Role.PLANNER)
        if scope_mode not in {mode.value for mode in MandateScopeMode}:
            raise ValueError("invalid_mandate_scope")
        if (metadata or {}).get("origin") == "trigger_admission":
            raise ValueError("reserved_mandate_origin")
        capabilities = tuple(str(item) for item in capabilities)
        tools = tuple(str(item) for item in tools)
        knowledge_scopes = tuple(str(item) for item in knowledge_scopes)
        object_refs = tuple(str(item) for item in object_refs)
        if scope_mode == MandateScopeMode.OBJECTS.value and not object_refs:
            # An object-scoped mandate with no objects authorises nothing; that
            # is a caller bug, not a way to obtain tenant-wide access.
            raise ValueError("mandate_object_refs_required")
        if budget_tokens is not None and int(budget_tokens) <= 0:
            raise ValueError("invalid_mandate_budget")
        if budget_effects is not None and int(budget_effects) <= 0:
            raise ValueError("invalid_mandate_budget")
        deadline = _now() + timedelta(seconds=int(ttl_seconds)) if ttl_seconds else None
        mandate_id = _uuid()
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            policy_version = self._policy_version(cursor, ctx.tenant_id)
            cursor.execute(
                "INSERT INTO control_mandates(id, tenant_id, principal_id, policy_version, "
                "capabilities, tools, knowledge_scopes, scope_mode, object_refs, "
                "budget_tokens, budget_effects, deadline_at, metadata, source_ticket_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (mandate_id, ctx.tenant_id, ctx.principal_id, policy_version,
                 list(capabilities), list(tools), list(knowledge_scopes), scope_mode,
                 list(object_refs), budget_tokens, budget_effects, deadline,
                 Jsonb(metadata or {}), ticket_id))
        return Mandate(
            mandate_id, ctx.tenant_id, ctx.principal_id, policy_version,
            frozenset(capabilities), frozenset(tools), frozenset(knowledge_scopes),
            scope_mode, frozenset(object_refs), budget_tokens, budget_effects,
            deadline, MandateState.ACTIVE.value, 1)

    def get_mandate(self, ctx: TenantContext, mandate_id: str) -> Mandate:
        ctx.assert_tenant(ctx.tenant_id)
        row = self.store.connection.execute(
            "SELECT * FROM control_mandates WHERE id=%s AND tenant_id=%s",
            (mandate_id, ctx.tenant_id)).fetchone()
        if row is None:
            raise ControlNotFound("mandate_not_found")
        return self._mandate_from_row(row)

    def revoke_mandate(self, ctx: TenantContext, mandate_id: str, *,
                       reason: str = "revoked") -> int:
        """Revoke a mandate server-side.

        Running effects whose side effect is a business write are moved to
        reconciliation instead of being allowed to drift; everything else stops
        being dispatched.
        """
        ctx.require(Role.ADMIN)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            row = cursor.execute(
                "UPDATE control_mandates SET state='revoked', revoked_at=now(), "
                "revoke_reason=%s, revision=revision+1 "
                "WHERE id=%s AND tenant_id=%s AND state='active' RETURNING id",
                (str(reason)[:200], mandate_id, ctx.tenant_id)).fetchone()
            if row is None:
                raise ControlNotFound("mandate_not_active")
            tickets = cursor.execute(
                "SELECT id FROM control_tickets WHERE tenant_id=%s AND mandate_id=%s "
                "AND state <> 'closed' ORDER BY id FOR UPDATE",
                (ctx.tenant_id, mandate_id)).fetchall()
            for ticket in tickets:
                held = cursor.execute(
                    "UPDATE control_effects SET state='pending', lease_owner=NULL, "
                    "lease_expires_at=NULL, fencing_token=NULL, updated_at=now() "
                    "WHERE tenant_id=%s AND ticket_id=%s AND state='pending' RETURNING id",
                    (ctx.tenant_id, ticket["id"])).fetchall()
                stopped = cursor.execute(
                    "UPDATE control_effects SET state='cancelled', updated_at=now() "
                    "WHERE tenant_id=%s AND ticket_id=%s AND state='running' "
                    "AND kind='launch_worker' RETURNING fencing_token",
                    (ctx.tenant_id, ticket["id"])).fetchall()
                for effect in stopped:
                    self.retire_worker(cursor, ctx.tenant_id, ticket["id"],
                                       effect["fencing_token"], AssignmentState.CANCELLED.value)
                reconciled = cursor.execute(
                    "UPDATE control_effects SET state='reconcile_required', "
                    "reconcile_state='unknown', updated_at=now() "
                    "WHERE tenant_id=%s AND ticket_id=%s AND state='running' "
                    "AND side_effect_class='business_write' RETURNING id",
                    (ctx.tenant_id, ticket["id"])).fetchall()
                cursor.execute(
                    "DELETE FROM control_task_dependencies WHERE tenant_id=%s AND ticket_id=%s "
                    "AND state='pending'", (ctx.tenant_id, ticket["id"]))
                self._append_event(cursor, ctx.tenant_id, ticket["id"], "mandate_revoked", {
                    "mandate_id": mandate_id, "reason": str(reason)[:200],
                    "held_effects": [str(item["id"]) for item in held],
                    "reconciling_effects": [str(item["id"]) for item in reconciled]})
                self._transition(cursor, ctx.tenant_id, ticket["id"],
                                 TicketState.BLOCKED.value, reason="mandate_revoked")
                if reconciled:
                    self._open_attention(cursor, ctx.tenant_id, ticket["id"],
                                         AttentionNeed.RESULT_UNKNOWN.value,
                                         "Authorization was revoked during an ERP write. "
                                         "The operation result is unknown and must be "
                                         "reconciled against the original receipt.",
                                         detail={"mandate_id": mandate_id})
                else:
                    self._open_attention(cursor, ctx.tenant_id, ticket["id"],
                                         AttentionNeed.RULE.value,
                                         "Authorization for this work was revoked. Review "
                                         "whether the task should be re-authorized.",
                                         detail={"mandate_id": mandate_id})
            return len(tickets)

    def expire_mandates(self, *, now: datetime | None = None) -> int:
        moment = now or _now()
        with self.store.transaction() as cursor:
            rows = cursor.execute(
                "UPDATE control_mandates SET state='expired', revision=revision+1, "
                "revoked_at=%s, revoke_reason='deadline_passed' "
                "WHERE state='active' AND deadline_at IS NOT NULL AND deadline_at < %s "
                "RETURNING id", (moment, moment)).fetchall()
        return len(rows)

    def _worker_mandate(self, cursor, ctx: TenantContext, *, mandate_id: str,
                        capability: str, object_ref: str | None, ticket_id: str | None,
                        tool: str | None = None, cost_tokens: int = 0,
                        active: bool = False) -> Mandate:
        row = cursor.execute(
            "SELECT * FROM control_mandates WHERE id=%s AND tenant_id=%s FOR UPDATE",
            (mandate_id, ctx.tenant_id)).fetchone()
        if row is None:
            raise MandateDenied("mandate_not_found")
        mandate = self._mandate_from_row(row)
        if mandate.state != MandateState.ACTIVE.value:
            raise MandateDenied("mandate_not_active")
        current_policy = self._policy_version(cursor, ctx.tenant_id)
        if mandate.policy_version != current_policy:
            raise MandateDenied("mandate_policy_stale")
        if mandate.deadline_at is not None and mandate.deadline_at < _now():
            raise MandateDenied("mandate_expired")
        if mandate.principal_id != ctx.principal_id:
            raise MandateDenied("mandate_principal_mismatch")
        if not mandate.permits_capability(capability):
            raise MandateDenied("mandate_capability_denied")
        if tool and not mandate.permits_tool(tool):
            raise MandateDenied("mandate_tool_denied")
        if object_ref is not None and not mandate.permits_object(object_ref):
            raise MandateDenied("mandate_object_denied")
        if ticket_id is not None:
            ticket = cursor.execute(
                "SELECT mandate_id, state, deadline_at FROM control_tickets "
                "WHERE id=%s AND tenant_id=%s", (ticket_id, ctx.tenant_id)).fetchone()
            if ticket is None:
                raise MandateDenied("ticket_not_found")
            if ticket["mandate_id"] is not None and str(ticket["mandate_id"]) != mandate.id:
                raise MandateDenied("mandate_ticket_mismatch")
            if ticket["deadline_at"] and ticket["deadline_at"] <= _now():
                raise MandateDenied("ticket_deadline_exceeded")
            if normalize_ticket_state(ticket["state"]) in {
                    TicketState.CANCELLED.value, TicketState.CLOSED.value}:
                raise MandateDenied("ticket_not_active")
        if mandate.budget_effects is not None and ticket_id is not None:
            used = cursor.execute(
                "SELECT count(*) AS count FROM control_assignments "
                "WHERE tenant_id=%s AND ticket_id=%s", (ctx.tenant_id, ticket_id)).fetchone()
            # A running worker already occupies one of the allowed attempts.
            if int(used["count"]) + (0 if active else 1) > mandate.budget_effects:
                raise MandateDenied("mandate_effect_budget_exhausted")
        if mandate.budget_tokens is not None and ticket_id is not None:
            spent = cursor.execute(
                "SELECT COALESCE(sum(spent_tokens), 0) AS tokens FROM control_tickets "
                "WHERE tenant_id=%s AND id=%s", (ctx.tenant_id, ticket_id)).fetchone()
            if int(spent["tokens"]) + max(0, int(cost_tokens)) > int(mandate.budget_tokens):
                raise MandateDenied("mandate_token_budget_exhausted")
        return mandate

    def authorize_tool_call(self, ctx: TenantContext, *, mandate_id: str, capability: str,
                            tool: str, object_ref: str | None = None,
                            ticket_id: str | None = None,
                            cost_tokens: int = 0, fencing_token: str | None = None) -> MandateGrant:
        """Re-validate authority for one tool call against the persisted mandate.

        Called on *every* tool invocation, so revocation, policy changes and
        budget exhaustion take effect immediately rather than at the next
        session boundary.
        """
        ctx.assert_tenant(ctx.tenant_id)
        if not tool:
            raise MandateDenied("tool_required")
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            mandate = self._worker_mandate(
                cursor, ctx, mandate_id=mandate_id, capability=capability, tool=tool,
                object_ref=object_ref, ticket_id=ticket_id, cost_tokens=cost_tokens,
                active=fencing_token is not None)
            if fencing_token is not None:
                lease = self._worker_lease(cursor, ctx, ticket_id, fencing_token, mandate)
                binding = lease["worker_binding"]
                if not binding or binding["version"] != lease["version"]:
                    raise StateTransitionRejected("worker_version_changed")
        return MandateGrant(mandate.id, mandate.tenant_id, mandate.principal_id,
                            capability, object_ref, mandate.policy_version,
                            mandate.deadline_at)

    # ------------------------------------------------------------- admission
    def admit_trigger(self, ctx: TenantContext, *, source_id: str, external_event_id: str,
                      payload_hash: str, object_ref: str, goal: str,
                      initial_effect_kind: str | None = EffectKind.ASSESS.value,
                      initial_payload: dict[str, Any] | None = None,
                      goal_kind: str | None = None, mandate_id: str | None = None,
                      merge: bool = True, occurred_at: datetime | None = None,
                      trust_level: str = "untrusted",
                      capability: str | None = None,
                      idempotency_key: str | None = None,
                      cancellation_key: str | None = None,
                      legacy_ticket_id: str | None = None) -> Admission:
        ctx.require(Role.ADMIN, Role.PLANNER)
        ctx.assert_tenant(ctx.tenant_id)
        if not source_id or not external_event_id or not payload_hash or not object_ref or not goal:
            raise ValueError("trigger_fields_required")
        resolved_kind = goal_kind or _goal_kind(goal)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            trigger_id = _uuid()
            inserted = cursor.execute(
                "INSERT INTO control_triggers(id, tenant_id, source_id, external_event_id, "
                "payload_hash, occurred_at) VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, source_id, external_event_id) DO NOTHING RETURNING id",
                (trigger_id, ctx.tenant_id, source_id, external_event_id, payload_hash,
                 occurred_at)).fetchone()
            if inserted is None:
                existing = cursor.execute(
                    "SELECT id, payload_hash FROM control_triggers "
                    "WHERE tenant_id=%s AND source_id=%s AND external_event_id=%s",
                    (ctx.tenant_id, source_id, external_event_id)).fetchone()
                if existing is None:
                    raise RuntimeError("trigger_admission_race")
                if existing["payload_hash"] != payload_hash:
                    # Same stable event id, different body: alarm, never overwrite.
                    raise TriggerConflict("external_event_payload_changed")
                admission = cursor.execute(
                    "SELECT ticket_id FROM control_trigger_admissions WHERE trigger_id=%s",
                    (existing["id"],)).fetchone()
                if admission is None:
                    raise RuntimeError("trigger_admission_missing")
                if cancellation_key:
                    original_ticket = str(admission["ticket_id"])
                    if legacy_ticket_id and original_ticket != legacy_ticket_id:
                        raise TriggerConflict("legacy_cancellation_ticket_conflict")
                    thread_id = self._resolve_thread(cursor, ctx.tenant_id, object_ref)
                    self._cancellation_ticket(cursor, ctx.tenant_id, thread_id,
                                              cancellation_key, original_ticket)
                return Admission(str(existing["id"]), str(admission["ticket_id"]),
                                 duplicate=True, thread_id=None, mandate_id=None)

            thread_id = self._resolve_thread(cursor, ctx.tenant_id, object_ref)
            if cancellation_key:
                attached_ticket = self._cancellation_ticket(
                    cursor, ctx.tenant_id, thread_id, cancellation_key, legacy_ticket_id)
            else:
                attached_ticket = (self._active_ticket_in_thread(cursor, ctx.tenant_id, thread_id,
                                                                 resolved_kind)
                                   if merge else None)
            if cancellation_key and attached_ticket:
                resolved_mandate = attached_ticket["mandate_id"]
                resolved_mandate = str(resolved_mandate) if resolved_mandate else None
            else:
                resolved_mandate = self._resolve_mandate(
                    cursor, ctx, mandate_id=mandate_id, object_ref=object_ref,
                    capability=capability, goal=goal)
            input_body = {"source_id": source_id, "external_event_id": external_event_id,
                          "object_ref": object_ref, "payload_hash": payload_hash,
                          "facts": (initial_payload or {}).get("input", {})}
            if attached_ticket is not None:
                ticket_id = str(attached_ticket["id"])
                input_id = self._insert_input(
                    cursor, ctx.tenant_id, ticket_id, trigger_id=trigger_id,
                    body=input_body,
                    kind="event", dedupe_key=f"trigger:{trigger_id}",
                    payload_hash=payload_hash, trust_level=trust_level)
                cursor.execute(
                    "INSERT INTO control_trigger_admissions(trigger_id, ticket_id) "
                    "VALUES (%s, %s) ON CONFLICT DO NOTHING", (trigger_id, ticket_id))
                cursor.execute(
                    "UPDATE control_threads SET revision=revision+1 WHERE id=%s", (thread_id,))
                self._append_event(cursor, ctx.tenant_id, ticket_id, "input_attached", {
                    "trigger_id": trigger_id, "source_id": source_id,
                    "object_ref": object_ref, "input_id": input_id})
                current = normalize_ticket_state(attached_ticket["state"])
                if not cancellation_key and current == TicketState.WAITING_EVENT.value:
                    queued = cursor.execute(
                        "SELECT count(*) AS count FROM control_effects WHERE tenant_id=%s "
                        "AND ticket_id=%s AND state='pending'",
                        (ctx.tenant_id, ticket_id)).fetchone()["count"]
                    # An observed-only ticket has no pending work; a new event
                    # promotes it into an actual investigation.
                    self._transition(cursor, ctx.tenant_id, ticket_id,
                                     TicketState.QUEUED.value,
                                     reason="new_input" if int(queued) else "observe_promoted")
                if not cancellation_key:
                    self._wake_ticket(cursor, ctx.tenant_id, ticket_id)
                return Admission(str(trigger_id), ticket_id, duplicate=False,
                                 thread_id=thread_id, mandate_id=resolved_mandate,
                                 attached=True, input_id=input_id)

            ticket_id = _uuid()
            cursor.execute(
                "INSERT INTO control_tickets(id, tenant_id, thread_id, goal, goal_kind, state, "
                "policy_version, mandate_id, created_by, progress_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())",
                (ticket_id, ctx.tenant_id, thread_id, goal, resolved_kind,
                 TicketState.QUEUED.value, ctx.policy_version, resolved_mandate,
                 ctx.principal_id))
            cursor.execute(
                "INSERT INTO control_trigger_admissions(trigger_id, ticket_id) VALUES (%s, %s)",
                (trigger_id, ticket_id))
            if cancellation_key:
                cursor.execute("UPDATE control_tickets SET cancellation_key=%s WHERE id=%s",
                               (cancellation_key, ticket_id))
                self._insert_input(cursor, ctx.tenant_id, ticket_id, body=input_body,
                                   trigger_id=trigger_id, dedupe_key=f"trigger:{trigger_id}",
                                   payload_hash=payload_hash, trust_level=trust_level)
            cursor.execute(
                "INSERT INTO control_subscriptions(id, tenant_id, object_ref, ticket_id) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, object_ref, ticket_id) "
                "DO NOTHING", (_uuid(), ctx.tenant_id, object_ref, ticket_id))
            self._append_event(cursor, ctx.tenant_id, ticket_id, "ticket_admitted", {
                "trigger_id": trigger_id, "object_ref": object_ref,
                "mandate_id": resolved_mandate, "goal_kind": resolved_kind,
                "observed_only": initial_effect_kind is None})
            if initial_effect_kind is None:
                # "observe" policy: record the work that would have been triggered
                # without spending model budget or disturbing a user.
                self._transition(cursor, ctx.tenant_id, ticket_id,
                                 TicketState.WAITING_EVENT.value, reason="observe_only")
            else:
                self.promise_effect(
                    cursor, tenant_id=ctx.tenant_id, ticket_id=ticket_id,
                    kind=initial_effect_kind,
                    payload={"source_id": source_id, "external_event_id": external_event_id,
                             "goal": goal, "object_ref": object_ref,
                             "mandate_id": resolved_mandate,
                             "capability": capability or initial_payload_get(initial_payload),
                             **(initial_payload or {})},
                    idempotency_key=idempotency_key,
                    mandate_id=resolved_mandate)
            return Admission(str(trigger_id), ticket_id, duplicate=False,
                             thread_id=thread_id, mandate_id=resolved_mandate)

    def _cancellation_ticket(self, cursor, tenant_id: str, thread_id: str, key: str,
                             legacy_ticket_id: str | None):
        # Both channels lock the same order even when it has no ticket yet.
        # Completed occurrences can still receive evidence without waking work.
        cursor.execute("SELECT id FROM control_threads WHERE id=%s FOR UPDATE", (thread_id,))
        ticket = cursor.execute(
            "SELECT id, state, mandate_id FROM control_tickets WHERE tenant_id=%s "
            "AND cancellation_key=%s FOR UPDATE", (tenant_id, key)).fetchone()
        if legacy_ticket_id:
            if ticket is None:
                ticket = cursor.execute(
                    "UPDATE control_tickets SET cancellation_key=%s WHERE tenant_id=%s "
                    "AND id=%s AND cancellation_key IS NULL RETURNING id, state, mandate_id",
                    (key, tenant_id, legacy_ticket_id)).fetchone()
            if ticket is None or str(ticket["id"]) != legacy_ticket_id:
                raise TriggerConflict("legacy_cancellation_ticket_conflict")
        return ticket

    def _resolve_thread(self, cursor, tenant_id: str, object_ref: str) -> str:
        row = cursor.execute(
            "SELECT id FROM control_threads WHERE tenant_id=%s AND object_ref=%s",
            (tenant_id, object_ref)).fetchone()
        if row is not None:
            return str(row["id"])
        thread_id = _uuid()
        inserted = cursor.execute(
            "INSERT INTO control_threads(id, tenant_id, object_ref) VALUES (%s, %s, %s) "
            "ON CONFLICT (tenant_id, object_ref) DO NOTHING RETURNING id",
            (thread_id, tenant_id, object_ref)).fetchone()
        if inserted is not None:
            return thread_id
        existing = cursor.execute(
            "SELECT id FROM control_threads WHERE tenant_id=%s AND object_ref=%s",
            (tenant_id, object_ref)).fetchone()
        return str(existing["id"])

    def _active_ticket_in_thread(self, cursor, tenant_id: str, thread_id: str,
                                 goal_kind: str) -> dict | None:
        row = cursor.execute(
            "SELECT id, state FROM control_tickets "
            "WHERE tenant_id=%s AND thread_id=%s AND goal_kind=%s AND state = ANY(%s) "
            "ORDER BY created_at DESC LIMIT 1",
            (tenant_id, thread_id, goal_kind,
             [state.value for state in ACTIVE_TICKET_STATES])).fetchone()
        return dict(row) if row is not None else None

    def _resolve_mandate(self, cursor, ctx: TenantContext, *, mandate_id: str | None,
                         object_ref: str, capability: str | None, goal: str) -> str | None:
        if mandate_id is not None:
            row = cursor.execute(
                "SELECT * FROM control_mandates WHERE id=%s AND tenant_id=%s FOR UPDATE",
                (mandate_id, ctx.tenant_id)).fetchone()
            if row is None:
                raise MandateDenied("mandate_not_found")
            mandate = self._mandate_from_row(row)
            if mandate.state != MandateState.ACTIVE.value:
                raise MandateDenied("mandate_not_active")
            if mandate.principal_id != ctx.principal_id:
                raise MandateDenied("mandate_principal_mismatch")
            if mandate.policy_version != self._policy_version(cursor, ctx.tenant_id):
                raise MandateDenied("mandate_policy_stale")
            if not mandate.permits_object(object_ref):
                raise MandateDenied("mandate_object_denied")
            if capability and not mandate.permits_capability(capability):
                raise MandateDenied("mandate_capability_denied")
            return mandate.id
        # An admitted trigger is itself a bounded mandate request from the
        # authenticated principal: exactly this object, exactly this goal.
        new_id = _uuid()
        cursor.execute(
            "INSERT INTO control_mandates(id, tenant_id, principal_id, policy_version, "
            "capabilities, scope_mode, object_refs, metadata) "
            "VALUES (%s, %s, %s, %s, %s, 'objects', %s, %s)",
            (new_id, ctx.tenant_id, ctx.principal_id,
             self._policy_version(cursor, ctx.tenant_id),
             [capability] if capability else [], [object_ref],
             Jsonb({"goal": goal, "origin": "trigger_admission"})))
        return new_id

    def _insert_input(self, cursor, tenant_id: str, ticket_id: str, *, body: dict,
                      kind: str = "event", dedupe_key: str | None = None,
                      payload_hash: str | None = None, trigger_id: str | None = None,
                      trust_level: str = "untrusted") -> str | None:
        if dedupe_key is not None:
            existing = cursor.execute(
                "SELECT id FROM control_inputs WHERE tenant_id=%s AND ticket_id=%s "
                "AND dedupe_key=%s", (tenant_id, ticket_id, dedupe_key)).fetchone()
            if existing is not None:
                return str(existing["id"])
        input_id = _uuid()
        cursor.execute(
            "INSERT INTO control_inputs(id, tenant_id, ticket_id, trigger_id, trust_level, "
            "body, kind, dedupe_key, payload_hash, state) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')",
            (input_id, tenant_id, ticket_id, trigger_id, trust_level, Jsonb(body),
             kind, dedupe_key, payload_hash))
        return input_id

    def attach_input(self, ctx: TenantContext, *, ticket_id: str, body: dict,
                     kind: str = "user_message", dedupe_key: str | None = None,
                     trust_level: str = "untrusted",
                     payload_hash: str | None = None) -> str:
        """Attach a new piece of context to an existing ticket.

        Context is data, never authority: attaching a message does not widen the
        ticket's mandate, tenant or object scope (plan section 4.2).
        """
        ctx.require(Role.ADMIN, Role.PLANNER, Role.APPROVER)
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            ticket = cursor.execute(
                "SELECT id, state FROM control_tickets WHERE id=%s AND tenant_id=%s FOR UPDATE",
                (ticket_id, ctx.tenant_id)).fetchone()
            if ticket is None:
                raise ControlNotFound("ticket_not_found")
            state = normalize_ticket_state(ticket["state"])
            if state in {TicketState.CANCELLED.value, TicketState.CLOSED.value}:
                raise StateTransitionRejected("ticket_not_active",
                                              f"cannot attach input to {state}")
            input_id = self._insert_input(
                cursor, ctx.tenant_id, ticket_id, body=body, kind=kind,
                dedupe_key=dedupe_key, payload_hash=payload_hash,
                trust_level=trust_level)
            self._append_event(cursor, ctx.tenant_id, ticket_id, "input_attached", {
                "input_id": input_id, "kind": kind})
            if state == TicketState.WAITING_EVENT.value:
                self._transition(cursor, ctx.tenant_id, ticket_id,
                                 TicketState.QUEUED.value, reason="new_input")
            self._wake_ticket(cursor, ctx.tenant_id, ticket_id)
            return str(input_id)

    # ----------------------------------------------------------- state machine
    def _transition(self, cursor, tenant_id: str, ticket_id: str, to_state: str, *,
                    reason: str | None = None, expected: str | None = None) -> str:
        row = cursor.execute(
            "SELECT state, version FROM control_tickets WHERE id=%s AND tenant_id=%s FOR UPDATE",
            (ticket_id, tenant_id)).fetchone()
        if row is None:
            raise ControlNotFound("ticket_not_found")
        current = normalize_ticket_state(row["state"])
        target = normalize_ticket_state(to_state)
        if expected is not None and current != normalize_ticket_state(expected):
            raise StateTransitionRejected("unexpected_ticket_state",
                                          f"expected {expected}, found {current}")
        if current == target:
            return current
        # Any live state may fall back into a "choke" state: it needs a person,
        # it failed, or it was stopped.  Forward progress and reopening are still
        # governed by the explicit table.
        choke = {TicketState.WAITING_INPUT.value, TicketState.BLOCKED.value,
                 TicketState.FAILED.value, TicketState.CANCELLED.value}
        allowed = ALLOWED_TRANSITIONS.get(current, frozenset())
        if target not in allowed:
            reopening = (target in choke and current not in TERMINAL_TICKET_STATES
                         and current != TicketState.CLOSED.value)
            if not reopening:
                raise StateTransitionRejected(
                    "illegal_ticket_transition", f"{current} -> {target}")
        return self._record_transition(cursor, tenant_id, ticket_id, current, target, reason)

    def _record_transition(self, cursor, tenant_id, ticket_id, current, target, reason):
        """Persist a checked transition while holding the ticket row lock."""
        cursor.execute(
            "UPDATE control_tickets SET state=%s, version=version+1, updated_at=now(), "
            "stop_reason=COALESCE(%s, stop_reason), "
            "closed_at=CASE WHEN %s IN ('completed','cancelled','closed') THEN now() "
            "ELSE closed_at END WHERE id=%s AND tenant_id=%s",
            (target, reason, target, ticket_id, tenant_id))
        self._append_event(cursor, tenant_id, ticket_id, "ticket_state", {
            "from": current, "to": target, "reason": reason})
        if target in {TicketState.COMPLETED.value, TicketState.CANCELLED.value,
                      TicketState.CLOSED.value, TicketState.FAILED.value}:
            self._deactivate_subscriptions(cursor, tenant_id, ticket_id)
        return target

    def transition_ticket(self, ctx: TenantContext, *, ticket_id: str, to_state: str,
                          reason: str | None = None,
                          expected: str | None = None) -> dict:
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            state = self._transition(cursor, ctx.tenant_id, ticket_id, to_state,
                                     reason=reason, expected=expected)
        return self.get_ticket(ctx, ticket_id) | {"state": state}

    def _deactivate_subscriptions(self, cursor, tenant_id: str, ticket_id: str) -> None:
        cursor.execute(
            "UPDATE control_subscriptions SET active=false, deactivated_at=now() "
            "WHERE tenant_id=%s AND ticket_id=%s AND active", (tenant_id, ticket_id))

    def _wake_ticket(self, cursor, tenant_id: str, ticket_id: str) -> None:
        """Release pending effects whose ticket was parked for an attention."""
        cursor.execute(
            "UPDATE control_effects SET available_at=now(), updated_at=now() "
            "WHERE tenant_id=%s AND ticket_id=%s AND state='pending' "
            "AND available_at > now()", (tenant_id, ticket_id))

    def record_progress(self, ctx: TenantContext, *, ticket_id: str, kind: str,
                        tokens: int = 0, effects: int = 0) -> None:
        """Record that a ticket actually advanced.

        Heartbeats prove a process is alive; this proves the *work* moved, which
        is what the progress watchdog watches.
        """
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            cursor.execute(
                "UPDATE control_tickets SET progress_at=now(), progress_kind=%s, "
                "spent_tokens=spent_tokens + %s, spent_effects=spent_effects + %s, "
                "updated_at=now() WHERE id=%s AND tenant_id=%s",
                (str(kind)[:120], max(0, int(tokens)), max(0, int(effects)),
                 ticket_id, ctx.tenant_id))

    # -------------------------------------------------------------- effects
    def promise_effect(self, cursor, *, tenant_id: str, ticket_id: str, kind: str,
                       payload: dict | None = None, available_at: datetime | None = None,
                       total_deadline_at: datetime | None = None,
                       idempotency_key: str | None = None,
                       mandate_id: str | None = None) -> str:
        """Queue one effect.  Callable inside a caller-owned transaction."""
        side_effect = side_effect_for(kind)
        effect_id = _uuid()
        cursor.execute(
            "INSERT INTO control_effects(id, tenant_id, ticket_id, kind, payload, state, "
            "available_at, side_effect_class, total_deadline_at, idempotency_key, mandate_id) "
            "VALUES (%s, %s, %s, %s, %s, 'pending', "
            "COALESCE(%s::timestamptz, now()), %s, %s, %s, %s)",
            (effect_id, tenant_id, ticket_id, str(kind), Jsonb(payload or {}),
             available_at, side_effect.value, total_deadline_at, idempotency_key, mandate_id))
        return effect_id

    def request_effect(self, ctx: TenantContext, *, ticket_id: str, kind: str,
                       payload: dict | None = None,
                       idempotency_key: str | None = None, reuse_active: bool = False) -> str:
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            ticket = cursor.execute(
                "SELECT mandate_id, state FROM control_tickets WHERE id=%s AND tenant_id=%s"
                + (" FOR UPDATE" if reuse_active else ""),
                (ticket_id, ctx.tenant_id)).fetchone()
            if ticket is None:
                raise ControlNotFound("ticket_not_found")
            if normalize_ticket_state(ticket["state"]) in {
                    TicketState.CANCELLED.value, TicketState.CLOSED.value}:
                raise StateTransitionRejected("ticket_not_active")
            if reuse_active:
                row = cursor.execute(
                    "SELECT id FROM control_effects WHERE tenant_id=%s AND ticket_id=%s "
                    "AND kind=%s AND idempotency_key=%s AND payload=%s AND state IN ('pending','running') "
                    "ORDER BY created_at DESC LIMIT 1",
                    (ctx.tenant_id, ticket_id, kind, idempotency_key, Jsonb(payload or {}))).fetchone()
                if row is not None:
                    return str(row["id"])
            effect_id = self.promise_effect(
                cursor, tenant_id=ctx.tenant_id, ticket_id=ticket_id, kind=kind,
                payload=payload, idempotency_key=idempotency_key,
                mandate_id=(str(ticket["mandate_id"]) if ticket["mandate_id"] else None))
            self._append_event(cursor, ctx.tenant_id, ticket_id, "effect_requested", {
                "effect_id": effect_id, "kind": str(kind)})
        return effect_id

    def claim_effect(self, worker_id: str, lease_seconds: int = 60,
                     tenant_id: str | None = None,
                     ticket_id: str | None = None,
                     effect_id: str | None = None) -> dict[str, Any] | None:
        """Claim one runnable effect, refusing work that is no longer authorised."""
        if not worker_id or lease_seconds < 1:
            raise ValueError("invalid_lease")
        token = _uuid()
        with self.store.transaction() as cursor:
            query = (
                "SELECT e.* FROM control_effects e "
                "JOIN control_tickets t ON t.id=e.ticket_id AND t.tenant_id=e.tenant_id "
                "WHERE e.state='pending' AND e.available_at <= now() "
                "AND (e.kind <> 'launch_worker' OR (NOT EXISTS ("
                "  SELECT 1 FROM control_attentions a WHERE a.tenant_id=e.tenant_id "
                "  AND a.ticket_id=e.ticket_id AND a.state='open' AND a.blocking) AND NOT EXISTS ("
                "  SELECT 1 FROM control_effects other WHERE other.tenant_id=e.tenant_id "
                "  AND other.ticket_id=e.ticket_id AND other.id<>e.id AND other.kind=e.kind "
                "  AND (other.state='running' OR (other.state='pending' "
                "       AND other.worker_binding IS NOT NULL AND e.worker_binding IS NULL))))) "
                "AND t.state NOT IN ('cancelled','closed') "
                "AND (t.deadline_at IS NULL OR t.deadline_at > now()) "
                "AND NOT EXISTS (SELECT 1 FROM control_task_dependencies d "
                "                WHERE d.tenant_id=e.tenant_id AND d.ticket_id=e.ticket_id "
                "                AND d.state='pending') "
                + ("AND e.tenant_id=%s " if tenant_id else "")
                + ("AND e.ticket_id=%s " if ticket_id else "")
                + ("AND e.id=%s " if effect_id else "")
                + "ORDER BY e.available_at, e.created_at FOR UPDATE OF t, e SKIP LOCKED LIMIT 1")
            params: list[Any] = []
            if tenant_id:
                params.append(tenant_id)
            if ticket_id:
                params.append(ticket_id)
            if effect_id:
                params.append(effect_id)
            row = cursor.execute(query, tuple(params)).fetchone()
            if row is None:
                return None
            blocked = self._claim_preconditions(cursor, row)
            if blocked is not None:
                return None
            cursor.execute(
                "UPDATE control_effects SET state='running', lease_owner=%s, "
                "lease_expires_at=%s, attempt=attempt+1, fencing_token=%s, updated_at=now() "
                "WHERE id=%s",
                (worker_id, _now() + timedelta(seconds=lease_seconds), token, row["id"]))
            row = cursor.execute(
                "SELECT * FROM control_effects WHERE id=%s", (row["id"],)).fetchone()
            result = dict(row)
            result.update(id=str(row["id"]), ticket_id=str(row["ticket_id"]),
                          state=EffectState.RUNNING.value, lease_owner=worker_id,
                          fencing_token=token,
                          lease_expires_at=_now() + timedelta(seconds=lease_seconds),
                          attempt=int(row["attempt"]))
            return result

    def _claim_preconditions(self, cursor, effect_row) -> str | None:
        """Fail closed when a claim would run unauthorised or stale work."""
        tenant_id = str(effect_row["tenant_id"])
        ticket_id = str(effect_row["ticket_id"])
        ticket = cursor.execute(
            "SELECT mandate_id, deadline_at FROM control_tickets "
            "WHERE id=%s AND tenant_id=%s", (ticket_id, tenant_id)).fetchone()
        if ticket is None:
            return "ticket_missing"
        if ticket["deadline_at"] is not None and ticket["deadline_at"] < _now():
            cursor.execute(
                "UPDATE control_effects SET state='failed', updated_at=now() WHERE id=%s",
                (effect_row["id"],))
            self._append_event(cursor, tenant_id, ticket_id, "task_deadline_exceeded", {
                "effect_id": str(effect_row["id"])})
            self._transition(cursor, tenant_id, ticket_id, TicketState.BLOCKED.value,
                             reason="task_deadline_exceeded")
            self._open_attention(cursor, tenant_id, ticket_id, AttentionNeed.BUDGET.value,
                                 "This task passed its total deadline before the work "
                                 "finished. Review whether it should be re-authorized.")
            return "task_deadline_exceeded"
        mandate_ref = ticket["mandate_id"] or effect_row["mandate_id"]
        if not mandate_ref:
            return None
        mandate = cursor.execute(
            "SELECT * FROM control_mandates WHERE id=%s AND tenant_id=%s",
            (mandate_ref, tenant_id)).fetchone()
        if mandate is None:
            self._abort_effect(cursor, tenant_id, ticket_id, str(effect_row["id"]),
                               "mandate_unavailable")
            return "mandate_unavailable"
        if str(mandate["state"]) != MandateState.ACTIVE.value:
            self._abort_effect(cursor, tenant_id, ticket_id, str(effect_row["id"]),
                               "mandate_revoked")
            return "mandate_revoked"
        if int(mandate["policy_version"]) != self._policy_version(cursor, tenant_id):
            cursor.execute(
                "UPDATE control_mandates SET state='expired', revision=revision+1, "
                "revoked_at=now(), revoke_reason='policy_changed' "
                "WHERE id=%s AND state='active'", (mandate["id"],))
            self._abort_effect(cursor, tenant_id, ticket_id, str(effect_row["id"]),
                               "mandate_policy_stale")
            return "mandate_policy_stale"
        return None

    def _abort_effect(self, cursor, tenant_id: str, ticket_id: str, effect_id: str,
                      code: str) -> None:
        cursor.execute(
            "UPDATE control_effects SET state='failed', updated_at=now() WHERE id=%s",
            (effect_id,))
        self._append_event(cursor, tenant_id, ticket_id, "effect_aborted", {
            "effect_id": effect_id, "reason": code})
        self._transition(cursor, tenant_id, ticket_id, TicketState.BLOCKED.value,
                         reason=code)
        self._open_attention(cursor, tenant_id, ticket_id, AttentionNeed.RULE.value,
                             "Work stopped because its authorization is no longer valid "
                             f"({code}). Re-authorize the task to continue.",
                             detail={"reason": code})

    def complete_effect(self, *, effect_id: str, tenant_id: str, fencing_token: str,
                        state: str = EffectState.COMPLETED.value,
                        detail: dict[str, Any] | None = None) -> None:
        if state not in {EffectState.COMPLETED.value, EffectState.FAILED.value,
                         EffectState.CANCELLED.value,
                         EffectState.RECONCILE_REQUIRED.value}:
            raise ValueError("invalid_effect_state")
        with self.store.transaction() as cursor:
            self._complete_effect(cursor, effect_id, tenant_id, fencing_token, state, detail)

    @staticmethod
    def retire_worker(cursor, tenant_id, ticket_id, fencing_token, state):
        """End only the attempt owned by this lease, including pre-upgrade attempts."""
        row = cursor.execute(
            "UPDATE control_assignments SET state=%s, ceased_at=now(), updated_at=now() "
            "WHERE tenant_id=%s AND ticket_id=%s AND fencing_token=%s "
            "AND state IN ('leased','running') RETURNING id",
            (state, tenant_id, ticket_id, fencing_token)).fetchone()
        if row is not None and state == AssignmentState.EXPIRED.value:
            # Old dispatchers acknowledged at launch. Only recover inputs whose
            # recorded consumer is this exact interrupted attempt.
            rows = cursor.execute(
                "UPDATE control_inputs SET state='pending', consumed_at=NULL, consumed_by=NULL "
                "WHERE tenant_id=%s AND ticket_id=%s AND state='consumed' AND consumed_by=%s "
                "RETURNING id", (tenant_id, ticket_id, row["id"])).fetchall()
            return [item["id"] for item in rows]
        return []

    def _complete_effect(self, cursor, effect_id, tenant_id, fencing_token, state, detail):
        row = cursor.execute(
            "UPDATE control_effects SET state=%s, updated_at=now() "
            "WHERE id=%s AND tenant_id=%s AND state='running' AND fencing_token=%s "
            "AND (kind<>'launch_worker' OR lease_expires_at > clock_timestamp()) "
            "RETURNING ticket_id, kind, side_effect_class",
            (state, effect_id, tenant_id, fencing_token)).fetchone()
        if row is None:
            raise FencingError("fencing_token_rejected")
        ticket_id = str(row["ticket_id"])
        if row["kind"] == EffectKind.LAUNCH_WORKER.value and state in {"failed", "cancelled"}:
            self.retire_worker(cursor, tenant_id, ticket_id, fencing_token, state)
            if (detail or {}).get("error") in {"legacy_worker_unmatched", "worker_inputs_changed"}:
                self._open_attention(
                    cursor, tenant_id, ticket_id, AttentionNeed.FAILURE.value,
                    "The original worker inputs could not be verified. Review the task before retrying.",
                    detail={"effect_id": effect_id, "reason": detail["error"]})
        self._append_event(cursor, tenant_id, ticket_id, "effect_completed", {
            "effect_id": effect_id, "state": state, "detail": detail or {}})
        cursor.execute(
            "UPDATE control_tickets SET spent_effects=spent_effects+1, "
            "progress_at=now(), progress_kind=%s, updated_at=now() "
            "WHERE id=%s AND tenant_id=%s",
            (f"effect:{row['kind']}", ticket_id, tenant_id))

    def release_effect(self, *, effect_id: str, tenant_id: str, fencing_token: str,
                       delay_seconds: float = 0.0, code: str = "released",
                       detail: dict[str, Any] | None = None) -> None:
        """Return an effect to the queue without counting a failure."""
        with self.store.transaction() as cursor:
            row = cursor.execute(
                "UPDATE control_effects SET state='pending', lease_owner=NULL, "
                "lease_expires_at=NULL, fencing_token=NULL, "
                "available_at=now() + make_interval(secs => %s), updated_at=now() "
                "WHERE id=%s AND tenant_id=%s AND state='running' AND fencing_token=%s "
                "RETURNING ticket_id",
                (float(delay_seconds), effect_id, tenant_id, fencing_token)).fetchone()
            if row is None:
                raise FencingError("fencing_token_rejected")
            if code == "awaiting_replacement_evidence":
                # Waiting for a scheduled ERP read is expected. Keep progress_at
                # unchanged so a dispatcher that stops checking is still visible.
                cursor.execute("UPDATE control_tickets SET progress_kind=%s WHERE id=%s AND tenant_id=%s",
                               (code, row["ticket_id"], tenant_id))
            self._append_event(cursor, tenant_id, str(row["ticket_id"]), "effect_released", {
                "effect_id": effect_id, "reason": code, **({"detail": detail} if detail else {})})

    def pending_effect_count(self, tenant_id: str) -> int:
        row = self.store.connection.execute(
            "SELECT count(*) AS count FROM control_effects WHERE tenant_id=%s AND state='pending'",
            (tenant_id,)).fetchone()
        return int(row["count"])

    # ---------------------------------------------------------- assignments
    def start_assignment(self, ctx: TenantContext, *, ticket_id: str, capability: str,
                         runner: str, fencing_token: str | None = None,
                         mandate_id: str | None = None) -> str:
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            ticket = cursor.execute(
                "SELECT state, mandate_id FROM control_tickets "
                "WHERE id=%s AND tenant_id=%s FOR UPDATE", (ticket_id, ctx.tenant_id)).fetchone()
            if ticket is None:
                raise ControlNotFound("ticket_not_found")
            if normalize_ticket_state(ticket["state"]) in {
                    TicketState.CANCELLED.value, TicketState.CLOSED.value}:
                raise StateTransitionRejected("ticket_not_active")
            return self._insert_assignment(cursor, ctx, ticket_id, capability, runner,
                                           fencing_token, mandate_id or ticket["mandate_id"])

    def _insert_assignment(self, cursor, ctx, ticket_id, capability, runner,
                           fencing_token, mandate_id) -> str:
        attempt = cursor.execute(
            "SELECT COALESCE(MAX(attempt), 0) + 1 AS next FROM control_assignments "
            "WHERE tenant_id=%s AND ticket_id=%s", (ctx.tenant_id, ticket_id)).fetchone()["next"]
        assignment_id = _uuid()
        cursor.execute(
            "INSERT INTO control_assignments(id, tenant_id, ticket_id, runner, capability, "
            "attempt, state, fencing_token, mandate_id) VALUES (%s, %s, %s, %s, %s, %s, "
            "'running', %s, %s)",
            (assignment_id, ctx.tenant_id, ticket_id, runner, capability, attempt,
             fencing_token, mandate_id))
        self._append_event(cursor, ctx.tenant_id, ticket_id, "assignment_started", {
            "assignment_id": assignment_id, "runner": runner,
            "capability": capability, "attempt": int(attempt)})
        return assignment_id

    def _worker_lease(self, cursor, ctx, ticket_id, fencing_token, mandate):
        row = cursor.execute(
            "SELECT e.id, e.worker_binding, e.attempt, t.version, t.spent_tokens, "
            "m.metadata->>'origin' AS origin FROM control_effects e "
            "JOIN control_tickets t ON t.id=e.ticket_id AND t.tenant_id=e.tenant_id "
            "JOIN control_mandates m ON m.id=t.mandate_id AND m.tenant_id=t.tenant_id "
            "WHERE e.tenant_id=%s AND e.ticket_id=%s AND e.fencing_token=%s "
            "AND e.kind='launch_worker' AND e.state='running' AND m.id=%s "
            "AND (e.mandate_id IS NULL OR e.mandate_id=m.id) "
            "AND e.lease_expires_at > clock_timestamp() FOR UPDATE OF t, e",
            (ctx.tenant_id, ticket_id, fencing_token, mandate.id)).fetchone()
        if row is None:
            raise FencingError("worker_lease_lost")
        binding = row["worker_binding"]
        if binding and (binding["mandate_id"] != mandate.id
                        or binding["revision"] != mandate.revision):
            raise MandateDenied("worker_mandate_changed")
        return row

    def _recover_legacy_attempt(self, cursor, ctx, ticket_id, effect_id, capability):
        """The old watchdog cleared the effect token but left the assignment active."""
        old = cursor.execute(
            "SELECT id, fencing_token, mandate_id, capability FROM control_assignments "
            "WHERE tenant_id=%s AND ticket_id=%s AND state IN ('leased','running') FOR UPDATE",
            (ctx.tenant_id, ticket_id)).fetchone()
        if not old:
            return None
        # Match the assignment's audit interval to exactly one recovered worker.
        # Never retire an attempt whose token still has an owner.
        matches = cursor.execute(
            "SELECT DISTINCT e.id FROM control_events started "
            "JOIN control_events recovered USING (tenant_id, ticket_id) "
            "JOIN control_effects e ON e.tenant_id=started.tenant_id AND e.ticket_id=started.ticket_id "
            "AND e.id::text=recovered.payload->>'effect_id' AND e.kind='launch_worker' "
            "WHERE started.tenant_id=%s AND started.ticket_id=%s AND started.kind='assignment_started' "
            "AND started.payload->>'assignment_id'=%s AND recovered.kind='lease_recovered' "
            "AND recovered.sequence > started.sequence AND NOT EXISTS ("
            "SELECT 1 FROM control_effects live WHERE live.tenant_id=started.tenant_id "
            "AND live.ticket_id=started.ticket_id AND live.fencing_token=%s)",
            (ctx.tenant_id, ticket_id, str(old["id"]), old["fencing_token"])).fetchall()
        if (not old["fencing_token"] or str(old["mandate_id"]) != ctx.mandate_id
                or old["capability"] != capability or matches != [{"id": effect_id}]):
            raise StateTransitionRejected("legacy_worker_unmatched")
        ids = self.retire_worker(cursor, ctx.tenant_id, ticket_id, old["fencing_token"], "expired")
        self._append_event(cursor, ctx.tenant_id, ticket_id, "legacy_worker_recovered", {
            "effect_id": str(effect_id), "assignment_id": str(old["id"])})
        return ids or None

    def _worker_inputs(self, cursor, tenant_id, ticket_id, binding, ids=None):
        """Load the first batch or its exact saved references, including an empty batch."""
        if binding:
            ids = [item["id"] for item in binding["inputs"]]
        rows = cursor.execute(
            "SELECT id, kind, trust_level, body, payload_hash, created_at, "
            "encode(sha256(convert_to(body::text,'UTF8')), 'hex') AS digest "
            "FROM control_inputs WHERE tenant_id=%s AND ticket_id=%s AND state='pending' "
            "AND (%s::uuid[] IS NULL OR id=ANY(%s::uuid[])) ORDER BY created_at, id FOR UPDATE",
            (tenant_id, ticket_id, ids, ids)).fetchall()
        refs = [{"id": str(row["id"]), "kind": row["kind"], "trust": row["trust_level"],
                 "hash": row["payload_hash"], "digest": row.pop("digest")} for row in rows]
        if binding and refs != binding["inputs"]:
            raise StateTransitionRejected("worker_inputs_changed")
        return tuple(rows), refs

    def begin_worker_attempt(self, ctx: TenantContext, *, ticket_id: str, capability: str,
                             runner: str, fencing_token: str, object_ref: str) -> WorkerAttempt:
        """Bind input references to the lease before making any external call."""
        if not ctx.mandate_id or not object_ref:
            raise MandateDenied("worker_scope_missing")
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            mandate = self._worker_mandate(
                cursor, ctx, mandate_id=ctx.mandate_id, capability=capability,
                ticket_id=ticket_id, object_ref=object_ref)
            effect = self._worker_lease(cursor, ctx, ticket_id, fencing_token, mandate)
            binding = effect["worker_binding"]
            if binding and binding["object_ref"] != object_ref:
                raise MandateDenied("worker_object_changed")
            remaining = None
            if mandate.budget_tokens is not None:
                remaining = mandate.budget_tokens - int(effect["spent_tokens"])
                if remaining <= 0:
                    raise MandateDenied("mandate_token_budget_exhausted")
            legacy_ids = None
            if binding is None and effect["attempt"] > 1:
                legacy_ids = self._recover_legacy_attempt(cursor, ctx, ticket_id, effect["id"], capability)
            inputs, refs = self._worker_inputs(cursor, ctx.tenant_id, ticket_id, binding, legacy_ids)
            binding = {"object_ref": object_ref, "inputs": refs, "version": effect["version"],
                       "mandate_id": mandate.id, "revision": mandate.revision}
            cursor.execute("UPDATE control_effects SET worker_binding=%s WHERE id=%s",
                           (Jsonb(binding), effect["id"]))
            assignment_id = self._insert_assignment(
                cursor, ctx, ticket_id, capability, runner, fencing_token, mandate.id)
            scopes = mandate.knowledge_scopes
            return WorkerAttempt(assignment_id, inputs, mandate.tools,
                                 None if not scopes and effect["origin"] == "trigger_admission"
                                 else scopes, remaining)

    def record_worker_result(self, ctx: TenantContext, *, ticket_id: str,
                             assignment_id: str, report: WorkerReport | dict,
                             fencing_token: str | None = None) -> str:
        """Store a worker result, rejecting results from attempts that lost the work.

        Both the assignment state and the ticket/effect fencing token are checked
        inside the writing transaction, so a late result cannot overwrite a newer
        state or resurrect a cancelled task.  A rejection is *recorded* before the
        caller sees the exception: the bookkeeping must not live in the
        transaction that the exception rolls back.
        """
        payload = report.as_dict() if isinstance(report, WorkerReport) else dict(report)
        status = str(payload.setdefault("status", "failed"))
        if status not in {"completed", "needs_input", "waiting_event", "failed"}:
            raise ValueError("invalid_worker_status")
        rejection: str | None = None
        token = fencing_token or payload.get("fencing_token")
        if isinstance(report, WorkerReport):
            token = token or report.fencing_token
            payload["fencing_token"] = report.fencing_token
        with self.store.transaction() as cursor:
            # Revocation locks the mandate before touching a ticket's effects.
            if ctx.mandate_id:
                cursor.execute("SELECT id FROM control_mandates WHERE tenant_id=%s AND id=%s "
                               "FOR UPDATE", (ctx.tenant_id, ctx.mandate_id))
            ticket = cursor.execute(
                "SELECT state, mandate_id, version FROM control_tickets "
                "WHERE id=%s AND tenant_id=%s FOR UPDATE",
                (ticket_id, ctx.tenant_id)).fetchone()
            if ticket is None:
                raise ControlNotFound("ticket_not_found")
            state = normalize_ticket_state(ticket["state"])
            assignment = cursor.execute(
                "SELECT id, state, fencing_token, capability FROM control_assignments "
                "WHERE id=%s AND tenant_id=%s AND ticket_id=%s FOR UPDATE",
                (assignment_id, ctx.tenant_id, ticket_id)).fetchone()
            if assignment is None:
                raise ControlNotFound("assignment_not_found")
            owned = None
            if state in {TicketState.CANCELLED.value, TicketState.CLOSED.value} or \
                    assignment["state"] == AssignmentState.CANCELLED.value:
                rejection = "ticket_cancelled"
            elif assignment["state"] not in {"leased", "running"}:
                rejection = "assignment_already_finalized"
            elif assignment["fencing_token"] is not None:
                recorded = str(assignment["fencing_token"])
                if token != recorded or payload.get("fencing_token", token) != recorded:
                    rejection = "fencing_token_mismatch"
                else:
                    owned = cursor.execute(
                        "SELECT id, payload, worker_binding, lease_expires_at > clock_timestamp() AS live "
                        "FROM control_effects WHERE tenant_id=%s AND ticket_id=%s "
                        "AND state='running' AND fencing_token=%s FOR UPDATE",
                        (ctx.tenant_id, ticket_id, recorded)).fetchone()
                    if owned is None:
                        rejection = "fencing_token_stale"
                    elif not owned["live"]:
                        # Leave the attempt intact until the watchdog can recover its input.
                        rejection = "worker_lease_expired"
            if rejection is None:
                binding = owned and owned["worker_binding"]
                if binding:
                    self._authorize(cursor, ctx)
                    if ctx.mandate_id != binding["mandate_id"]:
                        raise MandateDenied("mandate_ticket_mismatch")
                    mandate = self._worker_mandate(
                        cursor, ctx, mandate_id=ctx.mandate_id, capability=assignment["capability"],
                        ticket_id=ticket_id, object_ref=binding["object_ref"], active=True,
                        cost_tokens=int((payload.get("usage") or {}).get("tokens") or 0))
                    if mandate.revision != binding["revision"] or ticket["version"] != binding["version"]:
                        raise StateTransitionRejected("worker_version_changed")
                    self._worker_inputs(cursor, ctx.tenant_id, ticket_id, binding)
                final = self._commit_worker_result(
                    cursor, ctx, ticket_id=ticket_id, assignment_id=assignment_id,
                    payload=payload, status=status, state=state)
                if binding:
                    self._finish_worker(cursor, ctx.tenant_id, ticket_id, owned, recorded,
                                        assignment, payload, final)
                return final
        self._record_rejection(ctx.tenant_id, ticket_id=ticket_id,
                               assignment_id=assignment_id, reason=rejection,
                               payload=payload,
                               mark_assignment=rejection == "fencing_token_stale")
        raise LateResultRejected(rejection)

    def _commit_worker_result(self, cursor, ctx: TenantContext, *, ticket_id: str,
                              assignment_id: str, payload: dict, status: str,
                              state: str) -> str:
        final_state = ("completed" if status in {"completed", "needs_input", "waiting_event"}
                       else "failed")
        cursor.execute(
            "UPDATE control_assignments SET state=%s, result_json=%s, ceased_at=now(), "
            "updated_at=now() WHERE id=%s",
            (final_state, Jsonb(payload), assignment_id))
        usage = payload.get("usage") or {}
        tokens = int(usage.get("tokens") or 0) if isinstance(usage, dict) else 0
        cursor.execute(
            "UPDATE control_tickets SET spent_tokens=spent_tokens+%s, progress_at=now(), "
            "progress_kind='worker_result', updated_at=now() "
            "WHERE id=%s AND tenant_id=%s", (max(0, tokens), ticket_id, ctx.tenant_id))
        self._append_event(cursor, ctx.tenant_id, ticket_id, "worker_result", {
            "assignment_id": assignment_id, "status": status,
            "usage": usage, "usage_complete": bool(payload.get("usage_complete")),
            "next_effect": payload.get("next_effect")})
        if status == "completed":
            target = TicketState.RESULT_READY.value
        elif status in {"needs_input", "waiting_event"}:
            target = TicketState.WAITING_INPUT.value
        else:
            target = TicketState.BLOCKED.value
        if state not in {TicketState.CANCELLED.value, TicketState.CLOSED.value}:
            self._transition(cursor, ctx.tenant_id, ticket_id, target,
                             reason=f"worker_{status}")
        return final_state

    def _finish_worker(self, cursor, tenant_id, ticket_id, effect, token,
                       assignment, report, final):
        """Acknowledge only this batch, project the report and close its lease together."""
        binding = effect["worker_binding"]
        assignment_id = str(assignment["id"])
        capability = assignment["capability"]
        if final == "completed":
            cursor.execute(
                "UPDATE control_inputs SET state='consumed', consumed_at=now(), consumed_by=%s "
                "WHERE tenant_id=%s AND ticket_id=%s AND state='pending' AND id=ANY(%s::uuid[])",
                (assignment_id, tenant_id, ticket_id, [r["id"] for r in binding["inputs"]]))
        # A worker can ask a question. Only a prepared plan can ask for approval.
        questions = []
        for item in report.get("required_attention") or ():
            need = item.get("need", AttentionNeed.FACT.value)
            if need in {n.value for n in AttentionNeed} and need != AttentionNeed.APPROVAL.value:
                questions.append((need, item.get("question", "The investigation needs a decision.")))
        status = report["status"]
        detail = {"assignment_id": assignment_id}
        if not questions and status == "failed":
            questions.append(("failure", "The investigation could not finish: " +
                              str(report.get("summary", ""))))
        if not questions and status == "needs_input":
            unknowns = report.get("unknowns") or []
            detail["unknowns"] = unknowns
            questions.append(("fact", unknowns[0] if unknowns else
                              "The investigation is missing a business fact."))
        for need, question in questions:
            self._open_attention(cursor, tenant_id, ticket_id, need, str(question), detail=detail)
        if status == "completed" and not questions:
            self._continue_worker(cursor, tenant_id, ticket_id, effect, capability, report)
        self._complete_effect(cursor, str(effect["id"]), tenant_id, token, final, {
            "status": status, "assignment_id": assignment_id, "worker": capability,
            "summary": report.get("summary"), "usage": report.get("usage", {}),
            "usage_complete": bool(report.get("usage_complete"))})

    def _continue_worker(self, cursor, tenant_id, ticket_id, effect, capability, report):
        binding = effect["worker_binding"]
        pending = cursor.execute(
            "SELECT 1 FROM control_inputs WHERE tenant_id=%s AND ticket_id=%s "
            "AND state='pending' LIMIT 1", (tenant_id, ticket_id)).fetchone()
        kind = report.get("next_effect")
        if pending:
            # New facts must be investigated before planning from the older report.
            kind = EffectKind.LAUNCH_WORKER.value
            self._transition(cursor, tenant_id, ticket_id, TicketState.QUEUED.value,
                             reason="new_input")
        elif kind is None and report.get("plan_request") is not None:
            kind = EffectKind.PREPARE_PLAN.value
        # Execution and approval always originate in the plan layer.
        if kind not in {EffectKind.LAUNCH_WORKER.value, EffectKind.ROUTE_DECISION.value,
                        EffectKind.PREPARE_PLAN.value}:
            return
        payload = {"object_ref": binding["object_ref"], "capability": capability}
        if kind == EffectKind.LAUNCH_WORKER.value:
            if cursor.execute(
                    "SELECT 1 FROM control_effects WHERE tenant_id=%s AND ticket_id=%s "
                    "AND kind='launch_worker' AND state='pending' LIMIT 1",
                    (tenant_id, ticket_id)).fetchone():
                return
            payload.update(self._launch_options(effect["payload"]))
        else:
            payload["plan_request"] = report.get("plan_request") or {}
        next_id = self.promise_effect(
            cursor, tenant_id=tenant_id, ticket_id=ticket_id, kind=kind, payload=payload,
            mandate_id=binding["mandate_id"],
            idempotency_key=f"{effect['id']}:{binding['version']}:{kind}")
        self._append_event(cursor, tenant_id, ticket_id, "effect_requested", {
            "effect_id": next_id, "kind": kind, "parent_effect_id": str(effect["id"])})

    @staticmethod
    def _launch_options(payload):
        return {key: payload[key] for key in ("tools", "budget_seconds", "budget_tokens", "goal")
                if key in payload}

    def _record_rejection(self, tenant_id: str, *, ticket_id: str, assignment_id: str,
                          reason: str, payload: dict, mark_assignment: bool) -> None:
        with self.store.transaction() as cursor:
            if mark_assignment:
                cursor.execute(
                    "UPDATE control_assignments SET state='rejected', rejected_reason=%s, "
                    "result_json=%s, ceased_at=now(), updated_at=now() WHERE id=%s "
                    "AND tenant_id=%s AND state IN ('leased','running')",
                    (reason, Jsonb(payload), assignment_id, tenant_id))
            self._append_event(cursor, tenant_id, ticket_id, "worker_result_rejected", {
                "assignment_id": assignment_id, "reason": reason})

    # ------------------------------------------------------------ attentions
    def _open_attention(self, cursor, tenant_id: str, ticket_id: str, need_type: str,
                        question: str, *, blocking: bool = True,
                        detail: dict | None = None,
                        assignee_principal_id: str | None = None) -> str | None:
        if need_type not in {need.value for need in AttentionNeed}:
            raise ValueError("invalid_attention_type")
        # Lock the ticket so opening an attention cannot interleave with a cancel:
        # cancel takes the same row lock first, so either the attention is created
        # before the stop (and is dismissed by it) or it is refused after it.
        ticket = cursor.execute(
            "SELECT state FROM control_tickets WHERE tenant_id=%s AND id=%s "
            "FOR UPDATE", (tenant_id, ticket_id)).fetchone()
        if ticket is None:
            raise ControlNotFound("ticket_not_found")
        if normalize_ticket_state(ticket["state"]) in {
                TicketState.CLOSED.value, TicketState.CANCELLED.value}:
            return None
        existing = cursor.execute(
            "SELECT id FROM control_attentions WHERE tenant_id=%s AND ticket_id=%s "
            "AND state='open' AND need_type=%s ORDER BY created_at LIMIT 1",
            (tenant_id, ticket_id, need_type)).fetchone()
        if existing is not None:
            if blocking:
                self._park_ticket(cursor, tenant_id, ticket_id)
            return str(existing["id"])
        attention_id = _uuid()
        cursor.execute(
            "INSERT INTO control_attentions(id, tenant_id, ticket_id, need_type, state, "
            "question, blocking, detail, assignee_principal_id) "
            "VALUES (%s, %s, %s, %s, 'open', %s, %s, %s, %s)",
            (attention_id, tenant_id, ticket_id, need_type, str(question)[:500],
             bool(blocking), Jsonb(detail or {}), assignee_principal_id))
        self._append_event(cursor, tenant_id, ticket_id, "attention_opened", {
            "attention_id": attention_id, "need_type": need_type,
            "blocking": bool(blocking)})
        if blocking:
            self._park_ticket(cursor, tenant_id, ticket_id)
            current = normalize_ticket_state(ticket["state"])
            target = (TicketState.AWAITING_APPROVAL.value
                      if need_type == AttentionNeed.APPROVAL.value
                      else TicketState.WAITING_INPUT.value)
            if current not in {TicketState.BLOCKED.value, TicketState.CANCELLED.value,
                               TicketState.CLOSED.value} and current != target:
                self._transition(cursor, tenant_id, ticket_id, target,
                                 reason=f"attention:{need_type}")
        return attention_id

    def _park_ticket(self, cursor, tenant_id: str, ticket_id: str) -> None:
        """Hold pending effects, but keep them pending so an answer can resume."""
        cursor.execute(
            "UPDATE control_effects SET available_at=now() + interval '100 years', "
            "updated_at=now() WHERE tenant_id=%s AND ticket_id=%s AND state='pending'",
            (tenant_id, ticket_id))

    def open_attention(self, ctx: TenantContext, *, ticket_id: str, need_type: str,
                       question: str, blocking: bool = True,
                       detail: dict | None = None) -> str | None:
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            return self._open_attention(cursor, ctx.tenant_id, ticket_id, need_type,
                                        question, blocking=blocking, detail=detail)

    def answer_attention(self, ctx: TenantContext, *, attention_id: str,
                         answer: dict | None = None) -> dict:
        ctx.require(Role.ADMIN, Role.PLANNER, Role.APPROVER)
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            row = cursor.execute(
                "UPDATE control_attentions SET state='answered', answer=%s, updated_at=now() "
                "WHERE tenant_id=%s AND id=%s AND state='open' "
                "RETURNING ticket_id, need_type, blocking, question",
                (Jsonb(answer or {}), ctx.tenant_id, attention_id)).fetchone()
            if row is None:
                raise ControlNotFound("attention_missing")
            ticket_id = str(row["ticket_id"])
            need_type = str(row["need_type"])
            # The answer becomes durable input: a resumed worker must be able to
            # read it, not just learn that someone clicked.
            input_id = self._insert_input(
                cursor, ctx.tenant_id, ticket_id,
                body={"attention_id": attention_id, "need_type": need_type,
                      "answer": answer or {}},
                kind="attention_answer", dedupe_key=f"attention:{attention_id}",
                trust_level="operator")
            self._append_event(cursor, ctx.tenant_id, ticket_id, "attention_answered", {
                "attention_id": attention_id, "need_type": need_type,
                "input_id": input_id, "answer": answer or {}})
            remaining = cursor.execute(
                "SELECT count(*) AS count FROM control_attentions "
                "WHERE tenant_id=%s AND ticket_id=%s AND state='open' AND blocking",
                (ctx.tenant_id, ticket_id)).fetchone()["count"]
            if int(remaining) == 0:
                self._wake_ticket(cursor, ctx.tenant_id, ticket_id)
                current = cursor.execute(
                    "SELECT state FROM control_tickets WHERE id=%s AND tenant_id=%s",
                    (ticket_id, ctx.tenant_id)).fetchone()
                state = normalize_ticket_state(current["state"])
                if state == TicketState.AWAITING_APPROVAL.value:
                    # An approved plan becomes eligible for execution, but only
                    # the execution command may claim it.
                    self._transition(cursor, ctx.tenant_id, ticket_id,
                                     TicketState.QUEUED.value, reason="approval_answered")
                elif state in {TicketState.WAITING_INPUT.value, TicketState.BLOCKED.value}:
                    self._transition(cursor, ctx.tenant_id, ticket_id,
                                     TicketState.QUEUED.value, reason="attention_answered")
                if need_type != AttentionNeed.APPROVAL.value:
                    # Answering a clarification means "continue": without a new
                    # effect the task would sit queued forever.  An approval is
                    # different -- execution is a separate, explicit command.
                    self._resume_after_answer(cursor, ctx.tenant_id, ticket_id,
                                              input_id=input_id, need_type=need_type)
            return {"attention_id": attention_id, "ticket_id": ticket_id,
                    "need_type": str(row["need_type"])}

    def _resume_after_answer(self, cursor, tenant_id: str, ticket_id: str, *,
                             input_id: str | None, need_type: str) -> str | None:
        """Queue one continuation effect if nothing is already about to run."""
        pending = cursor.execute(
            "SELECT count(*) AS count FROM control_effects "
            "WHERE tenant_id=%s AND ticket_id=%s AND state IN ('pending','running')",
            (tenant_id, ticket_id)).fetchone()["count"]
        if int(pending):
            return None
        ticket = cursor.execute(
            "SELECT mandate_id FROM control_tickets WHERE id=%s AND tenant_id=%s",
            (ticket_id, tenant_id)).fetchone()
        if ticket is None or ticket["mandate_id"] is None:
            return None
        last = cursor.execute(
            "SELECT a.capability, e.payload, e.worker_binding FROM control_assignments a "
            "LEFT JOIN control_effects e ON e.tenant_id=a.tenant_id AND e.ticket_id=a.ticket_id "
            "AND e.fencing_token=a.fencing_token WHERE a.tenant_id=%s "
            "AND a.ticket_id=%s AND a.capability IS NOT NULL ORDER BY a.created_at DESC "
            "LIMIT 1", (tenant_id, ticket_id)).fetchone()
        capability = str(last["capability"]) if last is not None else "assess"
        previous = (last["payload"] or {}) if last else {}
        binding = (last["worker_binding"] or {}) if last else {}
        effect_id = self.promise_effect(
            cursor, tenant_id=tenant_id, ticket_id=ticket_id,
            kind=EffectKind.LAUNCH_WORKER.value,
            payload={"capability": capability, **self._launch_options(previous),
                     "object_ref": binding.get("object_ref") or previous.get("object_ref"),
                     "input": {"resumed_from_attention": need_type,
                               "input_id": input_id}},
            mandate_id=str(ticket["mandate_id"]))
        self._append_event(cursor, tenant_id, ticket_id, "work_resumed", {
            "effect_id": effect_id, "capability": capability,
            "input_id": input_id, "need_type": need_type})
        return effect_id

    def list_attentions(self, ctx: TenantContext, *, state: str = "open",
                        limit: int = 100) -> list[dict]:
        rows = self.store.connection.execute(
            "SELECT a.id, a.ticket_id, a.need_type, a.question, a.blocking, a.state, "
            "a.detail, a.created_at, t.goal, t.state AS ticket_state "
            "FROM control_attentions a JOIN control_tickets t "
            "ON t.id=a.ticket_id AND t.tenant_id=a.tenant_id "
            "WHERE a.tenant_id=%s AND a.state=%s ORDER BY a.created_at LIMIT %s",
            (ctx.tenant_id, state, max(1, min(int(limit), 200)))).fetchall()
        return [dict(row) for row in rows]

    def open_task(self, ctx: TenantContext, *, object_ref: str, goal: str,
                  state: str = TicketState.QUEUED.value,
                  attention: dict | None = None,
                  mandate_id: str | None = None,
                  policy_version: int | None = None) -> dict:
        """Open a ticket for an object without an incoming trigger.

        Used when a plan already exists (the plan, not an event, is the work
        item) and by operators starting work from the workbench.
        """
        ctx.require(Role.ADMIN, Role.PLANNER, Role.APPROVER)
        ctx.assert_tenant(ctx.tenant_id)
        resolved_state = normalize_ticket_state(state)
        if resolved_state not in {item.value for item in TicketState}:
            raise ValueError("invalid_ticket_state")
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            thread_id = self._resolve_thread(cursor, ctx.tenant_id, object_ref)
            resolved_mandate = self._resolve_mandate(
                cursor, ctx, mandate_id=mandate_id, object_ref=object_ref,
                capability=None, goal=goal)
            ticket_id = _uuid()
            cursor.execute(
                "INSERT INTO control_tickets(id, tenant_id, thread_id, goal, goal_kind, state, "
                "policy_version, mandate_id, created_by, progress_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())",
                (ticket_id, ctx.tenant_id, thread_id, goal, _goal_kind(goal), resolved_state,
                 policy_version or ctx.policy_version, resolved_mandate, ctx.principal_id))
            cursor.execute(
                "INSERT INTO control_subscriptions(id, tenant_id, object_ref, ticket_id) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, object_ref, ticket_id) "
                "DO NOTHING", (_uuid(), ctx.tenant_id, object_ref, ticket_id))
            self._append_event(cursor, ctx.tenant_id, ticket_id, "ticket_opened", {
                "object_ref": object_ref, "state": resolved_state,
                "mandate_id": resolved_mandate})
            attention_id = None
            if attention:
                attention_id = self._open_attention(
                    cursor, ctx.tenant_id, ticket_id,
                    str(attention.get("need_type", AttentionNeed.APPROVAL.value)),
                    str(attention.get("question", "Review this task.")),
                    blocking=bool(attention.get("blocking", True)),
                    detail=attention.get("detail"))
        return {"ticket_id": ticket_id, "thread_id": thread_id,
                "mandate_id": resolved_mandate, "attention_id": attention_id}

    def service_context_for_ticket(self, *, tenant_id: str, ticket_id: str,
                                   service_id: str) -> TenantContext:
        """Build a background-service context strictly from the ticket's mandate.

        This replaces the previous fixed ``worker-dispatcher`` administrator
        context.  A revoked, expired or policy-stale mandate yields no context at
        all, and the caller must stop rather than fall back to something wider.
        """
        from .identity import service_context

        row = self.store.connection.execute(
            "SELECT t.mandate_id, m.* FROM control_tickets t "
            "LEFT JOIN control_mandates m ON m.id = t.mandate_id "
            "WHERE t.id=%s AND t.tenant_id=%s", (ticket_id, tenant_id)).fetchone()
        self.store.connection.commit()
        if row is None:
            raise ControlNotFound("ticket_not_found")
        if row["mandate_id"] is None or row["id"] is None:
            raise MandateDenied("mandate_missing")
        mandate = self._mandate_from_row(row)
        if mandate.state != MandateState.ACTIVE.value:
            raise MandateDenied("mandate_not_active")
        if mandate.deadline_at is not None and mandate.deadline_at < _now():
            raise MandateDenied("mandate_expired")
        with self.store.transaction() as cursor:
            current_policy = self._policy_version(cursor, tenant_id)
        if mandate.policy_version != current_policy:
            raise MandateDenied("mandate_policy_stale")
        # The principal's real membership decides which commands the service may
        # issue on its behalf.
        with self.store.transaction() as cursor:
            membership = cursor.execute(
                "SELECT role FROM control_principals WHERE tenant_id=%s AND id=%s",
                (tenant_id, mandate.principal_id)).fetchone()
        roles = frozenset({Role(str(membership["role"]))}) if membership else None
        return service_context(mandate, service_id=service_id, roles=roles)

    # ------------------------------------------------------------- lifecycle
    def cancel_ticket(self, ctx: TenantContext, *, ticket_id: str,
                      reason: str = "cancelled_by_operator") -> int:
        """Stop a task now.

        In-flight business writes are moved to reconciliation rather than being
        reported as rolled back (plan section 13.3).
        """
        ctx.require(Role.ADMIN, Role.PLANNER, Role.APPROVER)
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            ticket = cursor.execute(
                "SELECT state FROM control_tickets WHERE id=%s AND tenant_id=%s FOR UPDATE",
                (ticket_id, ctx.tenant_id)).fetchone()
            if ticket is None:
                raise ControlNotFound("ticket_not_found")
            if normalize_ticket_state(ticket["state"]) == TicketState.CLOSED.value:
                raise StateTransitionRejected("ticket_closed")
            reconciled = cursor.execute(
                "UPDATE control_effects SET state='reconcile_required', "
                "reconcile_state='unknown', updated_at=now() "
                "WHERE tenant_id=%s AND ticket_id=%s AND state='running' "
                "AND side_effect_class='business_write' RETURNING id",
                (ctx.tenant_id, ticket_id)).fetchall()
            effects = cursor.execute(
                "UPDATE control_effects SET state='cancelled', updated_at=now() "
                "WHERE tenant_id=%s AND ticket_id=%s AND state IN ('pending','running') "
                "RETURNING id", (ctx.tenant_id, ticket_id)).fetchall()
            cursor.execute(
                "UPDATE control_attentions SET state='dismissed', updated_at=now() "
                "WHERE tenant_id=%s AND ticket_id=%s AND state='open'",
                (ctx.tenant_id, ticket_id))
            cursor.execute(
                "UPDATE control_assignments SET state='cancelled', ceased_at=now(), "
                "updated_at=now() WHERE tenant_id=%s AND ticket_id=%s "
                "AND state IN ('leased','running')", (ctx.tenant_id, ticket_id))
            cursor.execute(
                "DELETE FROM control_task_dependencies WHERE tenant_id=%s AND ticket_id=%s "
                "AND state='pending'", (ctx.tenant_id, ticket_id))
            self._deactivate_subscriptions(cursor, ctx.tenant_id, ticket_id)
            self._append_event(cursor, ctx.tenant_id, ticket_id, "task_cancelled", {
                "reason": reason,
                "effects": [str(row["id"]) for row in effects],
                "reconciling_effects": [str(row["id"]) for row in reconciled]})
            if reconciled:
                # A stop button must not imply a rollback.  The business write was
                # already on its way; the only honest state is "needs reconciliation".
                self._transition(cursor, ctx.tenant_id, ticket_id, TicketState.BLOCKED.value,
                                 reason="execution_result_unknown")
                self._open_attention(cursor, ctx.tenant_id, ticket_id,
                                     AttentionNeed.RESULT_UNKNOWN.value,
                                     "The task was stopped during an ERP write. The "
                                     "operation result is unknown; reconcile it against "
                                     "the original receipt before doing anything else.",
                                     detail={"reason": reason})
            else:
                self._transition(cursor, ctx.tenant_id, ticket_id, TicketState.CANCELLED.value,
                                 reason=reason)
            return len(effects)

    def queue_reconciled_verification(self, cursor, ctx: TenantContext, *, locked_ticket,
                                      receipt: dict, verification: dict, verification_key: str,
                                      attention_id: str | None) -> str:
        """Record a proven readback in the transaction that locked its business link and ticket."""
        ctx.require(Role.ADMIN, Role.APPROVER, Role.PLANNER)
        self._authorize(cursor, ctx)
        ticket_id = str(locked_ticket["id"])
        current = normalize_ticket_state(locked_ticket["state"])
        parked = current in {TicketState.BLOCKED.value, TicketState.WAITING_INPUT.value}
        if parked or attention_id:
            if parked and locked_ticket["stop_reason"] not in {
                    "execution_result_unknown", "attention:result_unknown"}:
                raise ValueError("reconciliation_blocked")
            self._answer_receipt_attention(cursor, ctx.tenant_id, ticket_id, receipt, attention_id)
        target = TicketState.VERIFYING.value
        if parked:
            self._record_transition(cursor, ctx.tenant_id, ticket_id, current, target,
                                    "execution_reconciled")
        else:
            self._transition(cursor, ctx.tenant_id, ticket_id, target, reason="execution_reconciled")

        # Resume only matching read-only verification. A parked write stays parked.
        kind = EffectKind.VERIFY_EXECUTION.value
        effect = cursor.execute(
            "SELECT id, state FROM control_effects WHERE tenant_id=%s AND ticket_id=%s "
            "AND kind=%s AND payload @> %s AND idempotency_key=%s AND state IN ('pending','running') "
            "ORDER BY created_at LIMIT 1 FOR UPDATE",
            (ctx.tenant_id, ticket_id, kind, Jsonb(verification), verification_key)).fetchone()
        if effect is not None:
            if parked and effect["state"] == "pending":
                cursor.execute("UPDATE control_effects SET available_at=now(), updated_at=now() "
                               "WHERE tenant_id=%s AND id=%s", (ctx.tenant_id, effect["id"]))
            return str(effect["id"])
        effect_id = self.promise_effect(cursor, tenant_id=ctx.tenant_id, ticket_id=ticket_id,
                                        kind=kind, payload=verification,
                                        mandate_id=locked_ticket["mandate_id"],
                                        idempotency_key=verification_key)
        self._append_event(cursor, ctx.tenant_id, ticket_id, "effect_requested",
                           {"effect_id": effect_id, "kind": kind})
        return effect_id

    def _answer_receipt_attention(self, cursor, tenant_id, ticket_id, receipt, attention_id):
        """Require the exact outcome hold and retain every unrelated blocker."""
        open_items = cursor.execute(
            "SELECT id, need_type, blocking, detail @> %s AS matches FROM control_attentions "
            "WHERE tenant_id=%s AND ticket_id=%s AND state='open' FOR UPDATE",
            (Jsonb(receipt), tenant_id, ticket_id)).fetchall()
        match = next((row for row in open_items if row["matches"] and receipt
                      and row["need_type"] == AttentionNeed.RESULT_UNKNOWN.value
                      and (attention_id is None or str(row["id"]) == attention_id)), None)
        if match is None or any(row["blocking"] and row["id"] != match["id"] for row in open_items):
            raise ValueError("reconciliation_blocked")
        answer = {**receipt, "state": "confirmed"}
        cursor.execute("UPDATE control_attentions SET state='answered', answer=%s, "
                       "updated_at=now() WHERE id=%s AND tenant_id=%s",
                       (Jsonb(answer), match["id"], tenant_id))
        self._append_event(cursor, tenant_id, ticket_id, "attention_answered", {
            "attention_id": str(match["id"]), "need_type": match["need_type"], "answer": answer})

    def mark_execution(self, ctx: TenantContext, *, ticket_id: str, stage: str,
                       reason: str | None = None) -> dict:
        """Move a task through executing / verifying / completed.

        Kept separate from the business executor on purpose: the ERP write is a
        different authority from the task lifecycle, and neither may fake the
        other's state.
        """
        allowed = {"executing": TicketState.EXECUTING.value,
                   "verifying": TicketState.VERIFYING.value,
                   "completed": TicketState.COMPLETED.value,
                   "failed": TicketState.FAILED.value,
                   "blocked": TicketState.BLOCKED.value}
        if stage not in allowed:
            raise ValueError("invalid_execution_stage")
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            self._transition(cursor, ctx.tenant_id, ticket_id, allowed[stage],
                             reason=reason or f"execution_{stage}")
        return self.get_ticket(ctx, ticket_id)

    def retry_ticket(self, ctx: TenantContext, *, ticket_id: str) -> int:
        """Operator-initiated retry of a failed task.  Never replays a business write."""
        ctx.require(Role.ADMIN, Role.PLANNER)
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            ticket = cursor.execute(
                "SELECT state, stop_reason FROM control_tickets WHERE tenant_id=%s AND id=%s FOR UPDATE",
                (ctx.tenant_id, ticket_id)).fetchone()
            attention = cursor.execute(
                "SELECT id, detail FROM control_attentions WHERE tenant_id=%s AND ticket_id=%s "
                "AND need_type IN ('failure','budget','rule','system') AND state='open' "
                "ORDER BY created_at LIMIT 1 FOR UPDATE",
                (ctx.tenant_id, ticket_id)).fetchone()
            if attention is None:
                raise ControlNotFound("failure_attention_missing")
            if ticket and ticket["stop_reason"] == "replacement_evidence_needed":
                verify_id = (attention["detail"] or {}).get("verify_effect_id")
                other_blocker = cursor.execute(
                    "SELECT 1 FROM control_attentions WHERE tenant_id=%s AND ticket_id=%s "
                    "AND state='open' AND blocking AND id<>%s LIMIT 1",
                    (ctx.tenant_id, ticket_id, attention["id"])).fetchone()
                if not verify_id or other_blocker or ticket["state"] != TicketState.BLOCKED.value:
                    raise StateTransitionRejected("verification_blocked", "Other blockers prevent verification")
                job = cursor.execute(
                    "UPDATE control_effects SET state='pending', available_at=now(), lease_owner=NULL, "
                    "lease_expires_at=NULL, fencing_token=NULL, updated_at=now() "
                    "WHERE tenant_id=%s AND ticket_id=%s AND id=%s AND state='failed' "
                    "AND kind=%s AND payload->>'plan_id'=%s RETURNING id",
                    (ctx.tenant_id, ticket_id, verify_id, EffectKind.VERIFY_EXECUTION.value,
                     str((attention["detail"] or {}).get("plan_id")))).fetchone()
                if job is None:
                    raise StateTransitionRejected("verification_not_ready", "Verification is not ready to retry")
                cursor.execute("UPDATE control_attentions SET state='answered', answer=%s, "
                               "updated_at=now() WHERE tenant_id=%s AND id=%s",
                               (Jsonb({"action": "recheck"}), ctx.tenant_id, attention["id"]))
                self._record_transition(cursor, ctx.tenant_id, ticket_id, ticket["state"],
                                        TicketState.VERIFYING.value, "replacement_evidence_recheck")
                return 1
            cursor.execute(
                "UPDATE control_attentions SET state='answered', answer=%s, updated_at=now() "
                "WHERE tenant_id=%s AND id=%s",
                (Jsonb({"action": "retry"}), ctx.tenant_id, attention["id"]))
            retried = cursor.execute(
                "UPDATE control_effects SET state='pending', lease_owner=NULL, "
                "lease_expires_at=NULL, fencing_token=NULL, attempt=0, "
                "available_at=now(), updated_at=now() "
                "WHERE tenant_id=%s AND ticket_id=%s AND state='failed' "
                "AND side_effect_class <> 'business_write' RETURNING id",
                (ctx.tenant_id, ticket_id)).fetchall()
            self._append_event(cursor, ctx.tenant_id, ticket_id, "operator_retry", {
                "effects": [str(row["id"]) for row in retried]})
            self._transition(cursor, ctx.tenant_id, ticket_id, TicketState.QUEUED.value,
                             reason="operator_retry")
            self._wake_ticket(cursor, ctx.tenant_id, ticket_id)
            return len(retried)

    # ------------------------------------------------------------ dependencies
    def open_subtask(self, ctx: TenantContext, *, parent_ticket_id: str, goal: str,
                     object_ref: str, capability: str | None = None,
                     depends_on: Iterable[str] = (), max_children: int = 8,
                     max_depth: int = 3) -> str:
        """Create one dependent subtask, bounded by server-side limits.

        Workers may *propose* a decomposition; the server decides how many and
        how deep.
        """
        ctx.require(Role.ADMIN, Role.PLANNER)
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            parent = cursor.execute(
                "SELECT thread_id, goal_kind, mandate_id, state FROM control_tickets "
                "WHERE id=%s AND tenant_id=%s FOR UPDATE",
                (parent_ticket_id, ctx.tenant_id)).fetchone()
            if parent is None:
                raise ControlNotFound("parent_ticket_missing")
            children = cursor.execute(
                "SELECT count(*) AS count FROM control_task_dependencies "
                "WHERE tenant_id=%s AND depends_on_ticket_id=%s",
                (ctx.tenant_id, parent_ticket_id)).fetchone()["count"]
            if int(children) >= int(max_children):
                raise BudgetExhausted("subtask_breadth_exceeded")
            depth = cursor.execute(
                "WITH RECURSIVE chain AS ("
                "  SELECT ticket_id, depends_on_ticket_id, 1 AS depth "
                "  FROM control_task_dependencies WHERE tenant_id=%s AND ticket_id=%s "
                "  UNION ALL "
                "  SELECT d.ticket_id, d.depends_on_ticket_id, chain.depth + 1 "
                "  FROM control_task_dependencies d JOIN chain ON d.ticket_id = chain.depends_on_ticket_id "
                "  WHERE d.tenant_id=%s AND chain.depth < 32) "
                "SELECT COALESCE(MAX(depth), 0) AS depth FROM chain",
                (ctx.tenant_id, parent_ticket_id, ctx.tenant_id)).fetchone()["depth"]
            if int(depth) >= int(max_depth):
                raise BudgetExhausted("subtask_depth_exceeded")
            ticket_id = _uuid()
            cursor.execute(
                "INSERT INTO control_tickets(id, tenant_id, thread_id, goal, goal_kind, state, "
                "policy_version, mandate_id, created_by) "
                "VALUES (%s, %s, %s, %s, %s, 'queued', %s, %s, %s)",
                (ticket_id, ctx.tenant_id, parent["thread_id"], goal, _goal_kind(goal),
                 ctx.policy_version, parent["mandate_id"], ctx.principal_id))
            cursor.execute(
                "INSERT INTO control_task_dependencies(id, tenant_id, ticket_id, "
                "depends_on_ticket_id, reason) VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (_uuid(), ctx.tenant_id, ticket_id, parent_ticket_id, "parent"))
            for dependency in depends_on:
                cursor.execute(
                    "INSERT INTO control_task_dependencies(id, tenant_id, ticket_id, "
                    "depends_on_ticket_id, reason) VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING",
                    (_uuid(), ctx.tenant_id, ticket_id, str(dependency), "sibling"))
            self._append_event(cursor, ctx.tenant_id, parent_ticket_id, "subtask_opened", {
                "subtask_id": ticket_id, "goal": goal, "object_ref": object_ref})
            if capability:
                self.promise_effect(
                    cursor, tenant_id=ctx.tenant_id, ticket_id=ticket_id,
                    kind=EffectKind.LAUNCH_WORKER.value,
                    payload={"capability": capability, "goal": goal,
                             "object_ref": object_ref,
                             "mandate_id": str(parent["mandate_id"])
                             if parent["mandate_id"] else None},
                    mandate_id=(str(parent["mandate_id"]) if parent["mandate_id"] else None))
            return ticket_id

    def satisfy_dependencies(self, *, tenant_id: str, dependency_ticket_id: str,
                             state: str = "satisfied") -> int:
        if state not in {"satisfied", "failed", "cancelled"}:
            raise ValueError("invalid_dependency_state")
        with self.store.transaction() as cursor:
            rows = cursor.execute(
                "UPDATE control_task_dependencies SET state=%s, satisfied_at=now() "
                "WHERE tenant_id=%s AND depends_on_ticket_id=%s AND state='pending' RETURNING id",
                (state, tenant_id, dependency_ticket_id)).fetchall()
        return len(rows)

    def pending_dependencies(self, tenant_id: str, ticket_id: str) -> list[dict]:
        rows = self.store.connection.execute(
            "SELECT id, depends_on_ticket_id, state FROM control_task_dependencies "
            "WHERE tenant_id=%s AND ticket_id=%s", (tenant_id, ticket_id)).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ reads
    def get_ticket(self, ctx: TenantContext, ticket_id: str) -> dict[str, Any]:
        ctx.assert_tenant(ctx.tenant_id)
        row = self.store.connection.execute(
            "SELECT * FROM control_tickets WHERE id=%s AND tenant_id=%s",
            (ticket_id, ctx.tenant_id)).fetchone()
        if row is None:
            raise ControlNotFound("ticket_not_found")
        ticket = dict(row)
        for key in ("id", "thread_id", "case_ref", "mandate_id"):
            if ticket.get(key) is not None:
                ticket[key] = str(ticket[key])
        ticket["state"] = normalize_ticket_state(ticket["state"])
        ticket["user_state"] = user_state_for(ticket["state"])
        ticket["phase"] = phase_for(ticket["state"])
        return ticket

    def append_event(self, ctx: TenantContext, *, ticket_id: str, kind: str,
                     payload: dict | None = None) -> int:
        """Append a ticket event through the single writer."""
        ctx.assert_tenant(ctx.tenant_id)
        with self.store.transaction() as cursor:
            self._authorize(cursor, ctx)
            return self._append_event(cursor, ctx.tenant_id, ticket_id, str(kind)[:120],
                                      payload or {})

    def ticket_events(self, ctx: TenantContext, ticket_id: str) -> list[dict[str, Any]]:
        rows = self.store.connection.execute(
            "SELECT sequence, kind, payload, created_at FROM control_events "
            "WHERE tenant_id=%s AND ticket_id=%s ORDER BY sequence",
            (ctx.tenant_id, ticket_id)).fetchall()
        return [dict(row) for row in rows]

    def tickets_for_object(self, ctx: TenantContext, object_ref: str) -> list[dict]:
        rows = self.store.connection.execute(
            "SELECT t.id, t.goal, t.state, t.goal_kind, t.created_at, s.active "
            "FROM control_tickets t JOIN control_subscriptions s "
            "ON s.ticket_id=t.id AND s.tenant_id=t.tenant_id "
            "WHERE t.tenant_id=%s AND s.object_ref=%s ORDER BY t.created_at DESC LIMIT 50",
            (ctx.tenant_id, object_ref)).fetchall()
        return [dict(row) for row in rows]


def initial_payload_get(payload: dict | None) -> str | None:
    """Read the requested worker capability from a trigger's initial payload."""
    if not isinstance(payload, dict):
        return None
    value = payload.get("capability")
    if not value:
        inner = payload.get("input")
        value = inner.get("capability") if isinstance(inner, dict) else None
    return str(value) if value else None

