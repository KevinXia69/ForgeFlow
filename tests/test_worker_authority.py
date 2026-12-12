"""Exercise the dispatcher's live mandate checks across PostgreSQL transactions."""
from __future__ import annotations

import json
import os
import uuid
from contextlib import closing

import pytest

from forgeflow.superagent import (
    CallableWorker,
    ControlEngine,
    ControlStore,
    Dispatcher,
    MandateDenied,
    ObjectScope,
    Role,
    Router,
    TenantContext,
    ToolLoopWorker,
    WorkerResult,
)
from forgeflow.superagent.workers import CallableModelRunner

DATABASE_URL = os.environ.get("FORGEFLOW_CONTROL_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="FORGEFLOW_CONTROL_DATABASE_URL not set")
ORDER = "purchase.order:228"


@pytest.fixture
def delegated_job():
    tenant = f"authority-{uuid.uuid4().hex}"
    with closing(ControlStore(DATABASE_URL)) as store:
        store.migrate()
        store.seed_tenant(tenant, "Authority", 1, (("planner", "Planner", "planner"),
                                                   ("admin", "Administrator", "admin")))
        try:
            ctx = TenantContext(tenant, "planner", frozenset({Role.PLANNER}), 1)
            engine = ControlEngine(store)
            mandate = engine.issue_mandate(
                ctx, capabilities=("assess",), object_refs=(ORDER,), budget_effects=2,
                tools=("odoo_read", "knowledge_search"), knowledge_scopes=("project",))
            ticket = engine.admit_trigger(
                ctx, source_id="test", external_event_id="cancel-228", payload_hash="a" * 64,
                object_ref=ORDER, goal="Recover supply", initial_effect_kind="launch_worker",
                capability="assess", mandate_id=mandate.id)
            yield engine, ctx, mandate, ticket.ticket_id
        finally:
            with store.transaction() as cursor:
                cursor.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))


def test_operator_reply_preserves_the_original_mandate(delegated_job):
    engine, ctx, mandate, ticket_id = delegated_job
    requests = []

    def run(request):
        requests.append(request)
        request.authorize_tool("odoo_read")
        with pytest.raises(MandateDenied, match="mandate_tool_denied"):
            request.authorize_tool("web_search")
        if len(requests) == 1:
            return WorkerResult("needs_input", "Need deadline", unknowns=("Deadline?",))
        return WorkerResult("completed", "Checked")

    router = Router()
    router.register(CallableWorker("probe", {"assess"}, run))
    dispatcher = Dispatcher(engine.store, router)
    first = dispatcher.tick("first", tenant_id=ctx.tenant_id)
    assert first["status"] == "needs_input", first
    [attention] = engine.list_attentions(ctx)
    # Extra fields in an answer are task data and confer no new authority.
    answer = {"deadline": "2030-09-03", "object_ref": "purchase.order:229",
              "tools": ["web_search"], "knowledge_scopes": ["finance"]}
    engine.answer_attention(ctx, attention_id=str(attention["id"]), answer=answer)
    outcome = dispatcher.tick("resume", tenant_id=ctx.tenant_id)
    assert outcome["status"] == "completed", outcome
    initial, resumed = requests
    assert initial.assignment_id != resumed.assignment_id
    assert resumed.inputs[0]["body"]["answer"] == answer
    for request in requests:
        assert request.ticket_id == ticket_id and request.mandate_id == mandate.id
        assert request.principal_id == ctx.principal_id
        assert request.object_ref == ORDER
        assert request.object_scope == ObjectScope.of({ORDER})
        assert frozenset(request.tools) == mandate.tools
        assert request.knowledge_scopes == mandate.knowledge_scopes


class RecordingTools:
    """The registered gateway intentionally exposes more tools than the mandate."""

    names = frozenset({"odoo_read", "web_search"})

    def __init__(self):
        self.calls = []

    def call(self, tool, arguments, *, scope):
        self.calls.append(tool)
        return {}


def test_disallowed_model_tool_never_reaches_the_gateway(delegated_job):
    engine, ctx, _, _ = delegated_job
    tools = RecordingTools()
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return '{"action":"tool","tool":"web_search","arguments":{"query":"price"}}'

    router = Router()
    router.register(ToolLoopWorker("probe", {"assess"}, runner=CallableModelRunner(ask),
                                   tools=tools))
    outcome = Dispatcher(engine.store, router).tick("first", tenant_id=ctx.tenant_id)
    assert tools.calls == []
    [prompt] = prompts
    assert "odoo_read" in prompt and "web_search" not in prompt
    assert outcome["status"] == "failed", outcome
    assert outcome["summary"].startswith("tool_denied:")


@pytest.mark.parametrize("action", ["tool", "final"])
def test_revocation_during_model_call_stops_tools_and_late_reports(delegated_job, action):
    engine, ctx, mandate, ticket_id = delegated_job
    tools = RecordingTools()
    admin = TenantContext(ctx.tenant_id, "admin", frozenset({Role.ADMIN}), 1)

    def ask(prompt):
        # Commit the revocation on a second connection while the worker runs.
        with closing(ControlStore(DATABASE_URL)) as other:
            ControlEngine(other).revoke_mandate(admin, mandate.id)
        if action == "tool":
            return json.dumps({"action": "tool", "tool": "odoo_read", "arguments": {
                "model": "purchase.order", "ids": [228], "fields": ["state"]}})
        return json.dumps({"action": "final", "report": {
            "status": "completed", "summary": "Late report",
            "plan_request": {"objective": "replace"}}})

    router = Router()
    router.register(ToolLoopWorker("probe", {"assess"}, runner=CallableModelRunner(ask),
                                   tools=tools))
    outcome = Dispatcher(engine.store, router).tick("first", tenant_id=ctx.tenant_id)
    assert tools.calls == []
    events = [event["kind"] for event in engine.ticket_events(ctx, ticket_id)]
    assert "mandate_revoked" in events and "worker_result" not in events, outcome
    assert engine.get_ticket(ctx, ticket_id)["state"] == "blocked"
    with engine.store.transaction() as cursor:
        [assignment] = cursor.execute(
            "SELECT state, ceased_at FROM control_assignments WHERE tenant_id=%s AND ticket_id=%s",
            (ctx.tenant_id, ticket_id)).fetchall()
        [effect] = cursor.execute(
            "SELECT kind, state FROM control_effects WHERE tenant_id=%s AND ticket_id=%s",
            (ctx.tenant_id, ticket_id)).fetchall()
    assert assignment["state"] in {"rejected", "cancelled", "failed"}, outcome
    assert assignment["ceased_at"] is not None
    assert effect["kind"] == "launch_worker" and effect["state"] in {"cancelled", "failed"}, outcome


def test_exhausted_lease_preserves_narrower_launch_options_on_answer(delegated_job):
    from forgeflow.superagent import EffectWatchdog

    engine, ctx, _, ticket_id = delegated_job
    with engine.store.transaction() as cursor:
        cursor.execute(
            "UPDATE control_effects SET payload=payload || %s::jsonb WHERE ticket_id=%s",
            (json.dumps({"tools": ["odoo_read"], "budget_tokens": 37, "budget_seconds": 12}),
             ticket_id))

    class Interrupted(BaseException):
        pass

    requests = []

    def run(request):
        requests.append(request)
        with pytest.raises(MandateDenied, match="mandate_tool_denied"):
            request.authorize_tool("knowledge_search")
        if len(requests) == 1:
            raise Interrupted()
        return WorkerResult("completed", "Ready")

    router = Router()
    router.register(CallableWorker("probe", {"assess"}, run))
    dispatcher = Dispatcher(engine.store, router)
    with pytest.raises(Interrupted):
        dispatcher.tick("lost", tenant_id=ctx.tenant_id)
    with engine.store.transaction() as cursor:
        cursor.execute("UPDATE control_effects SET lease_expires_at=now()-interval '1 minute' "
                       "WHERE ticket_id=%s", (ticket_id,))
    assert EffectWatchdog(engine.store, max_attempts=1).reap_expired(tenant_id=ctx.tenant_id)["failed"] == 1
    [attention] = engine.list_attentions(ctx)
    engine.answer_attention(ctx, attention_id=str(attention["id"]), answer={"retry": True})
    assert dispatcher.tick("resumed", tenant_id=ctx.tenant_id)["status"] == "completed"
    assert len(requests) == 2
    for request in requests:
        assert request.tools == ("odoo_read",)
        assert (request.budget_tokens, request.budget_seconds) == (37, 12)


def test_explicit_mandate_cannot_impersonate_trigger_admission(delegated_job):
    engine, ctx, _, _ = delegated_job
    with pytest.raises(ValueError, match="reserved_mandate_origin"):
        engine.issue_mandate(ctx, object_refs=(ORDER,), metadata={"origin": "trigger_admission"})


@pytest.mark.parametrize("status", ["completed", "needs_input"])
def test_worker_cannot_request_direct_execution(delegated_job, status):
    engine, ctx, _, _ = delegated_job
    router = Router()
    router.register(CallableWorker("probe", {"assess"}, lambda request: WorkerResult(
        status, "Investigated", next_effect="apply_approved_plan",
        attention=({"need": "approval", "question": "Buy?"},))))
    assert Dispatcher(engine.store, router).tick("investigate", tenant_id=ctx.tenant_id)["status"] == status
    assert engine.pending_effect_count(ctx.tenant_id) == 0
    assert all(a["need_type"] != "approval" for a in engine.list_attentions(ctx))
