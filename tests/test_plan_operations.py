"""Operator operations on a prepared plan: revoke an approval, reconcile a write."""
from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from forgeflow.integrations.odoo20.business import PreparedRecovery
from forgeflow.integrations.odoo20.executor import ExecutionResult, PlanExecutionResult
from forgeflow.integrations.odoo20.verifier import VerificationCheck, VerificationResult
from forgeflow.superagent import (
    ControlEngine,
    ControlStore,
    Role,
    TenantContext,
    approve_plan,
    bind_odoo_user,
    reconcile_execution,
    request_execution,
    revoke_approval,
)
from forgeflow.superagent.dispatcher import Dispatcher
from forgeflow.superagent.execution import apply_plan_now
from forgeflow.superagent.plan_effects import PlanEffects
from forgeflow.superagent.tasks import answer_attention, link_plan_to_ticket, plan_task
from forgeflow.superagent.watchdog import EffectWatchdog
from forgeflow.superagent.workers import Router

DATABASE_URL = os.environ.get("FORGEFLOW_CONTROL_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DATABASE_URL,
                                reason="FORGEFLOW_CONTROL_DATABASE_URL not set")


class _Adapter:
    def __init__(self) -> None:
        self.operations: list[dict] = []
        self.writes: list[tuple[str, list, dict]] = []

    def search_read(self, model, domain, fields, limit=100, order=None, offset=0):
        if model == "forgeflow.execution_operation":
            return list(self.operations)
        return []

    def write(self, model, ids, values):
        self.writes.append((model, list(ids), dict(values)))
        return True


class _Business:
    def __init__(self, plan_state: str = "approved") -> None:
        self.adapter = _Adapter()
        self.prepared = PreparedRecovery(
            exception_id=5, plan_id=77, plan_hash="a" * 64, snapshot_hash="b" * 64,
            facts={}, execution_identity="identity:77", plan_state=plan_state,
            actions=())
        self.revoke_calls = 0
        self.reconcile_state = "unknown"
        self.approvals = 0

    def load_prepared(self, plan_id: int) -> PreparedRecovery:
        assert int(plan_id) == 77
        return self.prepared

    def revoke(self, prepared, *, reason: str = "") -> dict:
        self.revoke_calls += 1
        self.prepared = PreparedRecovery(
            exception_id=prepared.exception_id, plan_id=prepared.plan_id,
            plan_hash=prepared.plan_hash, snapshot_hash=prepared.snapshot_hash,
            facts=prepared.facts, execution_identity="", plan_state="awaiting_approval",
            actions=())
        return {"plan_id": prepared.plan_id, "already_revoked": False}

    def approve(self, prepared, *, approver_uid, comment, expires_in_hours=24):
        self.approvals += 1
        self.prepared = replace(prepared, plan_state="approved",
                                execution_identity=f"identity:77:approval:{self.approvals}")
        return 100 + self.approvals

    def reconcile(self, prepared, *, idempotency_key: str) -> ExecutionResult:
        return ExecutionResult(operation_id=31, state=self.reconcile_state,
                               readback={"state": self.reconcile_state},
                               receipt_id=0)


def _seed():
    tenant = f"ops-{uuid.uuid4().hex}"
    store = ControlStore(DATABASE_URL)
    store.migrate()
    store.seed_tenant(tenant, "Ops", 1,
                      (("planner", "Planner", "planner"),
                       ("approver", "Approver", "approver")))
    ctx = TenantContext(tenant, "planner", frozenset({Role.PLANNER}), 1)
    engine = ControlEngine(store)
    opened = engine.open_task(ctx, object_ref="purchase.order:9",
                              goal="recover supply", state="running")
    link_plan_to_ticket(store, ctx, plan_id=77, ticket_id=opened["ticket_id"],
                        question="Approve the plan.")
    return tenant, store, engine, ctx, opened["ticket_id"]


def test_revoking_an_unexecuted_approval_returns_the_task_to_review() -> None:
    tenant, store, engine, planner_ctx, ticket_id = _seed()
    business = _Business()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    try:
        engine.request_effect(approver, ticket_id=ticket_id,
                              kind="apply_approved_plan", payload={"plan_id": 77})
        result = revoke_approval(store, approver, business, plan_id=77,
                                 reason="wrong supplier")
        assert result["revoked"] is True and result["cancelled_effects"] == 1
        assert business.revoke_calls == 1
        effect = store.connection.execute(
            "SELECT state FROM control_effects WHERE tenant_id=%s AND ticket_id=%s "
            "AND kind='apply_approved_plan' ORDER BY created_at DESC LIMIT 1",
            (tenant, ticket_id)).fetchone()
        store.connection.commit()
        assert effect["state"] == "cancelled"
        assert engine.get_ticket(planner_ctx, ticket_id)["state"] == "awaiting_approval"
        kinds = [row["kind"] for row in engine.ticket_events(planner_ctx, ticket_id)]
        assert "plan_approval_revoked" in kinds
    finally:
        with store.connection.transaction():
            store.connection.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_an_approval_cannot_be_revoked_after_an_operation_was_dispatched() -> None:
    tenant, store, engine, _planner, ticket_id = _seed()
    business = _Business()
    business.adapter.operations = [{"id": 31}]
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    try:
        with pytest.raises(PermissionError, match="plan_already_executing"):
            revoke_approval(store, approver, business, plan_id=77)
        assert business.revoke_calls == 0
    finally:
        with store.connection.transaction():
            store.connection.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_reapproval_links_new_attention_and_new_effect_without_erasing_history() -> None:
    tenant, store, engine, _planner, ticket_id = _seed()
    business = _Business()
    principal = f"approver-{tenant}"
    approver = TenantContext(tenant, principal, frozenset({Role.APPROVER}), 1)
    try:
        bind_odoo_user(store, principal_id=principal, tenant_id=tenant,
                       odoo_user_id=7, role="approver")
        first_attention = answer_attention(store, approver, plan_id=77).attention_id
        old_effect = request_execution(store, approver, business, plan_id=77)
        identities = [business.prepared.execution_identity]
        for _ in range(2):
            revoked = revoke_approval(store, approver, business, plan_id=77, reason="Reconsider")
            linked = plan_task(store, tenant_id=tenant, plan_id=77)
            assert linked.attention_id == revoked["attention_id"]
            assert linked.attention_id != first_attention
            assert linked.attention_state == "open"
            assert engine.get_ticket(approver, ticket_id)["state"] == "awaiting_approval"
            approved = approve_plan(store, approver, business, plan_id=77, comment="Reviewed again")
            assert approved["already_approved"] is False
            assert plan_task(store, tenant_id=tenant, plan_id=77).attention_state == "answered"
            assert engine.get_ticket(approver, ticket_id)["state"] == "queued"
            new_effect = request_execution(store, approver, business, plan_id=77)
            assert new_effect["effect_id"] != old_effect["effect_id"]
            assert new_effect["state"] == "pending" and not new_effect["reused"]
            assert request_execution(store, approver, business, plan_id=77)["effect_id"] == new_effect["effect_id"]
            assert approve_plan(store, approver, business, plan_id=77)["already_approved"]
            identities.append(business.prepared.execution_identity)
            old_effect = new_effect
        effects = store.connection.execute(
            "SELECT state, payload FROM control_effects WHERE tenant_id=%s AND ticket_id=%s "
            "AND kind='apply_approved_plan' ORDER BY created_at", (tenant, ticket_id)).fetchall()
        attentions = store.connection.execute(
            "SELECT state FROM control_attentions WHERE tenant_id=%s AND ticket_id=%s "
            "AND need_type='approval'", (tenant, ticket_id)).fetchall()
        store.connection.commit()
        assert [row["state"] for row in effects] == ["cancelled", "cancelled", "pending"]
        assert [row["payload"]["execution_identity"] for row in effects] == identities
        assert len(attentions) == 3 and all(row["state"] == "answered" for row in attentions)
        events = engine.ticket_events(approver, ticket_id)
        assert sum(row["kind"] == "plan_approval_revoked" for row in events) == 2
        assert sum(row["kind"] == "plan_approved" for row in events) == 2
    finally:
        with store.connection.transaction():
            store.connection.execute("DELETE FROM control_odoo_bindings WHERE tenant_id=%s", (tenant,))
            store.connection.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_simultaneous_execution_requests_enqueue_only_one_effect() -> None:
    tenant, store, _engine, _planner, ticket_id = _seed()
    business = _Business()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    barrier = Barrier(6)
    load = business.load_prepared

    def simultaneous_load(plan_id):
        value = load(plan_id)
        barrier.wait(timeout=10)
        return value

    business.load_prepared = simultaneous_load
    try:
        answer_attention(store, approver, plan_id=77)

        def enqueue(_):
            other = ControlStore(DATABASE_URL)
            try:
                return request_execution(other, approver, business, plan_id=77)
            finally:
                other.close()

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(enqueue, range(6)))
        assert len({row["effect_id"] for row in results}) == 1
        assert sum(not row["reused"] for row in results) == 1
        count = store.connection.execute(
            "SELECT count(*) AS n FROM control_effects WHERE tenant_id=%s AND ticket_id=%s "
            "AND kind='apply_approved_plan'", (tenant, ticket_id)).fetchone()["n"]
        store.connection.commit()
        assert count == 1
    finally:
        with store.connection.transaction():
            store.connection.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_existing_legacy_pending_effect_is_reused_during_upgrade() -> None:
    tenant, store, engine, _planner, ticket_id = _seed()
    business = _Business()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    try:
        answer_attention(store, approver, plan_id=77)
        old_id = engine.request_effect(approver, ticket_id=ticket_id,
            kind="apply_approved_plan", payload={"plan_id": 77},
            idempotency_key=f"apply:77:{business.prepared.plan_hash[:12]}")
        queued = request_execution(store, approver, business, plan_id=77)
        assert queued["effect_id"] == old_id and queued["reused"]
    finally:
        with store.connection.transaction():
            store.connection.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_revoked_legacy_failed_effect_does_not_block_a_new_approval() -> None:
    tenant, store, engine, _planner, ticket_id = _seed()
    business = _Business()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    try:
        answer_attention(store, approver, plan_id=77)
        old_id = engine.request_effect(approver, ticket_id=ticket_id,
            kind="apply_approved_plan", payload={"plan_id": 77},
            idempotency_key=f"apply:77:{business.prepared.plan_hash[:12]}")
        with store.transaction() as cursor:
            cursor.execute("UPDATE control_effects SET state='failed' WHERE id=%s", (old_id,))
        revoke_approval(store, approver, business, plan_id=77)
        business.approve(business.prepared, approver_uid=7, comment="new approval")
        answer_attention(store, approver, plan_id=77)
        queued = request_execution(store, approver, business, plan_id=77)
        assert queued["effect_id"] != old_id and not queued["reused"]
        assert queued["state"] == "pending"
    finally:
        with store.connection.transaction():
            store.connection.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_retry_after_erp_approval_finishes_the_open_attention_without_new_decision() -> None:
    tenant, store, _engine, _planner, _ticket_id = _seed()
    business = _Business()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    try:
        result = approve_plan(store, approver, business, plan_id=77)
        assert result["already_approved"] and result["attention"] == "answered"
        assert business.approvals == 0
        assert request_execution(store, approver, business, plan_id=77)["state"] == "pending"
    finally:
        with store.connection.transaction():
            store.connection.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_reconciling_an_unknown_write_blocks_and_asks_for_verification() -> None:
    tenant, store, engine, planner_ctx, ticket_id = _seed()
    business = _Business()
    try:
        result = reconcile_execution(store, planner_ctx, business, plan_id=77,
                                     idempotency_key="plan:abc:action")
        assert result["state"] == "unknown" and result["next"] == "needs_investigation"
        assert engine.get_ticket(planner_ctx, ticket_id)["state"] == "blocked"
        open_needs = [row["need_type"] for row in store.connection.execute(
            "SELECT need_type FROM control_attentions WHERE tenant_id=%s "
            "AND ticket_id=%s AND state='open'",
            (tenant, ticket_id)).fetchall()]
        store.connection.commit()
        assert "result_unknown" in open_needs
    finally:
        with store.connection.transaction():
            store.connection.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_reconciling_a_successful_write_continues_to_verification() -> None:
    tenant, store, engine, planner_ctx, ticket_id = _seed()
    business = _Business()
    business.reconcile_state = "succeeded"
    try:
        result = reconcile_execution(store, planner_ctx, business, plan_id=77,
                                     idempotency_key="plan:abc:action")
        assert result["next"] == "continue_verification"
        assert engine.get_ticket(planner_ctx, ticket_id)["state"] == "verifying"
    finally:
        with store.connection.transaction():
            store.connection.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


@pytest.mark.parametrize("first", ["http", "background"])
def test_http_and_background_share_one_fenced_apply_and_verification(first):
    tenant, store, engine, _planner, ticket_id = _seed()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    business = _Business()
    calls = []
    entered, release = Event(), Event()

    def apply(prepared):
        calls.append(("apply", prepared.plan_id))
        entered.set()
        assert release.wait(10)
        return PlanExecutionResult(77, "executed", ({"action_id": "buy", "state": "succeeded"},))

    def verify(prepared):
        calls.append(("verify", prepared.plan_id))
        return VerificationResult("verified", (VerificationCheck("receipt", "pass"),))

    def run_other(mode):
        other = ControlStore(DATABASE_URL)
        try:
            if mode == "http":
                return apply_plan_now(other, approver, business, task=task)
            dispatcher = Dispatcher(other, Router())
            PlanEffects(business).register(dispatcher)
            return dispatcher.tick("background", tenant_id=tenant, effect_id=queued["effect_id"])
        finally:
            other.close()

    business.apply_plan, business.verify_plan = apply, verify
    business.executor = SimpleNamespace(readback=lambda plan_id: {})
    try:
        task = answer_attention(store, approver, plan_id=77)
        queued = request_execution(store, approver, business, plan_id=77)
        with ThreadPoolExecutor(max_workers=2) as pool:
            producer = pool.submit(run_other, first)
            assert entered.wait(5)
            if first == "http":
                assert run_other("background") is None
                release.set()
                response = producer.result()
            else:
                consumer = pool.submit(run_other, "http")
                release.set()
                assert producer.result()["state"] == "executed"
                response = consumer.result()
        assert (response[0].actions, response[1].checks) == (
            ({"action_id": "buy", "state": "succeeded"},), (VerificationCheck("receipt", "pass"),))
        assert apply_plan_now(store, approver, business, task=task) == response
        assert calls == [("apply", 77), ("verify", 77)]
        assert engine.get_ticket(approver, ticket_id)["state"] == "completed"
        with store.transaction() as cursor:
            jobs = cursor.execute(
                "SELECT kind, state, attempt FROM control_effects WHERE tenant_id=%s "
                "AND ticket_id=%s AND kind IN ('apply_approved_plan','verify_execution')",
                (tenant, ticket_id)).fetchall()
        assert sorted((job["kind"], job["state"], job["attempt"]) for job in jobs) == [
            ("apply_approved_plan", "completed", 1), ("verify_execution", "completed", 1)]
    finally:
        release.set()
        with store.transaction() as cursor:
            cursor.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_unknown_apply_is_reconciled_without_replaying_the_write():
    tenant, store, engine, _planner, ticket_id = _seed()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    business = _Business()
    calls = []

    def lost_reply(prepared):
        calls.append(prepared.plan_id)
        raise ConnectionError("ERP disconnected after dispatch")

    business.apply_plan = lost_reply
    try:
        task = answer_attention(store, approver, plan_id=77)
        for _ in range(2):
            with pytest.raises(ValueError, match="plan_apply_failed:unknown"):
                apply_plan_now(store, approver, business, task=task)
        assert calls == [77]
        with store.transaction() as cursor:
            jobs = cursor.execute(
                "SELECT kind, state FROM control_effects WHERE tenant_id=%s "
                "AND ticket_id=%s AND kind IN ('apply_approved_plan','reconcile_execution')",
                (tenant, ticket_id)).fetchall()
        assert sorted((job["kind"], job["state"]) for job in jobs) == [
            ("apply_approved_plan", "failed"), ("reconcile_execution", "pending")]
    finally:
        with store.transaction() as cursor:
            cursor.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_http_after_a_lost_write_lease_only_reads_its_state():
    tenant, store, engine, _planner, ticket_id = _seed()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    business = _Business()
    try:
        task = answer_attention(store, approver, plan_id=77)
        queued = request_execution(store, approver, business, plan_id=77)
        job = engine.claim_effect("lost-worker", tenant_id=tenant, effect_id=queued["effect_id"])
        with store.transaction() as cursor:
            cursor.execute("UPDATE control_effects SET lease_expires_at=now() - interval '1 minute' "
                           "WHERE id=%s", (job["id"],))
        assert EffectWatchdog(store).reap_expired(tenant_id=tenant)["reconciling"] == 1
        with pytest.raises(ValueError, match="plan_apply_failed:reconcile_required"):
            apply_plan_now(store, approver, business, task=task)
        with store.transaction() as cursor:
            row = cursor.execute("SELECT state, attempt FROM control_effects WHERE id=%s",
                                 (job["id"],)).fetchone()
        assert (row["state"], row["attempt"]) == ("reconcile_required", 1)
        assert engine.get_ticket(approver, ticket_id)["state"] == "blocked"
    finally:
        with store.transaction() as cursor:
            cursor.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_pre_upgrade_dispatcher_result_replays_execution_and_marks_missing_supply_evidence():
    tenant, store, engine, _planner, ticket_id = _seed()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    business = _Business()
    business.prepared = replace(business.prepared, facts={"replacement": {}})
    try:
        task = answer_attention(store, approver, plan_id=77)
        queued = request_execution(store, approver, business, plan_id=77)
        claimed = engine.claim_effect("pre-upgrade", tenant_id=tenant, effect_id=queued["effect_id"])
        verify_id = engine.request_effect(approver, ticket_id=ticket_id, kind="verify_execution",
                                          payload={"plan_id": 77})
        engine.complete_effect(effect_id=claimed["id"], tenant_id=tenant,
            fencing_token=claimed["fencing_token"], detail={
                "plan_id": 77, "status": "completed", "state": "executed",
                "operations": [{"action_id": "buy", "state": "succeeded"}],
                "verify_effect": verify_id})
        claimed = engine.claim_effect("pre-upgrade", tenant_id=tenant, effect_id=verify_id)
        engine.complete_effect(effect_id=verify_id, tenant_id=tenant,
            fencing_token=claimed["fencing_token"], detail={
                "plan_id": 77, "status": "completed", "verification": "verified", "checks": 1})
        applied, result = apply_plan_now(store, approver, business, task=task)
        assert applied.succeeded and result.status == "unknown"
        assert result.checks[-1].code == "replacement_goal_evidence_missing"
    finally:
        with store.transaction() as cursor:
            cursor.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_pre_upgrade_sync_apply_reads_erp_receipt_after_approval_expiry():
    tenant, store, engine, _planner, ticket_id = _seed()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    business = _Business()
    response = (PlanExecutionResult(77, "executed"), VerificationResult("verified"))
    reads = []
    def previous(prepared):
        reads.append(prepared.execution_identity)
        return response
    business.verifier = SimpleNamespace(previous_execution=previous)
    try:
        task = answer_attention(store, approver, plan_id=77)
        effect = request_execution(store, approver, business, plan_id=77)
        for stage in ("executing", "verifying", "completed"):
            engine.mark_execution(approver, ticket_id=ticket_id, stage=stage,
                                  reason="verification_verified")
        with store.transaction() as cursor:
            cursor.execute("UPDATE control_effects SET state='cancelled' WHERE id=%s",
                           (effect["effect_id"],))
        business.prepared = replace(business.prepared, detail={"approval_expires_at": "2020-01-01"})
        assert apply_plan_now(store, approver, business, task=task) == response
        assert reads == ["identity:77"]
    finally:
        with store.transaction() as cursor:
            cursor.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_reconciliation_rejects_an_unrelated_attention_before_erp_readback():
    tenant, store, _engine, ctx, _ticket_id = _seed()
    try:
        task = plan_task(store, tenant_id=tenant, plan_id=77)
        with pytest.raises(ValueError, match="attention_not_reconcilable"):
            reconcile_execution(store, ctx, _Business(), plan_id=77,
                                idempotency_key="", attention_id=task.attention_id)
        with pytest.raises(LookupError, match="attention_missing"):
            reconcile_execution(store, ctx, _Business(), plan_id=77,
                                idempotency_key="", attention_id=str(uuid.uuid4()))
    finally:
        with store.transaction() as cursor:
            cursor.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


@pytest.mark.parametrize("other_blocker", [False, True])
def test_bound_readback_can_resume_only_its_parked_verification(other_blocker):
    tenant, store, engine, planner, ticket_id = _seed()
    approver = TenantContext(tenant, "approver", frozenset({Role.APPROVER}), 1)
    business = _Business()
    key = "plan:abc:action"
    try:
        answer_attention(store, approver, plan_id=77)
        verification_key = "verify:77:" + business.prepared.plan_hash[:12]
        effects = [engine.request_effect(approver, ticket_id=ticket_id, kind=kind,
                                         payload={"plan_id": 77}, idempotency_key=identity)
                   for kind, identity in [("verify_execution", verification_key),
                                          ("verify_execution", "verify:77:older"),
                                          ("apply_approved_plan", "apply:77")]]
        reconcile_execution(store, planner, business, plan_id=77, idempotency_key=key)
        if other_blocker:
            engine.open_attention(planner, ticket_id=ticket_id, need_type="budget",
                                  question="Check the spending limit.")
        business.reconcile_state = "succeeded"
        if other_blocker:
            with pytest.raises(ValueError, match="reconciliation_blocked"):
                reconcile_execution(store, planner, business, plan_id=77, idempotency_key=key)
        else:
            result = reconcile_execution(store, planner, business, plan_id=77, idempotency_key=key)
            assert result["verify_effect"] == effects[0]
            assert result["ticket_state"] == "verifying"
        holds = store.connection.execute(
            "SELECT state FROM control_attentions WHERE tenant_id=%s AND ticket_id=%s "
            "AND need_type='result_unknown'", (tenant, ticket_id)).fetchall()
        assert [row["state"] for row in holds] == ["open" if other_blocker else "answered"]
        runnable = store.connection.execute(
            "SELECT id FROM control_effects WHERE tenant_id=%s AND state='pending' "
            "AND available_at<=now()", (tenant,)).fetchall()
        assert [str(row["id"]) for row in runnable] == ([] if other_blocker else [effects[0]])
    finally:
        store.connection.rollback()
        with store.transaction() as cursor:
            cursor.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def test_cancellation_review_is_shared_by_submitters_and_revisions_are_readable():
    from forgeflow.superagent.sources import admit_purchase_cancellation
    from forgeflow.superagent.tasks import list_plan_tasks

    tenant = f"shared-review-{uuid.uuid4().hex}"
    store = ControlStore(DATABASE_URL)
    store.migrate()
    actors = ("one", "two", "unrelated")
    store.seed_tenant(tenant, "Shared", principals=tuple((a, a, "planner") for a in actors))
    engine = ControlEngine(store)
    first, second, _ = [TenantContext(tenant, a, frozenset({Role.PLANNER}), 1) for a in actors]
    order = {"id": 71, "state": "cancel", "company_id": [3, "Factory"]}
    try:
        case = admit_purchase_cancellation(engine, first, order=order, reason="supplier cancelled")
        a = link_plan_to_ticket(store, first, plan_id=200, ticket_id=case.ticket_id,
                                event_payload={"snapshot_hash": "version-one"})
        replay = admit_purchase_cancellation(engine, second, order=order, reason="recheck")
        assert replay.ticket_id == case.ticket_id
        assert link_plan_to_ticket(store, second, plan_id=200, ticket_id=case.ticket_id) == a
        b = link_plan_to_ticket(store, second, plan_id=201, ticket_id=case.ticket_id,
                                event_payload={"snapshot_hash": "version-two"})
        assert a != b
        assert plan_task(store, tenant_id=tenant, plan_id=200).attention_state == "dismissed"
        assert plan_task(store, tenant_id=tenant, plan_id=201).attention_state == "open"
        for actor in actors:
            listed = list_plan_tasks(store, tenant_id=tenant, principal_id=actor)
            assert [item["plan_id"] for item in listed] == ([] if actor == "unrelated" else [201])
        events = engine.ticket_events(first, case.ticket_id)
        assert [event["payload"]["plan_id"] for event in events if event["kind"] == "plan_prepared"] == [200, 201]
        other = engine.open_task(first, object_ref="purchase.order:72", goal="different cancellation")
        with pytest.raises(ValueError, match="plan_already_linked"):
            link_plan_to_ticket(store, first, plan_id=201, ticket_id=other["ticket_id"])
    finally:
        with store.transaction() as cursor:
            cursor.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()
