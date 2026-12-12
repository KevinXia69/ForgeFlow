"""Exercise operator input delivery across real dispatcher and watchdog transactions."""
from __future__ import annotations

import os
import uuid

import pytest

from forgeflow.superagent import (
    CallableWorker,
    ControlEngine,
    ControlStore,
    Dispatcher,
    EffectWatchdog,
    LateResultRejected,
    Role,
    Router,
    TenantContext,
    WorkerResult,
)

DATABASE_URL = os.environ.get("FORGEFLOW_CONTROL_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="FORGEFLOW_CONTROL_DATABASE_URL not set")
ORDER = "purchase.order:228"


class Interrupted(BaseException):
    """The process disappears before the worker result commits."""


@pytest.fixture
def investigation():
    tenant = f"recovery-{uuid.uuid4().hex}"
    store = ControlStore(DATABASE_URL)
    try:
        store.migrate()
        store.seed_tenant(tenant, "Recovery", 1, (("planner", "Planner", "planner"),))
        ctx = TenantContext(tenant, "planner", frozenset({Role.PLANNER}), 1)
        engine = ControlEngine(store)
        ticket = engine.admit_trigger(
            ctx, source_id="odoo20.purchase_order", external_event_id="PO-228-cancel-1",
            payload_hash="a" * 64, object_ref=ORDER, goal="Recover supply",
            goal_kind="supply_cancelled", initial_effect_kind="launch_worker",
            capability="assess", cancellation_key="1:228:1")
        yield store, ctx, engine, ticket.ticket_id
    finally:
        with store.transaction() as cursor:
            cursor.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
        store.close()


def _dispatcher(store, run):
    router = Router()
    router.register(CallableWorker("probe", {"assess"}, run))
    return Dispatcher(store, router)


def _recover(store, ctx, ticket_id):
    with store.transaction() as cursor:
        [effect] = cursor.execute(
            "UPDATE control_effects SET lease_expires_at=now()-interval '1 minute' "
            "WHERE tenant_id=%s AND ticket_id=%s AND state='running' RETURNING id",
            (ctx.tenant_id, ticket_id)).fetchall()
    sweep = EffectWatchdog(store, backoff_seconds=0).sweep(tenant_id=ctx.tenant_id)
    assert sweep["recovered"] == 1
    return str(effect["id"])


def _pending(store, ctx, ticket_id):
    with store.transaction() as cursor:
        return cursor.execute(
            "SELECT kind, payload->>'object_ref' AS object_ref FROM control_effects "
            "WHERE tenant_id=%s AND ticket_id=%s AND state='pending'",
            (ctx.tenant_id, ticket_id)).fetchall()


@pytest.mark.parametrize("scenario", ["normal", "lease_expired", "new_input_before_retry"])
def test_answer_resumes_same_order_and_queues_one_plan(investigation, scenario):
    store, ctx, engine, ticket_id = investigation
    requests = []
    answer = {"deadline": "2030-09-03"}
    interrupt = scenario != "normal"
    extra = {"message": "Use rail"} if scenario == "new_input_before_retry" else None

    def run(request):
        requests.append(request)
        if len(requests) == 1:
            return WorkerResult("needs_input", "Need deadline", unknowns=("Deadline?",))
        if interrupt and len(requests) == 2:
            raise Interrupted()
        if extra and len(requests) == 3:
            return WorkerResult("completed", "Deadline checked")
        return WorkerResult("completed", "Ready", plan_request={"objective": "replace"})

    dispatcher = _dispatcher(store, run)
    assert dispatcher.tick("first", tenant_id=ctx.tenant_id)["status"] == "needs_input"
    [attention] = engine.list_attentions(ctx)
    engine.answer_attention(ctx, attention_id=str(attention["id"]), answer=answer)
    if interrupt:
        with pytest.raises(Interrupted):
            dispatcher.tick("interrupted", tenant_id=ctx.tenant_id)
        effect_id = _recover(store, ctx, ticket_id)
        if extra:
            engine.attach_input(ctx, ticket_id=ticket_id, body=extra)

    outcome = dispatcher.tick("resume", tenant_id=ctx.tenant_id)
    assert outcome["status"] == "completed", outcome
    resumed = requests[-1]
    if interrupt:
        old = requests[1]
        assert str(outcome["effect_id"]) == effect_id
        assert old.run_token != resumed.run_token
        assert old.inputs == resumed.inputs
        with pytest.raises(LateResultRejected):
            engine.record_worker_result(
                ctx, ticket_id=ticket_id, assignment_id=old.assignment_id,
                fencing_token=old.run_token,
                report={"status": "completed", "plan_request": {"objective": "stale"}})
    [reply] = resumed.inputs
    assert str(reply["id"]) == resumed.input["input_id"]
    assert reply["body"]["answer"] == answer
    if extra:
        assert [e["kind"] for e in _pending(store, ctx, ticket_id)] == ["launch_worker"]
        assert dispatcher.tick("next", tenant_id=ctx.tenant_id)["status"] == "completed"
        assert [row["body"] for row in requests[-1].inputs] == [extra]
    assert all(request.object_ref == ORDER for request in requests)
    assert _pending(store, ctx, ticket_id) == [{"kind": "prepare_plan", "object_ref": ORDER}]


def test_interrupted_plan_enqueue_rolls_back_report_and_consumption(investigation, monkeypatch):
    store, ctx, engine, ticket_id = investigation
    requests = []

    def run(request):
        requests.append(request)
        return WorkerResult("completed", "Ready", plan_request={"objective": "replace"})

    dispatcher = _dispatcher(store, run)
    promise = dispatcher.engine.promise_effect

    def interrupt_after_enqueue(cursor, **kwargs):
        effect_id = promise(cursor, **kwargs)
        if kwargs["kind"] == "prepare_plan":
            raise Interrupted()
        return effect_id

    with monkeypatch.context() as patch:
        patch.setattr(dispatcher.engine, "promise_effect", interrupt_after_enqueue)
        with pytest.raises(Interrupted):
            dispatcher.tick("first", tenant_id=ctx.tenant_id)
    [source] = requests[0].inputs
    with store.transaction() as cursor:
        attempt = cursor.execute(
            "SELECT state, result_json FROM control_assignments WHERE id=%s",
            (requests[0].assignment_id,)).fetchone()
        assert attempt == {"state": "running", "result_json": None}
        row = cursor.execute(
            "SELECT state, consumed_at FROM control_inputs WHERE id=%s", (source["id"],)).fetchone()
        assert row["state"] != "consumed" and row["consumed_at"] is None
    assert _pending(store, ctx, ticket_id) == []
    assert not any(e["kind"] == "worker_result" for e in engine.ticket_events(ctx, ticket_id))

    effect_id = _recover(store, ctx, ticket_id)
    outcome = dispatcher.tick("retry", tenant_id=ctx.tenant_id)
    assert str(outcome["effect_id"]) == effect_id and outcome["status"] == "completed"
    assert requests[1].inputs == requests[0].inputs
    with store.transaction() as cursor:
        row = cursor.execute(
            "SELECT state, consumed_by FROM control_inputs WHERE id=%s", (source["id"],)).fetchone()
        assert row["state"] == "consumed" and str(row["consumed_by"]) == requests[1].assignment_id
    assert sum(e["kind"] == "worker_result" for e in engine.ticket_events(ctx, ticket_id)) == 1
    assert _pending(store, ctx, ticket_id) == [{"kind": "prepare_plan", "object_ref": ORDER}]


def test_input_arriving_during_worker_reaches_next_request(investigation):
    store, ctx, engine, ticket_id = investigation
    requests = []
    extra = {"message": "Ship by air"}

    def run(request):
        requests.append(request)
        if len(requests) == 1:
            engine.attach_input(ctx, ticket_id=ticket_id, body=extra)
        return WorkerResult("completed", "Checked")

    dispatcher = _dispatcher(store, run)
    dispatcher.tick("first", tenant_id=ctx.tenant_id)
    dispatcher.tick("next", tenant_id=ctx.tenant_id)
    assert len(requests) == 2
    assert requests[1].object_ref == ORDER
    assert [row["body"] for row in requests[1].inputs] == [extra]
    assert engine.pending_effect_count(ctx.tenant_id) == 0


@pytest.mark.parametrize("audit", [True, False], ids=["proven", "unmatched"])
def test_upgrade_with_already_reaped_legacy_attempt(investigation, audit):
    store, ctx, engine, ticket_id = investigation
    original = engine.claim_effect("legacy", tenant_id=ctx.tenant_id)
    old = engine.start_assignment(ctx, ticket_id=ticket_id, capability="assess", runner="probe",
                                  fencing_token=original["fencing_token"])
    with store.transaction() as cursor:
        # Reproduce both parts of the pre-027 protocol. The watchdog already
        # cleared this token before the rolling upgrade stopped the consumer.
        cursor.execute("UPDATE control_inputs SET state='consumed', consumed_at=now(), consumed_by=%s "
                       "WHERE ticket_id=%s", (old, ticket_id))
        cursor.execute("UPDATE control_effects SET state='pending', lease_owner=NULL, "
                       "lease_expires_at=NULL, fencing_token=NULL WHERE id=%s", (original["id"],))
    if audit:
        engine.append_event(ctx, ticket_id=ticket_id, kind="lease_recovered",
                            payload={"effect_id": original["id"], "reason": "lease_expired",
                                     "state": "pending", "attempt": 1})
    engine.attach_input(ctx, ticket_id=ticket_id, body={"message": "new"})
    requests = []

    def run(request):
        requests.append(request)
        return WorkerResult("completed", "Ready", plan_request={"objective": "replace"})

    dispatcher = _dispatcher(store, run)
    outcome = dispatcher.tick("upgraded", tenant_id=ctx.tenant_id)
    with store.transaction() as cursor:
        row = cursor.execute(
            "SELECT a.state, i.consumed_by FROM control_assignments a "
            "JOIN control_inputs i ON i.ticket_id=a.ticket_id WHERE a.id=%s AND i.trigger_id IS NOT NULL",
            (old,)).fetchone()
    if not audit:
        assert not requests and outcome["error"] == "legacy_worker_unmatched"
        assert row["state"] == "running" and str(row["consumed_by"]) == old
        assert engine.list_attentions(ctx)[0]["need_type"] == "failure"
        return
    assert outcome["status"] == "completed", outcome
    assert row["state"] == "expired" and str(row["consumed_by"]) == requests[0].assignment_id
    assert [r["kind"] for r in requests[0].inputs] == ["event"]
    assert _pending(store, ctx, ticket_id) == [{"kind": "launch_worker", "object_ref": ORDER}]
    assert dispatcher.tick("next", tenant_id=ctx.tenant_id)["status"] == "completed"
    assert [r["body"] for r in requests[1].inputs] == [{"message": "new"}]
    assert _pending(store, ctx, ticket_id) == [{"kind": "prepare_plan", "object_ref": ORDER}]


def test_expired_report_rejected_before_sweep_and_recovery_waits_for_attention(investigation):
    store, ctx, engine, ticket_id = investigation
    requests = []

    def run(request):
        requests.append(request)
        with store.transaction() as cursor:
            cursor.execute("UPDATE control_effects SET lease_expires_at=now()-interval '1 minute' "
                           "WHERE ticket_id=%s AND state='running'", (ticket_id,))
        return WorkerResult("completed", "Too late", plan_request={"objective": "stale"})

    dispatcher = _dispatcher(store, run)
    outcome = dispatcher.tick("first", tenant_id=ctx.tenant_id)
    assert outcome["status"] == "discarded" and outcome["error"] == "worker_lease_expired"
    engine.open_attention(ctx, ticket_id=ticket_id, need_type="fact", question="Hold?")
    _recover(store, ctx, ticket_id)
    assert dispatcher.tick("second", tenant_id=ctx.tenant_id) is None
    assert len(requests) == 1
    assert _pending(store, ctx, ticket_id) == [{"kind": "launch_worker", "object_ref": ORDER}]
    assert not any(e["kind"] == "worker_result" for e in engine.ticket_events(ctx, ticket_id))
