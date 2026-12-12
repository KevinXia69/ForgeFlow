"""Subscription scheduling for the source service, now driven by real exceptions."""
from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from forgeflow.superagent import (
    ControlEngine,
    ControlStore,
    OdooPurchaseSource,
    Role,
    SourceRunner,
    SourceService,
    SourceStateStore,
    TenantContext,
    upsert_subscription,
)
from forgeflow.superagent.sources import admit_events, admit_purchase_cancellation

DATABASE_URL = os.environ.get("FORGEFLOW_CONTROL_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="FORGEFLOW_CONTROL_DATABASE_URL not set")


class FakeAdapter:
    """One open purchase order that the test cancels to create a real exception."""

    def __init__(self) -> None:
        due_date = datetime.now(UTC) + timedelta(days=30)
        self.orders = [{"id": 7, "name": "P00007", "state": "purchase",
                        "date_planned": due_date.strftime("%Y-%m-%d %H:%M:%S"),
                        "partner_id": [3, "Supplier"], "company_id": [1, "C"]}]

    def search_read(self, model, domain, fields, limit=100, order=None, offset=0):
        if model == "purchase.order.line":
            return [{"product_qty": 10.0, "qty_received": 0.0}]
        return [dict(row) for row in self.orders][offset:offset + limit]


def _store(tenant: str) -> ControlStore:
    store = ControlStore(DATABASE_URL)
    store.migrate()
    store.seed_tenant(tenant, "Service", 1, (("planner-a", "Planner", "planner"),))
    return store


def _drop(store: ControlStore, tenant: str) -> None:
    with store.connection.transaction():
        store.connection.execute("DELETE FROM control_tenants WHERE id=%s", (tenant,))
    store.close()


@pytest.mark.parametrize("first", ["manual", "source", "concurrent"])
def test_manual_and_source_share_one_cancellation_across_completion_and_reopening(first):
    tenant = f"purchase-intake-{uuid.uuid4().hex}"
    store = _store(tenant)
    ctx = TenantContext(tenant, "planner-a", frozenset({Role.PLANNER}), 1)
    adapter = FakeAdapter()
    order = adapter.orders[0]
    source = OdooPurchaseSource(adapter, state_store=SourceStateStore(store, tenant))
    try:
        source.scan()
        order["state"] = "cancel"
        event, = source.scan()
        barrier = Barrier(2)

        def admit(channel, together=False):
            connection = ControlStore(DATABASE_URL)
            try:
                engine = ControlEngine(connection)
                if together:
                    barrier.wait(timeout=10)
                if channel == "manual":
                    return admit_purchase_cancellation(
                        engine, ctx, order=order, reason="Supplier withdrew the offer").ticket_id
                return admit_events(engine, ctx, [event])[0]
            finally:
                connection.close()

        if first == "concurrent":
            with ThreadPoolExecutor(max_workers=2) as pool:
                pair = list(pool.map(lambda channel: admit(channel, True), ("manual", "source")))
        else:
            pair = [admit(first), admit("source" if first == "manual" else "manual")]
        assert pair[0] == pair[1]
        with store.transaction() as cur:
            receipts = cur.execute(
                "SELECT count(*) AS n FROM control_trigger_admissions WHERE ticket_id=%s",
                (pair[0],)).fetchone()
            assert receipts["n"] == 2
            count = cur.execute("SELECT count(*) AS n FROM control_effects WHERE ticket_id=%s",
                                (pair[0],)).fetchone()["n"]
            assert count in ({0, 1} if first == "concurrent" else {int(first == "source")})
        engine = ControlEngine(store)
        engine.cancel_ticket(ctx, ticket_id=pair[0])
        replay = admit_purchase_cancellation(
            engine, ctx, order=order, reason="Confirmed by a second channel")
        assert replay.ticket_id == pair[0] and replay.attached
        assert engine.get_ticket(ctx, pair[0])["state"] == "cancelled"

        order["state"] = "purchase"
        source.scan()
        manual = admit_purchase_cancellation(engine, ctx, order=order, reason="New supplier notice")
        assert manual.ticket_id != pair[0]
        order["state"] = "cancel"
        events = source.scan()
        recancel = next(e for e in events if e.external_event_id != event.external_event_id)
        assert recancel.facts["cycle"] == 2
        assert source.admit(engine, ctx, [recancel]) == [manual.ticket_id]

        other = dict(order, company_id=[2, "Other company"])
        separate = admit_purchase_cancellation(engine, ctx, order=other, reason="Another company")
        assert separate.ticket_id not in {*pair, manual.ticket_id}
    finally:
        _drop(store, tenant)


def test_source_service_scans_only_when_due_and_reports_no_false_exception() -> None:
    tenant = f"source-service-{uuid.uuid4().hex}"
    store = _store(tenant)
    try:
        ctx = TenantContext(tenant, "planner-a", frozenset({Role.PLANNER}), 1)
        upsert_subscription(store, tenant_id=tenant,
                            source_type="odoo20.purchase_order", interval_seconds=60)
        adapter = FakeAdapter()
        service = SourceService(store, adapter, ctx)
        # A normal open order is not an exception, so it creates no work at all.
        first = service.tick()
        assert first[0]["events"] == 0 and first[0]["tickets"] == 0
        assert service.tick() == []  # not due yet
        later = datetime.now(UTC) + timedelta(seconds=61)
        assert service.tick(now=later)[0]["tickets"] == 0
        # Cancelling the commitment is a real exception.
        adapter.orders[0]["state"] = "cancel"
        fourth = service.tick(now=later + timedelta(seconds=61))
        assert fourth[0]["events"] == 1 and fourth[0]["tickets"] == 1
        # A normal source exception does not create a human "please confirm" task.
        assert store.connection.execute(
            "SELECT count(*) AS count FROM control_attentions WHERE tenant_id=%s",
            (tenant,)).fetchone()["count"] == 0
    finally:
        _drop(store, tenant)


def test_ambiguous_legacy_cancellation_stays_pending_while_other_orders_run(monkeypatch):
    from forgeflow.superagent import tasks

    tenant = f"source-legacy-{uuid.uuid4().hex}"
    store = _store(tenant)
    try:
        ctx = TenantContext(tenant, "planner-a", frozenset({Role.PLANNER}), 1)
        upsert_subscription(store, tenant_id=tenant, source_type="odoo20.purchase_order")
        adapter = FakeAdapter()
        adapter.orders.append(dict(adapter.orders[0], id=8))
        runner = SourceRunner(store, adapter, ctx)
        runner.scan_once()
        for order in adapter.orders:
            order["state"] = "cancel"

        def lookup(*args, order_id, **kwargs):
            if order_id == 7:
                raise ValueError("legacy_cancellation_ambiguous")

        with monkeypatch.context() as patch:
            patch.setattr(tasks, "legacy_cancellation_ticket", lookup)
            result, = runner.scan_once()
        assert result["tickets"] == 1 and result["errors"] == [
            {"object_ref": "purchase.order:7", "error": "legacy_cancellation_ambiguous"}]
        result, = runner.scan_once()
        assert result["tickets"] == 1 and result["events"] == 1
        result, = runner.scan_once()
        assert result["tickets"] == 0 and result["events"] == 0
    finally:
        _drop(store, tenant)


def test_auto_investigate_policy_queues_a_worker_effect() -> None:
    tenant = f"source-policy-{uuid.uuid4().hex}"
    store = _store(tenant)
    try:
        ctx = TenantContext(tenant, "planner-a", frozenset({Role.PLANNER}), 1)
        upsert_subscription(store, tenant_id=tenant,
                            source_type="odoo20.purchase_order", interval_seconds=60,
                            config={"policy": "auto_investigate"})
        adapter = FakeAdapter()
        service = SourceService(store, adapter, ctx)
        service.tick()  # baseline
        adapter.orders[0]["state"] = "cancel"
        later = datetime.now(UTC) + timedelta(seconds=61)
        result = service.tick(now=later)
        assert result[0]["tickets"] == 1
        pending = store.connection.execute(
            "SELECT kind FROM control_effects WHERE tenant_id=%s AND state='pending'",
            (tenant,)).fetchall()
        assert [row["kind"] for row in pending] == ["launch_worker"]
    finally:
        _drop(store, tenant)


def test_observe_policy_records_work_without_a_worker() -> None:
    tenant = f"source-observe-{uuid.uuid4().hex}"
    store = _store(tenant)
    try:
        ctx = TenantContext(tenant, "planner-a", frozenset({Role.PLANNER}), 1)
        upsert_subscription(store, tenant_id=tenant,
                            source_type="odoo20.purchase_order", interval_seconds=60,
                            config={"policy": "observe"})
        adapter = FakeAdapter()
        service = SourceService(store, adapter, ctx)
        service.tick()
        adapter.orders[0]["state"] = "cancel"
        later = datetime.now(UTC) + timedelta(seconds=61)
        assert service.tick(now=later)[0]["tickets"] == 1
        assert store.connection.execute(
            "SELECT count(*) AS count FROM control_effects WHERE tenant_id=%s",
            (tenant,)).fetchone()["count"] == 0
        assert ControlEngine(store).claim_effect("w", tenant_id=tenant) is None
        ticket = store.connection.execute(
            "SELECT state FROM control_tickets WHERE tenant_id=%s", (tenant,)).fetchone()
        assert ticket["state"] == "waiting_event"
    finally:
        _drop(store, tenant)


@pytest.mark.parametrize("commit_before_crash", [False, True])
def test_restart_delivers_detected_cancellation_once_even_if_order_leaves_scope(
        monkeypatch, commit_before_crash) -> None:
    tenant = f"source-restart-{uuid.uuid4().hex}"
    store = _store(tenant)
    try:
        ctx = TenantContext(tenant, "planner-a", frozenset({Role.PLANNER}), 1)
        upsert_subscription(store, tenant_id=tenant, source_type="odoo20.purchase_order",
                            interval_seconds=60, config={"policy": "auto_investigate"})
        adapter = FakeAdapter()
        service = SourceService(store, adapter, ctx)
        service.tick()
        adapter.orders[0]["state"] = "cancel"
        admit = service.engine.admit_trigger

        def interrupt(*args, **kwargs):
            if commit_before_crash:
                admit(*args, **kwargs)
            raise RuntimeError("interrupted")

        monkeypatch.setattr(service.engine, "admit_trigger", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            service.tick(now=datetime.now(UTC) + timedelta(minutes=2))
        adapter.orders.clear()
        # Resume via the workbench entry point, using a fresh DB connection.
        store.close()
        store = ControlStore(DATABASE_URL)
        runner = SourceRunner(store, adapter, ctx)
        result = runner.scan_once()[0]
        assert result["tickets"] == (0 if commit_before_crash else 1)
        assert runner.scan_once()[0]["events"] == 0
        for table in ("control_triggers", "control_tickets", "control_effects"):
            assert store.connection.execute(
                f"SELECT count(*) AS n FROM {table} WHERE tenant_id=%s", (tenant,)
            ).fetchone()["n"] == 1
        payload = store.connection.execute(
            "SELECT payload FROM control_effects WHERE tenant_id=%s", (tenant,)).fetchone()["payload"]
        assert payload["input"]["facts"]["previous"]["state"] == "purchase"
        assert payload["input"]["facts"]["current"]["state"] == "cancel"
    finally:
        _drop(store, tenant)


def test_replay_preserves_observe_policy_and_waits_while_off(monkeypatch) -> None:
    tenant = f"source-observe-replay-{uuid.uuid4().hex}"
    store = _store(tenant)
    try:
        ctx = TenantContext(tenant, "planner-a", frozenset({Role.PLANNER}), 1)

        def policy(value):
            upsert_subscription(store, tenant_id=tenant, source_type="odoo20.purchase_order",
                                interval_seconds=60, config={"policy": value})

        policy("observe")
        adapter = FakeAdapter()
        runner = SourceRunner(store, adapter, ctx)
        runner.scan_once()
        adapter.orders[0]["state"] = "cancel"
        with monkeypatch.context() as patch:
            def interrupted(*args, **kwargs):
                raise RuntimeError("interrupted")

            patch.setattr(runner.engine, "admit_trigger", interrupted)
            with pytest.raises(RuntimeError, match="interrupted"):
                runner.scan_once()
        policy("off")
        assert runner.scan_once()[0]["tickets"] == 0
        policy("auto_investigate")
        assert runner.scan_once()[0]["tickets"] == 1
        assert store.connection.execute(
            "SELECT state FROM control_tickets WHERE tenant_id=%s", (tenant,)).fetchone()[
                "state"] == "waiting_event"
        assert store.connection.execute(
            "SELECT count(*) AS n FROM control_effects WHERE tenant_id=%s", (tenant,)
        ).fetchone()["n"] == 0
    finally:
        _drop(store, tenant)


def test_two_pollers_resume_the_same_interrupted_page(monkeypatch) -> None:
    tenant = f"source-page-{uuid.uuid4().hex}"
    store = _store(tenant)
    try:
        ctx = TenantContext(tenant, "planner-a", frozenset({Role.PLANNER}), 1)
        upsert_subscription(store, tenant_id=tenant, source_type="odoo20.purchase_order",
                            interval_seconds=60, config={"policy": "auto_investigate"})
        adapter = FakeAdapter()
        adapter.orders.append(dict(adapter.orders[0], id=8))
        source = OdooPurchaseSource(adapter, page_size=1, state_store=SourceStateStore(store, tenant))
        source.scan()
        adapter.orders[0]["state"] = "cancel"
        page = source._page

        def broken_page(offset, horizon):
            if offset == 1:
                raise ConnectionError("lost next ERP page")
            return page(offset, horizon)

        monkeypatch.setattr(source, "_page", broken_page)
        with pytest.raises(ConnectionError, match="next ERP page"):
            source.scan()
        adapter.orders.clear()
        barrier = Barrier(2)

        def resume():
            connection = ControlStore(DATABASE_URL)
            try:
                runner = SourceRunner(connection, adapter, ctx)
                admit = runner.engine.admit_trigger

                def admit_together(*args, **kwargs):
                    barrier.wait(timeout=10)
                    return admit(*args, **kwargs)

                runner.engine.admit_trigger = admit_together
                return runner.scan_once()[0]["tickets"]
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            retries = [pool.submit(resume) for _ in range(2)]
            assert sorted(retry.result() for retry in retries) == [0, 1]
        assert store.connection.execute(
            "SELECT count(*) AS n FROM control_effects WHERE tenant_id=%s", (tenant,)
        ).fetchone()["n"] == 1
    finally:
        _drop(store, tenant)
