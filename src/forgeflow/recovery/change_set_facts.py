"""Bound plan and live ERP records used by recovery allocation and projection."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from forgeflow.planning.objectives import objective_matches
from forgeflow.recovery.product_constraints import constrained_blueprint

CHANGE_SET_REASONS = frozenset(
    {
        "unsupported_recovery_scope",
        "additional_purchase_cancellation_unsupported",
        "change_set_binding_mismatch",
        "change_set_supply_quantity_mismatch",
        "change_set_existing_offer_ambiguous",
        "change_set_mapping_unproven",
        "change_set_origin_capacity_mismatch",
    }
)


class ChangeSetError(ValueError):
    """Keep diagnostic prose private; expose only an explicitly assigned fixed code."""

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code if isinstance(code, str) and code in CHANGE_SET_REASONS else None


def need(condition, message, *, code=None):
    if not condition:
        raise ChangeSetError(message, code=code)


def integer(value, label, minimum=0):
    need(
        type(value) in (int, float) and value >= minimum and value == int(value),
        f"{label}: nonnegative integer required",
    )
    return int(value)


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def rid(value):
    return value[0] if isinstance(value, list) else value


def offer_key(row):
    return (
        f"{row['ref']}|{row['product_code']}|{row['min_qty']}|"
        f"{round(row['price_dollars'], 2)}|{row['lead_time']}"
    )


def target(model, row=None, serial=None):
    return {
        "token": f"existing:{model}:{row['id']}" if row else f"new:{model}:{serial:04d}",
        "model": model,
        "id": row["id"] if row else None,
        "name": row["name"] if row else None,
    }


@dataclass(frozen=True)
class LiveRecords:
    """Scoped identities and source records for building operation before/after images."""

    models: dict
    code: str
    company_id: int
    currency_id: int
    products: dict
    centers: dict
    so_refs: dict
    partners: dict
    sales_orders: dict
    old_mos: dict
    old_pos: dict
    live_mos: list
    live_pos: list
    anchor: date

    def timestamp(self, day):
        return (self.anchor + timedelta(days=day)).isoformat() + " 00:00:00"


@dataclass(frozen=True)
class MappingProblem:
    """Validated target demand, supplies and eligible existing commitments."""

    customers: dict
    components: dict
    choices: dict
    caps: dict
    buckets: list
    purchases: list
    allocations: dict
    stock: dict
    stock_used: dict
    po_targets: dict
    retained_purchases: dict
    candidates: list


@dataclass(frozen=True)
class SolvedMapping:
    """Integer allocations after the final optimal solve; keys index the validated problem."""

    quantities: dict[int, int]
    bucket_quantities: dict[tuple[int, int], int]
    sales_flows: dict[tuple[int, int, str], int]
    finished_flows: dict[tuple[int, str], int]
    component_flows: dict[tuple[int, int], int]
    supplies: list[dict]
    unused_by_token: dict[str, int]
    objectives: list[dict]


def _check_sales_allocations(allocations, customers, stock_used, code):
    for ref, alloc in allocations.items():
        customer = customers[ref]
        need(
            alloc["accepted"] is True and alloc["task_order_ref"] == customer["task_order_ref"],
            "Rejected/new/unknown SO unsupported",
        )
        need(
            alloc["demand"] == alloc["fulfilled_demand"] == customer["demand"],
            "SO quantity mismatch",
        )
        need(alloc["deadline"] == customer["deadline"], "Plan altered SO deadline")
        need(
            sum(
                integer(alloc[k], k)
                for k in ("stock_allocated", "purchase_units", "assembly_units")
            )
            == customer["demand"],
            "SO source quantities do not conserve demand",
        )
    need(
        sum(a["stock_allocated"] for a in allocations.values()) == stock_used[code],
        "Finished stock allocation mismatch",
    )


def _check_manufacturing_buckets(buckets, code, choices, customers, caps):
    for bucket in buckets:
        need(
            bucket["product_code"] == code
            and bucket["level"] == 0
            and not bucket["origin_plan_refs"],
            "Only target-level manufacturing supported",
        )
        standard = choices.get(bucket["workcenter_code"])
        need(standard is not None, "Unknown product/workcenter pair")
        integer(bucket["quantity"], "MO target quantity", 1)
        due = integer(bucket["needed_by_days"], "MO deadline")
        need(
            bucket["lead_time"] == standard["lead_time_days"]
            and bucket["time_per_unit_minutes"] == standard["time_per_unit_minutes"]
            and bucket["unit_cost"] == standard["unit_cost_dollars"],
            "Plan manufacturing standards differ from live public SKU/WC facts",
        )
        need(due >= standard["lead_time_days"], "MO must start before planning anchor")
        need(
            bool(bucket["origin_customer_refs"])
            and set(bucket["origin_customer_refs"]) <= customers.keys(),
            "MO target customer references invalid",
        )
        need(caps[bucket["workcenter_code"]] > 0, "Plan uses stopped workcenter")


def _check_purchase_offers(purchases, offers, repair, buckets):
    plan_offer_keys = [x["offer_key"] for x in purchases]
    need(
        len(plan_offer_keys) == len(set(plan_offer_keys)),
        "Multiple target POs for one offer unsupported",
    )
    for po in purchases:
        v = offers.get(po["offer_key"])
        need(v is not None, "Unknown live offer")
        need(po["offer_key"] != repair.get("broken_supplier_offer_key"), "Plan uses broken offer")
        qty = integer(po["quantity"], "PO target quantity", 1)
        need(
            (
                po["product_code"],
                po["vendor_ref"],
                po["unit_cost"],
                po["lead_time"],
                po["supply_role"],
            )
            == (v["product_code"], v["ref"], v["price_dollars"], v["lead_time"], v["supply_role"]),
            "PO target differs from live supplier offer",
        )
        need(
            qty >= v["min_qty"] and (v["max_qty"] is None or qty <= v["max_qty"]),
            "PO offer quantity outside bounds",
        )
        need(
            integer(po["planned_arrival_days"], "PO arrival") >= v["lead_time"],
            "PO arrival precedes public supplier lead",
        )
        if po["supply_role"] == "component":
            need(
                not po["origin_customer_refs"]
                and bool(po["origin_plan_refs"])
                and set(po["origin_plan_refs"]) <= {b["plan_ref"] for b in buckets},
                "Invalid target component PO plan references",
            )
    vendor_totals = Counter()
    vendor_limits = {}
    for po in purchases:
        pair = (po["product_code"], po["vendor_ref"])
        vendor_totals[pair] += po["quantity"]
        limit = offers[po["offer_key"]]["max_qty"]
        if limit is not None:
            vendor_limits[pair] = min(limit, vendor_limits.get(pair, limit))
    need(
        all(vendor_totals[k] <= v for k, v in vendor_limits.items()),
        "Aggregate vendor/SKU horizon cap exceeded",
    )


def _check_supply_balance(buckets, purchases, components, stock_used, offers, allocations):
    needed_components = {
        sku: sum(x["quantity"] for x in buckets) * per for sku, per in components.items()
    }
    for sku, qty in needed_components.items():
        rows = [x for x in purchases if x["product_code"] == sku]
        available = stock_used[sku] + sum(x["quantity"] for x in rows)
        need(
            available >= qty,
            "Prototype rejects surplus/insufficient component supply; exact allocation required",
            code="change_set_supply_quantity_mismatch",
        )
        if available > qty:
            # A minimum order quantity may force a legal remainder. Accept it
            # only when every purchase for the SKU sits exactly at its offer
            # minimum; an arbitrary extra unit is still rejected.
            need(
                bool(rows)
                and all(x["quantity"] == offers[x["offer_key"]]["min_qty"] for x in rows),
                "Prototype rejects surplus/insufficient component supply; exact allocation required",
                code="change_set_supply_quantity_mismatch",
            )
    need(
        sum(x["quantity"] for x in buckets)
        == sum(a["assembly_units"] for a in allocations.values()),
        "Target manufacturing does not match SO assembly totals",
    )
    need(
        sum(x["quantity"] for x in purchases if x["supply_role"] == "finished")
        == sum(a["purchase_units"] for a in allocations.values()),
        "Finished PO/SO mismatch",
    )


def _purchase_targets(live_pos, broken_pos, purchases, old_pos):
    # PO reuse is unique by public offer identity; quantity/date changes update
    # the same unreceived commitment. Ambiguous existing duplicates fail closed.
    po_targets, old_po_by_offer = {}, defaultdict(list)
    for old in live_pos:
        if old["ref"] not in broken_pos:
            old_po_by_offer[old["offer_key"]].append(old)
    need(
        all(len(v) <= 1 for v in old_po_by_offer.values()),
        "Ambiguous existing duplicate supplier offer",
        code="change_set_existing_offer_ambiguous",
    )
    retained = {}
    for i, po in enumerate(purchases, 1):
        matching = old_po_by_offer[po["offer_key"]]
        if matching:
            retained[po["plan_ref"]] = matching[0]
        po_targets[po["plan_ref"]] = (
            target("purchase.order", old_pos[matching[0]["ref"]])
            if matching
            else target("purchase.order", serial=i)
        )
    return po_targets, retained


def _manufacturing_candidates(live_mos, broken_mos, choices, old_mos, buckets):
    # Retained candidates keep their public WC and daily schedule. A target bucket
    # can split across retained/new MOs, or an existing MO span compatible buckets.
    # This deliberately does not optimize moving existing MOs across WCs/dates.
    candidates = []
    for old in live_mos:
        if old["ref"] in broken_mos:
            continue
        std = choices[old["workcenter_code"]]
        need(
            old["start_days"] >= 0
            and old["deadline_days"] - old["start_days"] >= std["lead_time_days"],
            "Existing MO lacks valid public lead interval; rescheduling not supported",
        )
        candidates.append(
            {
                "target": target("mrp.production", old_mos[old["ref"]]),
                "old": old,
                "wc": old["workcenter_code"],
                "start": old["start_days"],
                "due": old["deadline_days"],
                "limit": old["quantity"],
            }
        )
    for i, bucket in enumerate(buckets, 1):
        candidates.append(
            {
                "target": target("mrp.production", serial=i),
                "old": None,
                "wc": bucket["workcenter_code"],
                "start": bucket["needed_by_days"] - bucket["lead_time"],
                "due": bucket["needed_by_days"],
                "limit": bucket["quantity"],
                "bucket": i - 1,
            }
        )
    return candidates


def prepare_mapping(
    request, snapshot, blueprint, fresh_plan, *, product_constraints, product_objective
):
    """Check bindings, capacities and offer identities before constructing a solver model."""
    # Re-derive all public facts/commitments from records. This catches stale or
    # unrelated blueprints without importing any pinned upstream source.
    rebuilt = constrained_blueprint(snapshot, request, product_constraints)
    need(
        rebuilt == blueprint,
        "Blueprint differs from supplied live snapshot/request",
        code="change_set_binding_mismatch",
    )
    need(
        fresh_plan.get("blueprint_sha256") == canonical_hash(blueprint),
        "Fresh plan is not bound to this exact blueprint",
        code="change_set_binding_mismatch",
    )
    need(fresh_plan.get("odoo_writes") is False, "Only read-only fresh solver output accepted")
    p = fresh_plan["plan"]
    need(
        objective_matches(fresh_plan, product_objective),
        "Plan objective binding differs",
        code="change_set_binding_mismatch",
    )
    manufactured = blueprint["manufactured_products"]
    code = request["target_product_code"]
    need(
        len(manufactured) == 1 and manufactured[0]["product"]["code"] == code,
        "Prototype supports only one manufactured target and one-level BoM",
        code="unsupported_recovery_scope",
    )
    manufacture = manufactured[0]
    components = {
        c["product"]["code"]: integer(c["per_unit"], "BoM per-unit", 1)
        for c in manufacture["components"]
    }
    need(code not in components, "Cyclic BoM")
    choices = {c["workcenter_code"]: c for c in manufacture["workcenter_choices"]}
    caps = {c["code"]: Decimal(str(c["capacity_minutes"])) for c in blueprint["workcenters"]}
    models = snapshot["models"]
    products = {x["default_code"]: x for x in models["product.product"]}
    centers = {x["code"]: x for x in models["mrp.workcenter"]}
    sos = {x["name"]: x for x in models["sale.order"] if x["id"] in request["sales_order_ids"]}
    company_id = rid(next(iter(sos.values()))["company_id"])
    currency_id = rid(next(iter(sos.values()))["currency_id"])
    customers = {x["ref"]: x for x in blueprint["customers"]}
    so_refs = {ref: target("sale.order", sos[c["task_order_ref"]]) for ref, c in customers.items()}
    partners = {x["ref"]: x for x in models["res.partner"] if x["ref"]}
    anchor = date.fromisoformat(request["anchor_date"])
    repair = blueprint["repair_context"]
    broken_mos = set(repair["broken_manufacturing_order_refs"])
    broken_pos = set(repair["broken_purchase_order_refs"])
    old_mos = {
        x["name"]: x for x in models["mrp.production"] if x["state"] not in ("done", "cancel")
    }
    old_pos = {x["name"]: x for x in models["purchase.order"] if x["state"] != "cancel"}
    live_mos = repair["seeded_manufacturing_orders"]
    live_pos = repair["seeded_purchase_orders"]
    need(set(old_mos) == {x["ref"] for x in live_mos}, "Unexpected existing MO outside scope")
    need(set(old_pos) == {x["ref"] for x in live_pos}, "Unexpected existing PO outside scope")
    offers = {offer_key(v): v for v in blueprint["vendors"]}
    buckets = p["manufacturing_orders"]
    purchases = p["purchase_orders"]
    allocations = {x["ref"]: x for x in p["allocations"]}
    need(
        len(allocations) == len(p["allocations"]) and set(allocations) == set(customers),
        "Plan customer set mismatch",
    )
    all_refs = [x["plan_ref"] for x in buckets + purchases]
    need(len(all_refs) == len(set(all_refs)), "Duplicate target plan_ref")
    stock = {k: integer(v, "Stock quantity") for k, v in blueprint["product_stock_units"].items()}
    stock_used = {x["code"]: integer(x["used"], "Stock used") for x in p["stock_report"]}
    # The pinned solver omits zero-stock components from its report. Their
    # usage is necessarily zero; do not infer this for a missing positive stock.
    need(
        len(stock_used) == len(p["stock_report"])
        and set(stock_used) <= set(stock)
        and all(stock[key] == 0 for key in stock.keys() - stock_used.keys()),
        "Stock report scope mismatch",
    )
    stock_used.update({key: 0 for key in stock.keys() - stock_used.keys()})
    for key in stock:
        need(stock_used[key] <= stock[key], "Plan overallocates current stock")

    _check_sales_allocations(allocations, customers, stock_used, code)
    _check_manufacturing_buckets(buckets, code, choices, customers, caps)
    _check_purchase_offers(purchases, offers, repair, buckets)
    _check_supply_balance(buckets, purchases, components, stock_used, offers, allocations)
    po_targets, retained = _purchase_targets(live_pos, broken_pos, purchases, old_pos)
    candidates = _manufacturing_candidates(live_mos, broken_mos, choices, old_mos, buckets)
    records = LiveRecords(
        models=models,
        code=code,
        company_id=company_id,
        currency_id=currency_id,
        products=products,
        centers=centers,
        so_refs=so_refs,
        partners=partners,
        sales_orders=sos,
        old_mos=old_mos,
        old_pos=old_pos,
        live_mos=live_mos,
        live_pos=live_pos,
        anchor=anchor,
    )
    problem = MappingProblem(
        customers=customers,
        components=components,
        choices=choices,
        caps=caps,
        buckets=buckets,
        purchases=purchases,
        allocations=allocations,
        stock=stock,
        stock_used=stock_used,
        po_targets=po_targets,
        retained_purchases=retained,
        candidates=candidates,
    )
    return records, problem
