"""The queue consumer registers all workbench capabilities using its own control store."""
from __future__ import annotations

from types import SimpleNamespace

from forgeflow.superagent.dispatcher_cli import build_dispatcher, knowledge_toolbox


def test_knowledge_tools_are_registered_for_a_published_corpus(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGEFLOW_KNOWLEDGE_ROOT", str(tmp_path))
    # The published generation is resolved on each call, so registration only
    # needs a valid semantic configuration and the already-open dispatcher store.
    monkeypatch.setattr("forgeflow.semantic.SemanticConfig.from_env", lambda: object())
    store = object()
    box = knowledge_toolbox(store)
    assert box is not None
    assert box.names == frozenset({"knowledge_search", "knowledge_read_source"})
    assert box._store is store


def test_one_dispatcher_services_investigation_research_and_plan_effects(monkeypatch):
    monkeypatch.setattr("forgeflow.superagent.dispatcher_cli.resolver_from_env", lambda: None)
    store = object()
    dispatcher = build_dispatcher(store, adapter=object(), runner=None,
                                  harness=SimpleNamespace(ask=lambda _: None),
                                  pi=SimpleNamespace(ask=lambda _: None))
    assert dispatcher.router.registry.capabilities == {"assess", "research"}
    assert {"prepare_plan", "apply_approved_plan", "verify_execution",
            "reconcile_execution", "launch_worker", "route_decision"} <= dispatcher.handlers.keys()
    assert dispatcher.quotas is not None
