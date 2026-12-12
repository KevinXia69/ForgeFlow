"""Run enabled source subscriptions once against the allowlisted Odoo adapter."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from .engine import ControlEngine, TriggerConflict
from .identity import TenantContext
from .sources import SourceScanner
from .store import ControlStore
from .subscriptions import list_subscriptions

logger = logging.getLogger(__name__)


class SourceRunner:
    def __init__(self, store: ControlStore, adapter, ctx: TenantContext) -> None:
        self.store = store
        self.adapter = adapter
        self.ctx = ctx
        self.engine = ControlEngine(store)

    def scan_once(self, *, due_at: datetime | None = None) -> list[dict]:
        results = []
        for subscription in list_subscriptions(self.store, self.ctx.tenant_id):
            if not subscription["enabled"]:
                continue
            last = subscription.get("last_scan_at")
            if due_at and last and last + timedelta(seconds=subscription["interval_seconds"]) > due_at:
                continue
            if subscription["source_type"] != "odoo20.purchase_order":
                continue
            config = subscription.get("config") or {}
            source = SourceScanner(self.adapter, self.store,
                                   policy=str(config.get("policy", "observe")),
                                   tenant_id=self.ctx.tenant_id)
            tickets = 0
            errors = []
            for event in source.iter_events(subscription["source_type"],
                                            horizon_days=int(config.get("horizon_days", 30))):
                try:
                    tickets += len(source.admit(self.engine, self.ctx, [event], new_only=True))
                except (ValueError, TriggerConflict) as error:
                    if str(error) not in {"legacy_cancellation_ambiguous",
                                          "legacy_cancellation_ticket_conflict"}:
                        raise
                    # The pending event has no receipt and will be retried next scan.
                    errors.append({"object_ref": event.object_ref, "error": str(error)})
                    logger.warning("Pending purchase event %s in tenant %s: %s",
                                   event.object_ref, self.ctx.tenant_id, error)
            with self.store.transaction() as cursor:
                cursor.execute(
                    "UPDATE control_source_subscriptions SET last_scan_at=now() "
                    "WHERE tenant_id=%s AND id=%s",
                    (self.ctx.tenant_id, subscription["id"]))
            results.append({"source_type": subscription["source_type"],
                            "events": source.last_report.events, "tickets": tickets,
                            **({"errors": errors} if errors else {})})
        return results
