#!/usr/bin/env python3
"""Run source, dispatcher and watchdog loops under one local supervisor."""
from __future__ import annotations

import json
import os
import signal
import time
from contextlib import ExitStack, closing

from forgeflow.api.dsh_harness import DshHarness
from forgeflow.integrations.odoo20 import (
    Odoo20Adapter,
    Odoo20Config,
)
from forgeflow.superagent import (
    ControlStore,
    DispatcherLoop,
    EffectWatchdog,
    HttpModelRunner,
    ModelRouterPolicy,
    OutboxConsumer,
    PiDockerRunner,
    Role,
    SourceService,
    Supervisor,
    TenantContext,
    WatchdogLoop,
    ensure_subscription,
)
from forgeflow.superagent.dispatcher_cli import build_dispatcher


def _serve_until_signal(supervisor: Supervisor, *, poll_seconds: float = 0.2) -> None:
    """Keep signal handlers free of locks and join service threads normally."""
    stopping = False

    def request_stop(_number, _frame):
        nonlocal stopping
        stopping = True

    previous = {number: signal.signal(number, request_stop)
                for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        supervisor.start()
        while not stopping and not supervisor._stop.is_set():
            time.sleep(poll_seconds)
    finally:
        try:
            supervisor.stop()
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)


def _source_context(store, tenant: str, principal: str, *, seed_tenant_on_start: bool):
    if seed_tenant_on_start:
        store.seed_tenant(tenant, "Supervisor", 1,
                          ((principal, "Source Service", "planner"),))
    row = store.connection.execute(
        "SELECT t.policy_version,p.role FROM control_tenants t "
        "JOIN control_principals p ON p.tenant_id=t.id WHERE t.id=%s AND p.id=%s",
        (tenant, principal)).fetchone()
    store.connection.commit()
    if row is None or row["role"] != "planner":
        raise RuntimeError("source_principal_membership_unavailable")
    return TenantContext(tenant, principal, frozenset({Role.PLANNER}), int(row["policy_version"]))


def main(*, admission_wrapper=None, seed_tenant_on_start: bool = True) -> int:
    required = ("FORGEFLOW_ODOO20_URL", "FORGEFLOW_ODOO20_DB", "FORGEFLOW_ODOO20_LOGIN",
                "FORGEFLOW_ODOO20_PASSWORD", "FORGEFLOW_CONTROL_DATABASE_URL")
    if not all(os.environ.get(key) for key in required):
        print(json.dumps({"ok": False, "error": "credentials_required"}))
        return 2
    harness = DshHarness.from_env()
    harness_ready = harness is not None and harness.configured()
    runner = HttpModelRunner.from_env()
    if runner is None and not harness_ready:
        print(json.dumps({"ok": False, "error": "worker_not_configured"}))
        return 2
    tenant = os.environ.get("FORGEFLOW_CONTROL_TENANT_ID", "forgeflow-project")
    principal = os.environ.get("FORGEFLOW_SOURCE_PRINCIPAL", "source-service")
    database = os.environ["FORGEFLOW_CONTROL_DATABASE_URL"]
    with ExitStack() as stack:
        source_store = stack.enter_context(closing(ControlStore(database)))
        source_store.migrate()
        ctx = _source_context(source_store, tenant, principal,
                              seed_tenant_on_start=seed_tenant_on_start)
        # Create-only: a restart must not re-enable a source an operator
        # disabled or reset the interval they chose.
        ensure_subscription(source_store, tenant_id=tenant,
                            source_type="odoo20.purchase_order",
                            interval_seconds=60)
        dispatcher_store = stack.enter_context(closing(ControlStore(database)))
        watchdog_store = stack.enter_context(closing(ControlStore(database)))
        outbox_store = stack.enter_context(closing(ControlStore(database)))
        adapter = Odoo20Adapter(Odoo20Config(
            os.environ["FORGEFLOW_ODOO20_URL"], os.environ["FORGEFLOW_ODOO20_DB"],
            os.environ["FORGEFLOW_ODOO20_LOGIN"], os.environ["FORGEFLOW_ODOO20_PASSWORD"]))
        try:
            pi = PiDockerRunner.from_env()
        except ValueError:
            pi = None
        dispatcher = build_dispatcher(
            dispatcher_store, adapter=adapter, runner=runner, harness=harness, pi=pi,
            policy=ModelRouterPolicy(runner) if runner is not None else None)
        supervisor = Supervisor()
        wrap = admission_wrapper or (lambda _name, runnable: runnable)
        supervisor.register("source", wrap("source", SourceService(source_store, adapter, ctx)))
        supervisor.register("dispatcher", DispatcherLoop(
            dispatcher, "dispatcher-supervised", tenant_id=tenant, interval_seconds=2))
        supervisor.register("watchdog", WatchdogLoop(EffectWatchdog(watchdog_store),
                                                      interval_seconds=5))
        supervisor.register("outbox", wrap("outbox", OutboxConsumer(
            outbox_store, adapter, ctx, tick_seconds=5)))
        _serve_until_signal(supervisor)
        print(json.dumps({"ok": True, "status": supervisor.status()}, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
