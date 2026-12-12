"""Pure target-state to live commitment change-set calculation.

Inputs are explicit live records, a validated request and a freshly computed plan.
No filesystem, RPC, model, reference solution, seed or verifier access occurs.
This bounded proposal requires fresh execution preflight and external acceptance.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict, deque
from datetime import date, datetime
from decimal import Decimal

from forgeflow.planning.objectives import objective_matches
from forgeflow.recovery.change_set_documents import project_operations
from forgeflow.recovery.change_set_facts import (
    CHANGE_SET_REASONS as CHANGE_SET_REASONS,
)
from forgeflow.recovery.change_set_facts import (
    ChangeSetError,
    canonical_hash,
    integer,
    need,
    offer_key,
    prepare_mapping,
    rid,
    target,
)
from forgeflow.recovery.change_set_mapping import solve_mapping
from forgeflow.recovery.margin import (
    MARGIN_BASIS,
    decimal_amount,
    decimal_text,
    margin_ratio,
    margin_satisfied,
)
from forgeflow.recovery.product_constraints import check_product_margin, constrained_blueprint


def _origin_capacity_feasible(pos, mos, component_need):
    """Check declared PO coverage jointly, without double-counting MO demand.

    A minimum-order remainder can exceed its listed consumers' total need.
    Otherwise the whole purchase quantity must fit those consumers. Every
    declared edge carries at least one unit; these are integral business units.
    This independent residual-flow check consumes only the proposed records.
    """
    def positive_integer(value):
        return (type(value) in (int, float) and math.isfinite(value)
                and value > 0 and value == int(value))

    if any(not positive_integer(value) for value in component_need.values()):
        return False
    if any(not positive_integer(row["quantity"]) for row in pos + mos):
        return False
    for sku, per in component_need.items():
        purchases = [po for po in pos if po["supply_role"] == "component" and po["product_code"] == sku]
        demand = {mo["target"]["token"]: mo["quantity"] * per for mo in mos}
        required, edges = {}, {}
        for index, po in enumerate(purchases):
            linked = {ref["token"] for ref in po["origin_refs"]}
            if not linked or len(linked) != len(po["origin_refs"]) or not linked <= demand.keys():
                return False
            required[index] = min(po["quantity"], sum(demand[token] for token in linked))
            edges[index] = linked
        remaining = dict(demand)
        for index, linked in edges.items():
            required[index] -= len(linked)
            for token in linked:
                remaining[token] -= 1
        if any(value < 0 for value in (*required.values(), *remaining.values())):
            return False
        residual = defaultdict(dict)

        def add(left, right, capacity):
            residual[left][right] = capacity
            residual[right][left] = 0

        for index, quantity in required.items():
            add("source", ("po", index), quantity)
            for token in edges[index]:
                add(("po", index), ("mo", token), quantity)
        for token, quantity in remaining.items():
            add(("mo", token), "sink", quantity)
        owed = sum(required.values())
        while owed:
            previous = {"source": None}
            queue = deque(["source"])
            while queue and "sink" not in previous:
                node = queue.popleft()
                for target_node, capacity in residual[node].items():
                    if capacity > 0 and target_node not in previous:
                        previous[target_node] = node
                        queue.append(target_node)
            if "sink" not in previous:
                return False
            quantity, node = owed, "sink"
            while previous[node] is not None:
                quantity = min(quantity, residual[previous[node]][node])
                node = previous[node]
            node = "sink"
            while previous[node] is not None:
                source = previous[node]
                residual[source][node] -= quantity
                residual[node][source] += quantity
                node = source
            owed -= quantity
    return True


def day(value, anchor):
    return (datetime.fromisoformat(value).date() - anchor).days


def build_change_set(request, snapshot, blueprint, fresh_plan, *, product_constraints=None, product_objective=None):
    """Propose and independently validate changes to the bound plan's live commitments."""
    records, problem = prepare_mapping(
        request, snapshot, blueprint, fresh_plan,
        product_constraints=product_constraints, product_objective=product_objective,
    )
    solution = solve_mapping(problem)
    result = project_operations(records, problem, solution, request, snapshot, blueprint, fresh_plan)
    result["projected_state"]["checks"] = validate_projection(
        result, request, snapshot, blueprint, fresh_plan,
        product_constraints=product_constraints, product_objective=product_objective,
    )
    return result


def _verify_target(ref, tables):
    need(
        ref["model"] in ("sale.order", "mrp.production", "purchase.order"),
        "Unsupported target model",
    )
    if ref["id"] is None:
        prefix = f"new:{ref['model']}:"
        need(
            ref["model"] != "sale.order"
            and ref["name"] is None
            and ref["token"].startswith(prefix)
            and ref["token"][len(prefix) :].isdigit(),
            "Malformed generated target",
        )
    else:
        need(
            type(ref["id"]) is int
            and ref["id"] in tables[ref["model"]]
            and ref == target(ref["model"], tables[ref["model"]][ref["id"]]),
            "Target token/model/ID/name binding changed",
        )


def _check_document_bindings(proj, request, snapshot, tables, docs):
    mos, pos = proj["manufacturing_orders"], proj["purchase_orders"]
    products = {p["default_code"]: p for p in snapshot["models"]["product.product"]}
    centers = {w["code"]: w for w in snapshot["models"]["mrp.workcenter"]}
    partners = {p["ref"]: p for p in snapshot["models"]["res.partner"] if p["ref"]}
    reference_so = tables["sale.order"][request["sales_order_ids"][0]]
    company_id, currency_id = rid(reference_so["company_id"]), rid(reference_so["currency_id"])
    for doc in mos + pos:
        _verify_target(doc["target"], tables)
        product = products.get(doc["product_code"])
        need(
            product is not None
            and doc["product_id"] == product["id"]
            and doc["product_uom_id"] == rid(product["uom_id"])
            and doc["company_id"] == company_id,
            "Document product/UoM/company binding changed",
        )
        for origin in doc["origin_refs"]:
            _verify_target(origin, tables)
            if origin["model"] == "sale.order":
                need(
                    origin["id"] in request["sales_order_ids"],
                    "Origin points outside selected sales orders",
                )
            else:
                need(
                    origin["token"] in docs and origin == docs[origin["token"]]["target"],
                    "Origin target differs from active document",
                )
        if doc in mos:
            need(
                doc["workcenter_code"] in centers
                and doc["workcenter_id"] == centers[doc["workcenter_code"]]["id"],
                "Workcenter code/ID binding changed",
            )
            bom = tables["mrp.bom"].get(doc["bom_id"])
            need(
                bom is not None
                and bom["active"]
                and bom["type"] == "normal"
                and rid(bom["product_tmpl_id"]) == rid(product["product_tmpl_id"])
                and rid(bom["product_id"]) in (False, None, product["id"]),
                "BoM binding changed",
            )
            work = [
                w
                for w in tables["mrp.workorder"].values()
                if doc["target"]["id"] is not None
                and rid(w["production_id"]) == doc["target"]["id"]
                and w["state"] not in ("done", "cancel")
            ]
            expected_wo = work[0]["id"] if len(work) == 1 else None
            need(
                doc["workorder_id"] == expected_wo == doc["workorder_plan"]["existing_id"],
                "WO parent/ID binding changed",
            )
        else:
            need(
                doc["vendor_ref"] in partners
                and doc["partner_id"] == partners[doc["vendor_ref"]]["id"]
                and doc["currency_id"] == currency_id,
                "PO vendor/currency binding changed",
            )
            lines = [
                line
                for line in tables["purchase.order.line"].values()
                if doc["target"]["id"] is not None
                and rid(line["order_id"]) == doc["target"]["id"]
                and not line["display_type"]
            ]
            need(
                doc["line_id"] == (lines[0]["id"] if len(lines) == 1 else None),
                "PO line/parent binding changed",
            )


def _check_operation_bindings(result, snapshot, blueprint, tables, docs):
    named_existing = {
        row["name"]: target(model, row)
        for model in ("sale.order", "mrp.production")
        for row in tables[model].values()
    }
    old_mo_facts = {
        row["ref"]: row for row in blueprint["repair_context"]["seeded_manufacturing_orders"]
    }
    old_po_facts = {
        row["ref"]: row for row in blueprint["repair_context"]["seeded_purchase_orders"]
    }

    def expected_before(dest):
        raw = tables[dest["model"]][dest["id"]]
        old_origins = sorted(
            [named_existing[name.strip()] for name in raw["origin"].split(",") if name.strip()],
            key=lambda ref: ref["token"],
        )
        if dest["model"] == "mrp.production":
            fact = old_mo_facts[raw["name"]]
            children = [
                w
                for w in snapshot["models"]["mrp.workorder"]
                if rid(w["production_id"]) == dest["id"]
            ]
            active_work = [w for w in children if w["state"] not in ("done", "cancel")]
            need(len(active_work) == 1, "Expected before WO ambiguous")
            before = {
                "product_id": rid(raw["product_id"]),
                "product_code": fact["product_code"],
                "bom_id": rid(raw["bom_id"]),
                "company_id": rid(raw["company_id"]),
                "product_uom_id": rid(raw["product_uom_id"]),
                "quantity": fact["quantity"],
                "workcenter_id": rid(active_work[0]["workcenter_id"]),
                "workcenter_code": fact["workcenter_code"],
                "start_day": fact["start_days"],
                "due_day": fact["deadline_days"],
                "date_start": raw["date_start"],
                "date_deadline": raw["date_deadline"],
                "origin_refs": old_origins,
                "workorder_id": active_work[0]["id"],
            }
        else:
            fact = old_po_facts[raw["name"]]
            children = [
                line
                for line in snapshot["models"]["purchase.order.line"]
                if rid(line["order_id"]) == dest["id"]
            ]
            order_lines = [line for line in children if not line["display_type"]]
            need(len(order_lines) == 1, "Expected before PO line ambiguous")
            line = order_lines[0]
            before = {
                "partner_id": rid(raw["partner_id"]),
                "vendor_ref": fact["vendor_ref"],
                "product_id": rid(line["product_id"]),
                "company_id": rid(raw["company_id"]),
                "currency_id": rid(raw["currency_id"]),
                "product_uom_id": rid(line["product_uom_id"]),
                "line_name": None,
                "product_code": fact["product_code"],
                "offer_key": fact["offer_key"],
                "quantity": fact["quantity"],
                "unit_price": fact["price_unit"],
                "arrival_day": fact["planned_arrival_days"],
                "date_planned": line["date_planned"],
                "line_id": line["id"],
                "supply_role": fact["supply_role"],
                "origin_refs": old_origins,
            }
        return before, {"parent": raw, "children": children}
    for operation in result["operations"]:
        _verify_target(operation["target"], tables)
        need(
            operation["action"] in ("keep", "update", "cancel", "create")
            and operation["kind"] in ("manufacturing_order", "purchase_order"),
            "Unsupported operation",
        )
        need(
            operation["target"]["model"]
            == {"manufacturing_order": "mrp.production", "purchase_order": "purchase.order"}[
                operation["kind"]
            ],
            "Operation kind/model binding changed",
        )
        if operation["target"]["id"] is None:
            need(
                operation["action"] == "create" and operation["before"] is None,
                "New target action/before invalid",
            )
            source_records = None
        else:
            expected, source_records = expected_before(operation["target"])
            need(
                operation["before"] == expected and operation["action"] != "create",
                "Before does not match live snapshot",
            )
        need(
            operation["preconditions"]
            == {
                "scope_snapshot_sha256": result["source_sha256"]["snapshot"],
                "all_scope_records_unchanged": True,
                "unreceived_unproduced_undelivered": True,
                "source_records": source_records,
                "create_name_must_be_journaled_before_send": operation["action"] == "create",
            },
            "Preconditions/source records do not match live snapshot",
        )
        token = operation["target"]["token"]
        if operation["action"] != "cancel":
            need(
                token in docs
                and operation["after"] == {k: v for k, v in docs[token].items() if k != "target"},
                "Operation after differs from projected document",
            )
            if operation["action"] != "create":
                equivalent = operation["before"] == {
                    k: v
                    for k, v in operation["after"].items()
                    if k not in ("public_standard", "workorder_plan")
                }
                need(
                    operation["action"] == ("keep" if equivalent else "update"),
                    "Keep/update classification differs from before/after",
                )
        else:
            need(operation["after"] is None, "Cancel operation has an active after state")
        expected_pieces = sorted(
            [
                {"plan_ref": ref, "quantity": piece["quantity"]}
                for ref, pieces in result["plan_ref_map"].items()
                for piece in pieces
                if piece["token"] == token
            ],
            key=lambda row: row["plan_ref"],
        )
        need(
            sorted(operation["plan_allocations"], key=lambda row: row["plan_ref"])
            == expected_pieces,
            "Operation plan allocations differ from target mapping",
        )
        expected_dependencies = sorted(
            [
                f"op:{ref['token']}"
                for ref in (operation["after"] or {}).get("origin_refs", [])
                if operation["kind"] == "purchase_order" and ref["model"] == "mrp.production"
            ]
        )
        need(
            sorted(operation["depends_on"]) == expected_dependencies,
            "Operation dependencies differ from origin mapping",
        )


def _check_existing_commitments(result, request, blueprint):
    broken_names = set(
        blueprint["repair_context"]["broken_manufacturing_order_refs"]
        + blueprint["repair_context"]["broken_purchase_order_refs"]
    )
    need(
        broken_names
        <= {o["target"]["name"] for o in result["operations"] if o["action"] == "cancel"},
        "Broken commitment was not cancelled",
    )
    notified = request["disruption"].get("purchase_order_id")
    if notified is not None:
        cancelled_purchases = [op["target"]["id"] for op in result["operations"]
                               if op["kind"] == "purchase_order" and op["action"] == "cancel"]
        need(cancelled_purchases == [notified], "Cancellation exceeds the notified purchase",
             code="additional_purchase_cancellation_unsupported")
    live_names = {
        x["ref"]
        for key in ("seeded_manufacturing_orders", "seeded_purchase_orders")
        for x in blueprint["repair_context"][key]
    }
    observed_names = [o["target"]["name"] for o in result["operations"] if o["target"]["id"]]
    need(
        set(observed_names) == live_names and len(observed_names) == len(live_names),
        "Existing commitment omitted or counted twice",
    )


def _check_schedule(proj, request, blueprint, active, cancelled):
    mos, pos = proj["manufacturing_orders"], proj["purchase_orders"]
    standards = {
        x["workcenter_code"]: x for x in blueprint["manufactured_products"][0]["workcenter_choices"]
    }
    capacities = {x["code"]: Decimal(str(x["capacity_minutes"])) for x in blueprint["workcenters"]}
    capacity_used = defaultdict(Decimal)
    anchor = date.fromisoformat(request["anchor_date"])
    for mo in mos:
        std = standards[mo["workcenter_code"]]
        need(
            mo["due_day"] - mo["start_day"] >= std["lead_time_days"] and mo["start_day"] >= 0,
            "MO public lead interval invalid",
        )
        expected = Decimal(str(std["time_per_unit_minutes"])) * mo["quantity"]
        need(
            mo["public_standard"]
            == {
                "time_per_unit_minutes": std["time_per_unit_minutes"],
                "unit_cost": std["unit_cost_dollars"],
                "lead_days": std["lead_time_days"],
            },
            "MO public standard changed",
        )
        need(
            Decimal(str(mo["workorder_plan"]["duration_expected_minutes"])) == expected,
            "WO duration differs from public standard",
        )
        need(
            mo["workorder_plan"]["start_day"] == mo["start_day"]
            and mo["workorder_plan"]["due_day"] == mo["due_day"],
            "MO/WO daily schedule differs",
        )
        need(
            day(mo["date_start"], anchor) == mo["start_day"]
            and day(mo["date_deadline"], anchor) == mo["due_day"]
            and day(mo["workorder_plan"]["date_start"], anchor) == mo["start_day"]
            and day(mo["workorder_plan"]["date_finished"], anchor) == mo["due_day"],
            "MO/WO timestamps differ from daily dates",
        )
        capacity_used[mo["workcenter_code"]] += expected
    need(
        all(capacity_used[wc] <= cap for wc, cap in capacities.items()), "Horizon capacity exceeded"
    )
    for po in pos:
        need(
            day(po["date_planned"], anchor) == po["arrival_day"],
            "PO timestamp differs from arrival day",
        )
        need(po["origin_refs"], "PO lacks actual supply consumers")
        need(
            all(r["token"] not in cancelled for r in po["origin_refs"]),
            "PO origin references cancelled document",
        )
        if po["supply_role"] == "component":
            need(
                all(
                    r["token"] in active and r["model"] == "mrp.production"
                    for r in po["origin_refs"]
                ),
                "PO origin unresolved",
            )
    capacity_minutes = {
        wc: {"used": float(capacity_used[wc]), "limit": float(cap)}
        for wc, cap in capacities.items()
    }
    return standards, capacity_minutes


def _check_plan_mapping(result, fresh_plan, docs):
    planned = {
        x["plan_ref"]: x
        for x in fresh_plan["plan"]["manufacturing_orders"] + fresh_plan["plan"]["purchase_orders"]
    }
    need(set(result["plan_ref_map"]) == set(planned), "Target plan reference lost")
    mapped = Counter()
    for ref, pieces in result["plan_ref_map"].items():
        need(
            sum(piece["quantity"] for piece in pieces) == planned[ref]["quantity"],
            "Plan bucket quantity changed",
        )
        for piece in pieces:
            need(piece["token"] in docs, "Plan maps to nonexistent active document")
            mapped[piece["token"]] += piece["quantity"]
            doc = docs[piece["token"]]
            if "workcenter_code" in planned[ref]:
                need(
                    doc["workcenter_code"] == planned[ref]["workcenter_code"]
                    and doc["due_day"] <= planned[ref]["needed_by_days"],
                    "Plan MO bucket WC/deadline changed",
                )
            else:
                original = planned[ref]
                need(
                    (doc["offer_key"], doc["product_code"], doc["unit_price"], doc["arrival_day"])
                    == (
                        original["offer_key"],
                        original["product_code"],
                        original["unit_cost"],
                        original["planned_arrival_days"],
                    ),
                    "Projected PO changed target offer/product/price/arrival",
                )
    need(
        all(mapped[token] == doc["quantity"] for token, doc in docs.items()),
        "Retained or new quantity counted more than once",
    )


def _check_sales_flows(proj, request, snapshot, blueprint, docs):
    customers = {x["task_order_ref"]: x for x in blueprint["customers"]}
    so_total, finished_used = Counter(), Counter()
    so_links = defaultdict(set)
    for flow in proj["sales_order_flows"]:
        name = flow["sales_order"]["name"]
        need(name in customers and flow["quantity"] > 0, "Bad SO flow")
        raw_so = next((s for s in snapshot["models"]["sale.order"] if s["name"] == name), None)
        need(
            raw_so is not None and flow["sales_order"] == target("sale.order", raw_so),
            "SO flow ID/name binding changed",
        )
        source = flow["source_token"]
        source_day = (
            0
            if source == f"stock:{request['target_product_code']}"
            else (
                docs[source].get("due_day", docs[source].get("arrival_day"))
                if source in docs
                else None
            )
        )
        need(
            source_day is not None and source_day == flow["available_day"],
            "Finished flow forged source date/token",
        )
        need(
            flow["available_day"] <= customers[name]["deadline"], "Supply arrives after SO deadline"
        )
        so_total[name] += flow["quantity"]
        finished_used[flow["source_token"]] += flow["quantity"]
        so_links[flow["source_token"]].add(flow["sales_order"]["token"])
    need(
        all(so_total[name] == c["demand"] for name, c in customers.items()),
        "SO demand not conserved",
    )
    for mo in proj["manufacturing_orders"]:
        need(
            finished_used[mo["target"]["token"]] == mo["quantity"], "MO supply over/underallocated"
        )
        need(
            {r["token"] for r in mo["origin_refs"]} == so_links[mo["target"]["token"]],
            "MO origin does not match SO flow",
        )
    return finished_used, so_links


def _check_component_supply(proj, blueprint, docs, finished_used, so_links):
    mos, pos = proj["manufacturing_orders"], proj["purchase_orders"]
    component_need = {
        x["product"]["code"]: x["per_unit"]
        for x in blueprint["manufactured_products"][0]["components"]
    }
    supplied, consumed = Counter(), Counter()
    po_links = defaultdict(set)
    for flow in proj["component_flows"]:
        token, source, sku = flow["manufacturing_token"], flow["source_token"], flow["product_code"]
        need(token in docs and flow["quantity"] > 0, "Bad component flow")
        source_day = (
            0
            if source == f"stock:{sku}"
            else (
                docs[source]["arrival_day"]
                if source in docs
                and docs[source].get("supply_role") == "component"
                and docs[source]["product_code"] == sku
                else None
            )
        )
        need(
            source_day is not None and source_day == flow["available_day"],
            "Component flow forged source date/product/token",
        )
        need(
            flow["available_day"] <= flow["required_day"] == docs[token]["start_day"],
            "Component arrival after MO start",
        )
        supplied[source] += flow["quantity"]
        consumed[token, sku] += flow["quantity"]
        po_links[source].add(token)
    for mo in mos:
        for sku, per in component_need.items():
            need(
                consumed[mo["target"]["token"], sku] == mo["quantity"] * per,
                "MO BoM quantity not conserved",
            )
    offers = {offer_key(v): v for v in blueprint["vendors"]}
    for po in pos:
        token = po["target"]["token"]
        if po["supply_role"] == "component":
            usage = supplied[token]
            need(usage <= po["quantity"], "PO supply over/underallocated")
            unused = po["quantity"] - usage
            if unused:
                offer = offers.get(po["offer_key"])
                need(
                    offer is not None and po["quantity"] == offer["min_qty"],
                    "Unused component supply is not explained by the offer minimum",
                )
            need(
                proj.get("unused_purchase_units", {}).get(token, 0) == unused,
                "PO unused supply record differs from allocation",
            )
        else:
            usage = finished_used[token]
            need(usage == po["quantity"], "PO supply over/underallocated")
        desired = po_links[token] if po["supply_role"] == "component" else so_links[token]
        need(
            {r["token"] for r in po["origin_refs"]} == desired,
            "PO origin set differs from actual allocated consumers",
        )
    need(_origin_capacity_feasible(pos, mos, component_need),
         "PO origins overstate jointly coverable consumer demand",
         code="change_set_origin_capacity_mismatch")
    for sku, qty in proj["stock_used"].items():
        observed = (
            supplied[f"stock:{sku}"] if sku in component_need else finished_used[f"stock:{sku}"]
        )
        need(observed == qty <= blueprint["product_stock_units"][sku], "Stock double allocation")


def _check_margin(proj, request, snapshot, fresh_plan, docs, standards, product_constraints):
    mos, pos = proj["manufacturing_orders"], proj["purchase_orders"]
    sales_orders = {row["id"]: row for row in snapshot["models"]["sale.order"]}
    try:
        expected_spend = decimal_amount(fresh_plan["plan"]["expected_new_spend"])
        actual_spend = sum((decimal_amount(x["unit_price"], cents=True) * x["quantity"]
                            for x in pos), Decimal(0)) + sum(
            (decimal_amount(standards[x["workcenter_code"]]["unit_cost_dollars"], cents=True)
             * x["quantity"] for x in mos), Decimal(0))
    except ValueError as error:
        raise ChangeSetError(str(error)) from None
    need(abs(expected_spend - actual_spend) <= Decimal("0.02"), "Aggregate new spend changed")
    # These flows have already passed document identity, source dates, quantity
    # conservation and stock checks above. Count only actual finished supply
    # through purchasing/manufacturing, never the solver's claimed margin.
    backed_by_order, stock_by_order = Counter(), Counter()
    for flow in proj["sales_order_flows"]:
        source = flow["source_token"]
        quantity = integer(flow["quantity"], "Margin finished quantity", 1)
        if source == f"stock:{request['target_product_code']}":
            stock_by_order[flow["sales_order"]["name"]] += quantity
        else:
            supply = docs[source]
            need(supply["product_code"] == request["target_product_code"]
                 and (supply in mos or supply.get("supply_role") == "finished"),
                 "Margin coverage requires finished purchased or manufactured supply")
            backed_by_order[flow["sales_order"]["name"]] += quantity
    revenue = Decimal(0)
    for sid in request["sales_order_ids"]:
        lines = [
            line
            for line in snapshot["models"]["sale.order.line"]
            if rid(line["order_id"]) == sid and not line["display_type"]
        ]
        need(len(lines) == 1, "SO financial scope ambiguous")
        line = lines[0]
        try:
            price = decimal_amount(line["price_unit"], cents=True)
            amount = decimal_amount(line["product_uom_qty"]) * price
        except ValueError as error:
            raise ChangeSetError(str(error)) from None
        need(
            amount <= Decimal(str(request["sales_order_budget_caps"][str(sid)])),
            "Preserved sales order exceeds explicit customer budget cap",
        )
        name = sales_orders[sid]["name"]
        revenue += backed_by_order[name] * price
    need(
        margin_satisfied(actual_spend, revenue, request["margin"]),
        "Projected combined new-spend margin is below explicit requirement",
    )
    product_checks = check_product_margin(actual_spend, revenue, product_constraints, request)
    ratio = margin_ratio(revenue, actual_spend)
    return float(actual_spend), {
        "margin_basis": MARGIN_BASIS,
        "new_spend_units": sum(backed_by_order.values()),
        "new_spend_revenue": decimal_text(revenue),
        "stock_units": sum(stock_by_order.values()),
        "combined_new_spend_margin": None if ratio is None else float(ratio),
        "required_margin": request["margin"],
        **product_checks,
    }


def validate_projection(result, request, snapshot, blueprint, fresh_plan, *, product_constraints=None, product_objective=None):
    """Independent arithmetic/flow validation of the emitted target documents."""
    need(objective_matches(fresh_plan, product_objective), "Plan objective binding differs",
         code="change_set_binding_mismatch")
    proj = result["projected_state"]
    need(
        constrained_blueprint(snapshot, request, product_constraints) == blueprint,
        "Projection blueprint/live binding differs"
    )
    need(
        result["source_sha256"]
        == {
            k: canonical_hash(v)
            for k, v in [
                ("request", request),
                ("snapshot", snapshot),
                ("blueprint", blueprint),
                ("plan", fresh_plan),
            ]
        },
        "Projection input binding differs",
    )
    mos, pos = proj["manufacturing_orders"], proj["purchase_orders"]
    docs = {x["target"]["token"]: x for x in mos + pos}
    need(len(docs) == len(mos) + len(pos), "Duplicate active document token")
    active = set(docs)
    cancelled = {o["target"]["token"] for o in result["operations"] if o["action"] == "cancel"}
    need(not active & cancelled, "Document both cancelled and active")
    operation_tokens = [o["target"]["token"] for o in result["operations"]]
    need(len(operation_tokens) == len(set(operation_tokens)), "Duplicate operation target")
    need(
        active == {o["target"]["token"] for o in result["operations"] if o["action"] != "cancel"},
        "Active documents and operations must have exactly one-to-one coverage",
    )
    tables = {model: {row["id"]: row for row in rows} for model, rows in snapshot["models"].items()}
    _check_document_bindings(proj, request, snapshot, tables, docs)
    _check_operation_bindings(result, snapshot, blueprint, tables, docs)
    _check_existing_commitments(result, request, blueprint)
    standards, capacity_minutes = _check_schedule(proj, request, blueprint, active, cancelled)
    _check_plan_mapping(result, fresh_plan, docs)
    finished_used, so_links = _check_sales_flows(proj, request, snapshot, blueprint, docs)
    _check_component_supply(proj, blueprint, docs, finished_used, so_links)
    actual_spend, margin = _check_margin(
        proj, request, snapshot, fresh_plan, docs, standards, product_constraints
    )
    return {
        "quantity_conservation": True,
        "target_bucket_conservation": True,
        "stock_used_once": True,
        "public_sku_wc_standard": True,
        "horizon_capacity": True,
        "supplier_lead_and_so_daily_deadlines": True,
        "component_before_mo_start": True,
        "mo_wo_daily_dates_agree": True,
        "po_to_mo_and_so_links": True,
        "no_cancelled_origin": True,
        "aggregate_spend_unchanged": True,
        "active_operation_coverage": True,
        "live_id_bindings": True,
        "sales_order_budget_caps": True,
        **margin,
        "capacity_minutes": capacity_minutes,
        "projected_new_spend": actual_spend,
    }
