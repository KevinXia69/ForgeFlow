"""Subscription-driven source service; one process can own a tenant's polling."""
from __future__ import annotations

from datetime import UTC, datetime

from .heartbeat import beat
from .identity import TenantContext
from .source_runner import SourceRunner
from .store import ControlStore


class SourceService(SourceRunner):
    def __init__(self, store: ControlStore, adapter, ctx: TenantContext,
                 *, tick_seconds: float = 5.0, outbox=None) -> None:
        if tick_seconds <= 0:
            raise ValueError("invalid_source_tick")
        super().__init__(store, adapter, ctx)
        self.tick_seconds = float(tick_seconds)
        # Optional transactional-outbox drain; kept separate so a slow outbox
        # never delays scanning a subscription.
        self.outbox = outbox

    def tick(self, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(UTC)
        beat(self.store, service_id=f"source:{self.ctx.tenant_id}",
             tenant_id=self.ctx.tenant_id, kind="source")
        results = self.scan_once(due_at=now)
        if self.outbox is not None:
            results.append({"source_type": "odoo20.outbox", **self.outbox.tick()})
        return results

    def run(self, stop_event) -> int:
        ticks = 0
        while not stop_event.is_set():
            self.tick()
            ticks += 1
            stop_event.wait(self.tick_seconds)
        return ticks
