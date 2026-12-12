"""Project a solved allocation into dry-run purchase and manufacturing operations."""

from __future__ import annotations

import copy
from collections import defaultdict
from decimal import Decimal

from forgeflow.recovery.change_set_facts import (
    LiveRecords,
    MappingProblem,
    SolvedMapping,
    canonical_hash,
    need,
    rid,
    target,
)


def _sales_flows(records, problem, solution):
    mo_origin_refs = defaultdict(set)
    so_flows = []
    for (ci, bi, ref), quantity in solution.sales_flows.items():
        if quantity:
            token = problem.candidates[ci]["target"]["token"]
            mo_origin_refs[token].add(ref)
            so_flows.append(
                {
                    "source_token": token,
                    "sales_order": records.so_refs[ref],
                    "quantity": quantity,
                    "product_code": records.code,
                    "plan_ref": problem.buckets[bi]["plan_ref"],
                    "available_day": problem.candidates[ci]["due"],
                }
            )
    for (pi, ref), quantity in solution.finished_flows.items():
        if quantity:
            po = problem.purchases[pi]
            so_flows.append(
                {
                    "source_token": problem.po_targets[po["plan_ref"]]["token"],
                    "sales_order": records.so_refs[ref],
                    "quantity": quantity,
                    "product_code": records.code,
                    "plan_ref": po["plan_ref"],
                    "available_day": po["planned_arrival_days"],
                }
            )
    for ref, alloc in problem.allocations.items():
        if alloc["stock_allocated"]:
            so_flows.append(
                {
                    "source_token": f"stock:{records.code}",
                    "sales_order": records.so_refs[ref],
                    "quantity": alloc["stock_allocated"],
                    "product_code": records.code,
                    "plan_ref": None,
                    "available_day": 0,
                }
            )
    return so_flows, mo_origin_refs


def _component_flows(problem, solution):
    component_flows, po_mo_origins = [], defaultdict(set)
    for (si, ci), quantity in solution.component_flows.items():
        if quantity:
            supply, cand = solution.supplies[si], problem.candidates[ci]
            component_flows.append(
                {
                    "source_token": supply["token"],
                    "manufacturing_token": cand["target"]["token"],
                    "quantity": quantity,
                    "product_code": supply["sku"],
                    "available_day": supply["day"],
                    "required_day": cand["start"],
                    "source_plan_ref": supply["plan_ref"],
                }
            )
            if supply["plan_ref"]:
                po_mo_origins[supply["plan_ref"]].add(cand["target"]["token"])
    return component_flows, po_mo_origins


class _Operations:
    """Bind each proposed operation to its source records and snapshot digest."""

    def __init__(self, records: LiveRecords, snapshot_sha256: str):
        self.records = records
        self.snapshot_sha256 = snapshot_sha256
        self.items = []
        self.sale_targets = {
            row["name"]: target("sale.order", row) for row in records.sales_orders.values()
        }
        self.manufacturing_targets = {
            name: target("mrp.production", row) for name, row in records.old_mos.items()
        }

    def origins(self, text):
        result = []
        for name in sorted(set(x.strip() for x in text.split(",") if x.strip())):
            need(
                name in self.sale_targets or name in self.manufacturing_targets,
                "Unknown existing origin token",
            )
            result.append(
                copy.deepcopy(self.sale_targets.get(name) or self.manufacturing_targets[name])
            )
        return sorted(result, key=lambda x: x["token"])

    def normalized_mo(self, old, raw):
        work = [
            w
            for w in self.records.models["mrp.workorder"]
            if rid(w["production_id"]) == raw["id"] and w["state"] not in ("done", "cancel")
        ]
        need(len(work) == 1, "One live WO required")
        return {
            "product_id": rid(raw["product_id"]),
            "product_code": self.records.code,
            "bom_id": rid(raw["bom_id"]),
            "company_id": rid(raw["company_id"]),
            "product_uom_id": rid(raw["product_uom_id"]),
            "quantity": old["quantity"],
            "workcenter_id": rid(work[0]["workcenter_id"]),
            "workcenter_code": old["workcenter_code"],
            "start_day": old["start_days"],
            "due_day": old["deadline_days"],
            "date_start": raw["date_start"],
            "date_deadline": raw["date_deadline"],
            "origin_refs": self.origins(raw["origin"]),
            "workorder_id": work[0]["id"],
        }

    def normalized_po(self, old, raw):
        lines = [
            x
            for x in self.records.models["purchase.order.line"]
            if rid(x["order_id"]) == raw["id"] and not x["display_type"]
        ]
        need(len(lines) == 1, "One live PO line required")
        line = lines[0]
        return {
            "partner_id": rid(raw["partner_id"]),
            "vendor_ref": old["vendor_ref"],
            "product_id": rid(line["product_id"]),
            "company_id": rid(raw["company_id"]),
            "currency_id": rid(raw["currency_id"]),
            "product_uom_id": rid(line["product_uom_id"]),
            # Collector does not include PO-line name. Null means preserve,
            # never assert a product name is the observed existing value.
            "line_name": None,
            "product_code": old["product_code"],
            "offer_key": old["offer_key"],
            "quantity": old["quantity"],
            "unit_price": old["price_unit"],
            "arrival_day": old["planned_arrival_days"],
            "date_planned": line["date_planned"],
            "line_id": line["id"],
            "supply_role": old["supply_role"],
            "origin_refs": self.origins(raw["origin"]),
        }

    def add(self, kind, dest, before, after, raw, raw_children, plan_rows):
        if before is None:
            action = "create"
        elif after is None:
            action = "cancel"
        else:
            compare_after = {
                k: v for k, v in after.items() if k not in ("workorder_plan", "public_standard")
            }
            action = "keep" if before == compare_after else "update"
        pre = {
            "scope_snapshot_sha256": self.snapshot_sha256,
            "all_scope_records_unchanged": True,
            "unreceived_unproduced_undelivered": True,
            "source_records": copy.deepcopy({"parent": raw, "children": raw_children})
            if raw
            else None,
            "create_name_must_be_journaled_before_send": action == "create",
        }
        item = {
            "operation_id": f"op:{dest['token']}",
            "kind": kind,
            "action": action,
            "target": dest,
            "before": before,
            "after": after,
            "preconditions": pre,
            "depends_on": [],
            "plan_allocations": plan_rows,
        }
        self.items.append(item)
        return item

    def manufacturing(self, problem, solution, mo_origin_refs):
        records = self.records
        mo_docs = []
        preflight = []
        active_old_names = set()
        boms = [
            b
            for b in records.models["mrp.bom"]
            if b["active"]
            and b["type"] == "normal"
            and (
                rid(b["product_id"]) == records.products[records.code]["id"]
                or (
                    not rid(b["product_id"])
                    and rid(b["product_tmpl_id"])
                    == rid(records.products[records.code]["product_tmpl_id"])
                )
            )
        ]
        need(len(boms) == 1, "Exactly one target BoM must be identified from live records")
        bom = boms[0]
        for ci, cand in enumerate(problem.candidates):
            qty = solution.quantities[ci]
            if not qty:
                continue
            old, dest = cand["old"], cand["target"]
            raw = records.old_mos[old["ref"]] if old else None
            before = self.normalized_mo(old, raw) if old else None
            if old:
                active_old_names.add(old["ref"])
            after = _manufacturing_after(
                records, problem, cand, qty, raw, before, bom, mo_origin_refs[dest["token"]]
            )
            plan_rows = [
                {"plan_ref": problem.buckets[bi]["plan_ref"], "quantity": v}
                for (c, bi), v in solution.bucket_quantities.items()
                if c == ci and v
            ]
            children = [
                w
                for w in records.models["mrp.workorder"]
                if raw and rid(w["production_id"]) == raw["id"]
            ]
            item = self.add("manufacturing_order", dest, before, after, raw, children, plan_rows)
            item["needs_workorder_schedule_preflight"] = True
            preflight.append(
                {
                    "operation_id": item["operation_id"],
                    "model": "mrp.workorder",
                    "id": before["workorder_id"] if before else None,
                    "parent_token": dest["token"],
                    "fields": [
                        "state",
                        "workcenter_id",
                        "production_id",
                        "duration_expected",
                        "date_start",
                        "date_finished",
                    ],
                    "policy": "read then bind before; normalize public schedule if different; read back after",
                }
            )
            mo_docs.append({"target": dest, **after})
        for old in records.live_mos:
            if old["ref"] in active_old_names:
                continue
            raw = records.old_mos[old["ref"]]
            self.add(
                "manufacturing_order",
                target("mrp.production", raw),
                self.normalized_mo(old, raw),
                None,
                raw,
                [
                    w
                    for w in records.models["mrp.workorder"]
                    if rid(w["production_id"]) == raw["id"]
                ],
                [],
            )
        return mo_docs, preflight

    def purchases(self, problem, solution, po_mo_origins, ref_map):
        records = self.records
        po_docs = []
        by_token = {c["target"]["token"]: c["target"] for c in problem.candidates}
        retained_po_names = set()
        for po in problem.purchases:
            dest = problem.po_targets[po["plan_ref"]]
            old = problem.retained_purchases[po["plan_ref"]] if dest["id"] else None
            raw = records.old_pos[old["ref"]] if old else None
            before = self.normalized_po(old, raw) if old else None
            if old:
                retained_po_names.add(old["ref"])
            if po["supply_role"] == "component":
                origin_refs = [by_token[t] for t in sorted(po_mo_origins[po["plan_ref"]])]
            else:
                origin_refs = [
                    records.so_refs[ref]
                    for (pi, ref), v in solution.finished_flows.items()
                    if problem.purchases[pi]["plan_ref"] == po["plan_ref"] and v
                ]
            after = _purchase_after(records, po, before, origin_refs)
            children = [
                line
                for line in records.models["purchase.order.line"]
                if raw and rid(line["order_id"]) == raw["id"]
            ]
            item = self.add(
                "purchase_order",
                dest,
                before,
                after,
                raw,
                children,
                [{"plan_ref": po["plan_ref"], "quantity": po["quantity"]}],
            )
            item["depends_on"] = [
                f"op:{ref['token']}"
                for ref in after["origin_refs"]
                if ref["model"] == "mrp.production"
            ]
            po_docs.append({"target": dest, **after})
            ref_map[po["plan_ref"]].append({"token": dest["token"], "quantity": po["quantity"]})
        for old in records.live_pos:
            if old["ref"] not in retained_po_names:
                raw = records.old_pos[old["ref"]]
                self.add(
                    "purchase_order",
                    target("purchase.order", raw),
                    self.normalized_po(old, raw),
                    None,
                    raw,
                    [
                        line
                        for line in records.models["purchase.order.line"]
                        if rid(line["order_id"]) == raw["id"]
                    ],
                    [],
                )
        return po_docs


def _manufacturing_after(records, problem, candidate, quantity, raw, before, bom, origin_refs):
    std = problem.choices[candidate["wc"]]
    return {
        "product_id": records.products[records.code]["id"],
        "product_code": records.code,
        "bom_id": rid(raw["bom_id"]) if raw else bom["id"],
        "company_id": records.company_id,
        "product_uom_id": rid(records.products[records.code]["uom_id"]),
        "quantity": quantity,
        "workcenter_id": records.centers[candidate["wc"]]["id"],
        "workcenter_code": candidate["wc"],
        "start_day": candidate["start"],
        "due_day": candidate["due"],
        "date_start": before["date_start"] if before else records.timestamp(candidate["start"]),
        "date_deadline": before["date_deadline"] if before else records.timestamp(candidate["due"]),
        "origin_refs": sorted([records.so_refs[r] for r in origin_refs], key=lambda x: x["token"]),
        "workorder_id": before["workorder_id"] if before else None,
        "public_standard": {
            "time_per_unit_minutes": std["time_per_unit_minutes"],
            "unit_cost": std["unit_cost_dollars"],
            "lead_days": std["lead_time_days"],
        },
        "workorder_plan": {
            "existing_id": before["workorder_id"] if before else None,
            "duration_expected_minutes": float(
                Decimal(str(std["time_per_unit_minutes"])) * quantity
            ),
            "start_day": candidate["start"],
            "due_day": candidate["due"],
            "date_start": before["date_start"] if before else records.timestamp(candidate["start"]),
            "date_finished": before["date_deadline"]
            if before
            else records.timestamp(candidate["due"]),
        },
    }


def _purchase_after(records, po, before, origin_refs):
    return {
        "partner_id": records.partners[po["vendor_ref"]]["id"],
        "vendor_ref": po["vendor_ref"],
        "company_id": records.company_id,
        "currency_id": records.currency_id,
        "product_uom_id": rid(records.products[po["product_code"]]["uom_id"]),
        "line_name": None if before else records.products[po["product_code"]]["name"],
        "product_id": records.products[po["product_code"]]["id"],
        "product_code": po["product_code"],
        "offer_key": po["offer_key"],
        "quantity": po["quantity"],
        "unit_price": po["unit_cost"],
        "arrival_day": po["planned_arrival_days"],
        "date_planned": before["date_planned"]
        if before and before["arrival_day"] == po["planned_arrival_days"]
        else records.timestamp(po["planned_arrival_days"]),
        "line_id": before["line_id"] if before else None,
        "supply_role": po["supply_role"],
        "origin_refs": sorted(origin_refs, key=lambda x: x["token"]),
    }


def _projected_state(problem, solution, mo_docs, po_docs, so_flows, component_flows):
    return {
        "manufacturing_orders": mo_docs,
        "purchase_orders": po_docs,
        "sales_order_flows": so_flows,
        "component_flows": component_flows,
        "stock_used": problem.stock_used,
        "stock_remaining_unallocated": {
            sku: problem.stock[sku] - problem.stock_used[sku] for sku in problem.stock
        },
        "unused_purchase_units": solution.unused_by_token,
        "optimization": solution.objectives,
        "totals": {
            "manufactured_quantity": sum(x["quantity"] for x in mo_docs),
            "retained_manufactured_quantity": sum(
                x["quantity"] for x in mo_docs if x["target"]["id"]
            ),
            "new_manufactured_quantity": sum(
                x["quantity"] for x in mo_docs if not x["target"]["id"]
            ),
            "purchase_order_count": len(po_docs),
            "public_assembly_cost": float(
                sum(
                    Decimal(str(x["public_standard"]["unit_cost"])) * x["quantity"] for x in mo_docs
                )
            ),
            "purchase_spend": float(
                sum(Decimal(str(x["unit_price"])) * x["quantity"] for x in po_docs)
            ),
            "unused_purchase_units": sum(solution.unused_by_token.values()),
        },
    }


def project_operations(
    records: LiveRecords,
    problem: MappingProblem,
    solution: SolvedMapping,
    request,
    snapshot,
    blueprint,
    fresh_plan,
):
    """Build the proposed dry-run document using only records and integer allocations."""
    so_flows, mo_origin_refs = _sales_flows(records, problem, solution)
    component_flows, po_mo_origins = _component_flows(problem, solution)
    ref_map = defaultdict(list)
    for (ci, bi), quantity in solution.bucket_quantities.items():
        if quantity:
            ref_map[problem.buckets[bi]["plan_ref"]].append(
                {"token": problem.candidates[ci]["target"]["token"], "quantity": quantity}
            )
    bindings = {
        name: canonical_hash(value)
        for name, value in (
            ("request", request),
            ("snapshot", snapshot),
            ("blueprint", blueprint),
            ("plan", fresh_plan),
        )
    }
    operations = _Operations(records, bindings["snapshot"])
    mo_docs, preflight = operations.manufacturing(problem, solution, mo_origin_refs)
    po_docs = operations.purchases(problem, solution, po_mo_origins, ref_map)
    return {
        "schema_version": 1,
        "semantics": "target_state_to_change_set",
        "dry_run": True,
        "execution_ready": False,
        "source_sha256": bindings,
        "scope": {
            "company_id": records.company_id,
            "target_product_id": records.products[records.code]["id"],
            "target_product_code": records.code,
            "sales_order_ids": sorted(request["sales_order_ids"]),
            "anchor_date": request["anchor_date"],
        },
        "operations": sorted(operations.items, key=lambda o: o["operation_id"]),
        "plan_ref_map": dict(ref_map),
        "projected_state": _projected_state(
            problem, solution, mo_docs, po_docs, so_flows, component_flows
        ),
        "required_preflight_reads": preflight,
        "limitations": [
            "Single target SKU and one-level BoM only; legal minimum-order surplus is recorded as unused supply, never consumed by an MO.",
            "Existing MO WC/dates fixed; retained quantity may reduce and a target bucket may split. This is a bounded lexicographic mapping, not globally minimal arbitrary ERP edits.",
            "Component allocations are recomputed from live public facts; target PO quantities/prices/dates and target MO WC/quantities/deadline bounds are preserved.",
            "WO schedule/duration was not in collector snapshot; executor must bind current WO fields before independent schedule_workorder operation.",
            "New record names must be deterministically allocated and journaled by executor before send; this prototype does not assign ERP names.",
            "No ERP writes, final readback, original verifier or benchmark success is performed here.",
            "Projection checks aggregate spend/margin and each original SO budget cap, not per-customer cost attribution or every external task rule.",
        ],
    }
