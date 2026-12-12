"""Map target commitments to eligible live commitments using bounded CP-SAT optimization."""

from __future__ import annotations

from decimal import Decimal

from forgeflow.recovery.change_set_facts import MappingProblem, SolvedMapping, need


def _manufacturing_quantities(model, candidates, buckets):
    q, used, full, xb = {}, {}, {}, {}
    for ci, cand in enumerate(candidates):
        q[ci] = model.new_int_var(0, cand["limit"], f"q{ci}")
        used[ci] = model.new_bool_var(f"used{ci}")
        model.add(q[ci] >= 1).only_enforce_if(used[ci])
        model.add(q[ci] == 0).only_enforce_if(used[ci].Not())
        if cand["old"]:
            full[ci] = model.new_bool_var(f"full{ci}")
            model.add(q[ci] == cand["limit"]).only_enforce_if(full[ci])
            model.add(q[ci] < cand["limit"]).only_enforce_if(full[ci].Not())
        for bi, bucket in enumerate(buckets):
            if cand["wc"] != bucket["workcenter_code"] or cand["due"] > bucket["needed_by_days"]:
                continue
            if not cand["old"] and cand["bucket"] != bi:
                continue
            xb[ci, bi] = model.new_int_var(0, min(cand["limit"], bucket["quantity"]), f"x{ci}_{bi}")
        model.add(sum(v for (c, _), v in xb.items() if c == ci) == q[ci])
    for bi, bucket in enumerate(buckets):
        model.add(sum(v for (_, b), v in xb.items() if b == bi) == bucket["quantity"])
    return q, used, full, xb


def _sales_allocations(model, problem, xb):
    # Joint per-bucket SO allocations: keep target origin eligibility; never force
    # an existing MO's stale origin when its supply assignment has changed.
    so_flow = {}
    for (ci, bi), amount in xb.items():
        bucket = problem.buckets[bi]
        for ref in sorted(set(bucket["origin_customer_refs"])):
            if problem.candidates[ci]["due"] <= problem.customers[ref]["deadline"]:
                so_flow[ci, bi, ref] = model.new_int_var(
                    0, bucket["quantity"], f"so{ci}_{bi}_{ref}"
                )
        model.add(sum(v for (c, b, _), v in so_flow.items() if (c, b) == (ci, bi)) == amount)
    for ref, alloc in problem.allocations.items():
        model.add(sum(v for (_, _, r), v in so_flow.items() if r == ref) == alloc["assembly_units"])
    return so_flow


def _component_supplies(problem):
    # Component supply flows jointly constrain how much can be retained at an
    # earlier old start. Future PO quantities are supply promises, never on-hand.
    supplies = []
    for sku in sorted(problem.components):
        if problem.stock_used[sku]:
            supplies.append(
                {
                    "token": f"stock:{sku}",
                    "sku": sku,
                    "quantity": problem.stock_used[sku],
                    "day": 0,
                    "plan_ref": None,
                }
            )
    for po in problem.purchases:
        if po["supply_role"] == "component":
            supplies.append(
                {
                    "token": problem.po_targets[po["plan_ref"]]["token"],
                    "sku": po["product_code"],
                    "quantity": po["quantity"],
                    "day": po["planned_arrival_days"],
                    "plan_ref": po["plan_ref"],
                }
            )
    return supplies


def _component_allocations(model, candidates, components, supplies, q):
    component_flow = {}
    unused_supply_vars = {}
    for si, supply in enumerate(supplies):
        for ci, cand in enumerate(candidates):
            if supply["day"] <= cand["start"]:
                component_flow[si, ci] = model.new_int_var(0, supply["quantity"], f"c{si}_{ci}")
        flow = sum(v for (s, _), v in component_flow.items() if s == si)
        if supply["plan_ref"] is None:
            # On-hand stock allocated by the plan must actually be consumed.
            model.add(flow == supply["quantity"])
        else:
            slack = model.new_int_var(0, supply["quantity"], f"unused_{si}")
            model.add(flow + slack == supply["quantity"])
            unused_supply_vars[si] = slack
    for ci in range(len(candidates)):
        for sku, per in components.items():
            model.add(
                sum(
                    v
                    for (s, c), v in component_flow.items()
                    if c == ci and supplies[s]["sku"] == sku
                )
                == q[ci] * per
            )
    return component_flow, unused_supply_vars


def _require_origin_coverage(model, candidates, components, supplies, q, component_flow):
    # Origin labels must also admit a joint coverage assignment. Physical flow
    # alone is insufficient when legal MOQ surplus is split over partially
    # shared consumers: two POs can then declare more coverage than those MOs
    # need. Keep actual origin edges, quantities and surplus; solve their
    # non-overlapping coverage before optimizing retention or edit count.
    origin_coverage = {}
    for si, supply in enumerate(supplies):
        if supply["plan_ref"] is None:
            continue
        per = components[supply["sku"]]
        capacities = []
        for ci, cand in enumerate(candidates):
            actual = component_flow.get((si, ci))
            if actual is None:
                continue
            linked = model.new_bool_var(f"trace_link_{si}_{ci}")
            model.add(actual >= 1).only_enforce_if(linked)
            model.add(actual == 0).only_enforce_if(linked.Not())
            capacity = model.new_int_var(0, cand["limit"] * per, f"trace_capacity_{si}_{ci}")
            model.add(capacity == q[ci] * per).only_enforce_if(linked)
            model.add(capacity == 0).only_enforce_if(linked.Not())
            capacities.append(capacity)
            covered = model.new_int_var(0, supply["quantity"], f"trace_flow_{si}_{ci}")
            model.add(covered >= 1).only_enforce_if(linked)
            model.add(covered == 0).only_enforce_if(linked.Not())
            origin_coverage[si, ci] = covered
        required = model.new_int_var(0, supply["quantity"], f"trace_required_{si}")
        model.add_min_equality(required, [supply["quantity"], sum(capacities)])
        model.add(sum(v for (s, _), v in origin_coverage.items() if s == si) == required)
    for ci in range(len(candidates)):
        for sku, per in components.items():
            model.add(
                sum(
                    v
                    for (s, c), v in origin_coverage.items()
                    if c == ci and supplies[s]["sku"] == sku
                )
                <= q[ci] * per
            )


def _finished_allocations(model, purchases, customers, allocations):
    # Finished PO flows obey the plan's customer set and daily supplier timing.
    finished_flow = {}
    for pi, po in enumerate(purchases):
        if po["supply_role"] != "finished":
            continue
        need(
            not po["origin_plan_refs"] and set(po["origin_customer_refs"]) <= customers.keys(),
            "Invalid finished PO origins",
        )
        for ref in sorted(set(po["origin_customer_refs"])):
            if po["planned_arrival_days"] <= customers[ref]["deadline"]:
                finished_flow[pi, ref] = model.new_int_var(0, po["quantity"], f"fg{pi}_{ref}")
        model.add(
            sum(v for (index, _), v in finished_flow.items() if index == pi) == po["quantity"]
        )
    for ref, alloc in allocations.items():
        model.add(
            sum(v for (_, r), v in finished_flow.items() if r == ref) == alloc["purchase_units"]
        )
    return finished_flow


def _require_workcenter_capacity(model, problem, q):
    # Exact public decimal minutes; no Odoo calendar load/duration is consulted.
    for wc, cap in problem.caps.items():
        minute = Decimal(str(problem.choices[wc]["time_per_unit_minutes"]))
        scale = 10 ** max(0, -minute.as_tuple().exponent, -cap.as_tuple().exponent)
        model.add(
            sum(
                q[i] * int(minute * scale)
                for i, c in enumerate(problem.candidates)
                if c["wc"] == wc
            )
            <= int(cap * scale)
        )


def _trace_change_objectives(model, problem, supplies, so_flow, component_flow):
    # Prefer old traceability when equivalent joint solutions exist, without
    # accepting stale links to cancelled documents or violating target buckets.
    penalties = []
    link_changes = []

    def link_present(expression, label):
        present = model.new_bool_var(label)
        model.add(expression >= 1).only_enforce_if(present)
        model.add(expression == 0).only_enforce_if(present.Not())
        return present

    for ci, cand in enumerate(problem.candidates):
        if not cand["old"]:
            continue
        old_refs = set(cand["old"]["origin_customer_refs"])
        for ref in problem.customers:
            quantity = sum(v for (c, _, r), v in so_flow.items() if c == ci and r == ref)
            present = link_present(quantity, f"mo_so_link_{ci}_{ref}")
            link_changes.append(1 - present if ref in old_refs else present)
    for (ci, bi, ref), var in so_flow.items():
        old = problem.candidates[ci]["old"]
        if old and ref not in old["origin_customer_refs"]:
            penalties.append(var)
    po_old_tokens = {
        problem.po_targets[plan_ref]["token"]: old
        for plan_ref, old in problem.retained_purchases.items()
    }
    for (si, ci), var in component_flow.items():
        old_po = po_old_tokens.get(supplies[si]["token"])
        old_mo = problem.candidates[ci]["old"]
        if old_po and (not old_mo or old_mo["ref"] not in old_po["origin_plan_refs"]):
            penalties.append(var)
    for si, supply in enumerate(supplies):
        old_po = po_old_tokens.get(supply["token"])
        if not old_po:
            continue
        for ci, cand in enumerate(problem.candidates):
            present = link_present(component_flow.get((si, ci), 0), f"po_mo_link_{si}_{ci}")
            was_linked = cand["old"] and cand["old"]["ref"] in old_po["origin_plan_refs"]
            link_changes.append(1 - present if was_linked else present)
    return sum(link_changes), sum(penalties)


def solve_mapping(problem: MappingProblem) -> SolvedMapping:
    # Keep the optional planning dependency out of import-time and validation-only paths.
    from ortools.sat.python import cp_model

    model = cp_model.CpModel()
    q, used, full, xb = _manufacturing_quantities(model, problem.candidates, problem.buckets)
    so_flow = _sales_allocations(model, problem, xb)
    supplies = _component_supplies(problem)
    component_flow, unused = _component_allocations(
        model, problem.candidates, problem.components, supplies, q
    )
    _require_origin_coverage(
        model, problem.candidates, problem.components, supplies, q, component_flow
    )
    finished_flow = _finished_allocations(
        model, problem.purchases, problem.customers, problem.allocations
    )
    _require_workcenter_capacity(model, problem, q)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = 20
    objectives = []
    retained = sum(q[i] for i, c in enumerate(problem.candidates) if c["old"])
    model.maximize(retained)

    def optimize(label, expr):
        status = solver.solve(model)
        need(
            status == cp_model.OPTIMAL,
            f"Joint mapping {label} not proven feasible/optimal ({solver.status_name(status)})",
            code="change_set_mapping_unproven",
        )
        value = solver.value(expr) if not isinstance(expr, int) else expr
        objectives.append({"objective": label, "value": value})
        model.add(expr == value)

    optimize("maximize_retained_quantity", retained)
    full_count = sum(full.values())
    model.maximize(full_count)
    optimize("maximize_full_existing_mos", full_count)
    new_count = sum(used[i] for i, c in enumerate(problem.candidates) if not c["old"])
    model.minimize(new_count)
    optimize("minimize_new_mo_count", new_count)

    changed_links, penalty = _trace_change_objectives(
        model, problem, supplies, so_flow, component_flow
    )
    model.minimize(changed_links)
    optimize("minimize_existing_origin_edge_changes", changed_links)
    model.minimize(penalty)
    optimize("minimize_reassigned_trace_quantity", penalty)

    def quantities(variables):
        return {key: solver.value(variable) for key, variable in variables.items()}

    return SolvedMapping(
        quantities=quantities(q),
        bucket_quantities=quantities(xb),
        sales_flows=quantities(so_flow),
        finished_flows=quantities(finished_flow),
        component_flows=quantities(component_flow),
        supplies=supplies,
        unused_by_token={
            supplies[index]["token"]: quantity
            for index, quantity in quantities(unused).items()
            if quantity
        },
        objectives=objectives,
    )
