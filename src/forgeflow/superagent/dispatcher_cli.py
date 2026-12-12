"""Composition and polling shared by the supervisor and standalone dispatcher."""
from __future__ import annotations

import argparse
import json
import os
import signal
import threading
from pathlib import Path

from forgeflow.integrations.odoo20 import Odoo20BusinessService, resolver_from_env

from ..control.quotas import QuotaLimits, QuotaStore
from .dispatcher import Dispatcher, DispatcherLoop
from .plan_effects import PlanEffects
from .tools import CompositeToolBox, OdooReadToolBox, ScopedKnowledgeToolBox
from .workers import DshWorker, PiWorker, Router, ToolLoopWorker


def knowledge_toolbox(store):
    """Resolve document visibility against the dispatcher's tenant-scoped connection."""
    from forgeflow.semantic import SemanticConfig

    try:
        SemanticConfig.from_env()
    except Exception as error:
        print(json.dumps({"knowledge_tools": "unavailable",
                          "error": type(error).__name__}), flush=True)
        return None
    return ScopedKnowledgeToolBox(store=store, root=Path(
        os.environ.get("FORGEFLOW_KNOWLEDGE_ROOT", ".")).resolve())


def build_dispatcher(store, *, adapter, runner, harness, pi, policy=None):
    """Register the capabilities available to this consumer of the durable queue."""
    resolver = resolver_from_env()
    quotas = QuotaStore(store, QuotaLimits.from_env())
    router = Router(policy=policy)
    if runner is not None and adapter is not None:
        boxes = [OdooReadToolBox(adapter, resolver=resolver)]
        knowledge = knowledge_toolbox(store)
        if knowledge is not None:
            boxes.append(knowledge)
        router.register(ToolLoopWorker("deepseek-investigator", {"assess"}, runner=runner,
                                      max_steps=4, tools=CompositeToolBox(boxes), quotas=quotas))
    elif harness is not None:
        router.register(DshWorker("dsh", {"assess"}, lambda prompt: harness.ask(prompt).answer))
    if pi is not None:
        router.register(PiWorker("pi", {"research"}, pi.ask))
    dispatcher = Dispatcher(store, router, resolver=resolver, quotas=quotas)
    if adapter is not None:
        PlanEffects(Odoo20BusinessService(adapter)).register(dispatcher)
    return dispatcher


def service_args(description: str, worker_id: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--tenant", default=os.environ.get("FORGEFLOW_CONTROL_TENANT_ID"))
    parser.add_argument("--worker-id", default=worker_id)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--max-effects", type=int, default=1)
    parser.add_argument("--interval", type=float, default=5.0)
    return parser.parse_args()


def serve(dispatcher: Dispatcher, args: argparse.Namespace, *, lease_seconds: int) -> int:
    if args.once:
        results = []
        for _ in range(max(1, args.max_effects)):
            result = dispatcher.tick(args.worker_id, tenant_id=args.tenant, lease_seconds=lease_seconds)
            if result is None:
                break
            results.append(result)
        ok = all(row.get("status") in {"completed", "needs_input"} for row in results)
        print(json.dumps({"ok": ok, "results": results}, ensure_ascii=False))
        return 0 if results and ok else 1

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    ticks = DispatcherLoop(dispatcher, args.worker_id, tenant_id=args.tenant,
                           interval_seconds=args.interval).run(stop)
    print(json.dumps({"ok": True, "ticks": ticks}))
    return 0
