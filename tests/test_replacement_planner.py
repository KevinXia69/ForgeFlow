"""A replacement plan is a solved decision, not a hand-written action list."""
from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date

import pytest
from support.fake_odoo20 import logic

from forgeflow.planning.actions import ActionCompileError
from forgeflow.planning.replacement import (
    OpenCommitment,
    PurchaseOffer,
    ReplacementDemand,
    ReplacementError,
    ReplacementPlanner,
    periods_until,
    plan_to_dict,
    replacement_actions,
)

TODAY = date(2026, 11, 8)
ORIGIN = ({"model": "purchase.order", "id": 228},)


def _periods(days: int = 2):
    return periods_until(TODAY, date.fromordinal(TODAY.toordinal() + days))


def _demand(quantity: int = 20, due: int = 2):
    return ReplacementDemand(119, "FFV3-SHARED-RM", quantity, due, ORIGIN)


def _solve(**kwargs):
    values = {
        "periods": _periods(),
        "demand": _demand(),
        "stock": 0,
        "commitments": [],
        "offers": [PurchaseOffer(117, "partner:117", 5.0)],
    }
    values.update(kwargs)
    return ReplacementPlanner(**values).solve()


def test_cheapest_offer_that_meets_the_due_date_wins() -> None:
    plan = _solve(offers=[
        PurchaseOffer(117, "partner:117", 5.0),
        PurchaseOffer(130, "partner:130", 3.0, lead_periods=10),
    ])
    assert plan.solved and plan.executable
    assert plan.buy_by_supplier() == {"partner:117": 20}
    assert plan.cost == pytest.approx(100.0)
    assert plan.unmet == 0
    assert any(item["reason"] == "lead_time_misses_due_date"
               for item in plan.infeasible_offers)


def test_stock_and_open_commitments_reduce_the_purchase() -> None:
    plan = _solve(stock=4, commitments=[
        OpenCommitment(line_id=227, partner_id=117, quantity=6, available_period=1)])
    assert plan.stock_use == 4
    assert plan.committed_use == 6
    assert plan.buy_by_supplier() == {"partner:117": 10}
    assert plan.cost == pytest.approx(50.0)
    assert "stock" in plan.binding_constraints


def test_a_late_commitment_is_not_counted_as_supply() -> None:
    plan = _solve(commitments=[
        OpenCommitment(line_id=227, partner_id=117, quantity=6, available_period=9)])
    assert plan.committed_use == 0
    assert plan.buy_by_supplier() == {"partner:117": 20}


def test_minimum_order_quantity_is_respected() -> None:
    plan = _solve(demand=_demand(quantity=4), offers=[
        PurchaseOffer(117, "partner:117", 7.0, min_order_quantity=5)])
    assert plan.buy_by_supplier() == {"partner:117": 5}
    assert plan.unmet == 0
    assert any(item.startswith("min_order_quantity")
               for item in plan.binding_constraints)


def test_capacity_is_split_across_periods() -> None:
    plan = _solve(offers=[
        PurchaseOffer(117, "partner:117", 5.0, capacity_per_period=12)])
    assert plan.buy_by_supplier() == {"partner:117": 20}
    assert sorted(plan.buy["partner:117"]) == [1, 2]
    assert any(item.startswith("supplier_capacity")
               for item in plan.binding_constraints)


def test_a_shortfall_is_reported_and_never_compiled() -> None:
    plan = _solve(offers=[])
    assert plan.solved
    assert plan.unmet == 20
    assert not plan.executable
    assert "unmet:FFV3-SHARED-RM" in plan.binding_constraints
    with pytest.raises(ActionCompileError) as raised:
        replacement_actions(plan, origin_ref="purchase.order:228")
    assert raised.value.code == "plan_has_unmet_demand"


def test_actions_carry_the_lost_commitment_as_their_origin() -> None:
    compiled = replacement_actions(_solve(), origin_ref="purchase.order:228")
    assert len(compiled["actions"]) == 1
    action = compiled["actions"][0]
    assert action["type"] == "create_purchase_order"
    assert action["quantity"] == 20
    assert action["params"]["partner_id"] == 117
    trace = compiled["action_trace"][action["action_id"]]
    assert trace["origin_refs"] == [{"model": "purchase.order", "id": 228}]


def test_compilation_is_deterministic() -> None:
    first = replacement_actions(_solve(), origin_ref="purchase.order:228")
    second = replacement_actions(_solve(), origin_ref="purchase.order:228")
    assert first["actions"] == second["actions"]


def test_the_plan_document_is_json_ready() -> None:
    document = plan_to_dict(_solve())
    assert document["required_quantity"] == 20
    assert document["buy"] == {"partner:117": {"2": 20}}
    assert document["executable"] is True


def test_invalid_inputs_are_refused_with_a_code() -> None:
    with pytest.raises(ReplacementError):
        ReplacementDemand(0, "RM", 1, 0)
    with pytest.raises(ReplacementError):
        PurchaseOffer(1, "s", -1.0)
    with pytest.raises(ReplacementError):
        ReplacementPlanner(periods=_periods(1), demand=_demand(due=5))


def test_the_solver_is_deterministic() -> None:
    values = [plan_to_dict(_solve()) for _ in range(3)]
    assert values[0] == values[1] == values[2]


def test_direct_solver_compiles_the_on_time_offer_for_the_due_date() -> None:
    """Use the public synthetic demand, with no live ERP or external archives."""
    plan = _solve(offers=[
        PurchaseOffer(117, "partner:117", 5.0, lead_periods=0),
        PurchaseOffer(130, "partner:130", 3.0, lead_periods=30),
    ])
    document = plan_to_dict(plan)
    assert document["buy"] == {"partner:117": {"2": 20}}
    assert (document["cost"], document["currency"], document["unmet"]) == (100.0, "USD", 0)
    assert document["executable"] is True

    [action] = replacement_actions(plan, origin_ref="purchase.order:228")["actions"]
    assert action["params"]["partner_id"] == 117
    [item] = action["params"]["lines"]
    assert item["product_qty"] == 20
    assert item["date_planned"][:10] == "2026-11-10"


def _replacement_evidence(plan, actions, lines, readback, *, goal, commitments=()):
    """Offline single-product comparison. Only the addon can credit observed supply."""
    facts = {"order": {"id": 228, "company_id": 1, "state": "cancel"}, "lines": lines,
             "replacement_goal": goal, "replacement": plan_to_dict(plan)}
    checks = logic.replacement_checks(facts, actions, readback)
    bought = sum(line["product_qty"] for action in actions for line in action["params"]["lines"])
    # Even if every new PO arrives on time, these units still need attribution.
    # A minimum-order surplus can cover some or all of the candidate supply.
    gap = max(0, plan.demand.quantity - plan.unmet - bought)
    return {"facts": facts, "candidate_commitments": [asdict(c) for c in commitments],
            "offers": [asdict(offer) for offer in plan.offers],
            "actions": actions, "readback": readback, "unattributed_quantity": gap,
            "checks": checks, "status": logic.acceptance_status(checks)}


def _order_readback(actions):
    """Synthetic confirmed orders, preserving each compiled action's line and date."""
    result = {}
    for index, action in enumerate(actions):
        [line] = action["params"]["lines"]
        result[f"purchase.order:new:{action['action_id']}"] = {
            "id": 31 + index, "company_id": 1, "origin": "purchase.order:228",
            "state": "purchase", "confirmed_on": TODAY.isoformat(),
            "replacement_lines": [{**line, "id": 38 + index, "uom_id": 3, "qty_received": 0}],
        }
    return result


@pytest.mark.parametrize("stock,opened,minimum,buy,gap", [
    pytest.param(0, 0, 0, 20, 0, id="new-orders-only"),
    pytest.param(4, 6, 0, 10, 10, id="stock-and-open-line"),
    pytest.param(0, 6, 18, 18, 2, id="minimum-order-surplus"),
])
@pytest.mark.parametrize("goal,state,arrival,returned,credit_net", [
    pytest.param("commitment", "purchase", None, 0, True, id="confirmed"),
    pytest.param("commitment", "draft", None, 0, False, id="draft"),
    pytest.param("receipt", "purchase", None, 0, False, id="awaiting-receipt"),
    pytest.param("receipt", "purchase", "2026-11-10", 0, True, id="received"),
    pytest.param("receipt", "purchase", "2026-11-11", 0, False, id="late"),
    pytest.param("receipt", "purchase", "2026-11-10", 1, True, id="returned-one"),
])
def test_replacement_evidence(stock, opened, minimum, buy, gap, goal, state, arrival, returned,
                              credit_net, record_testsuite_property, request) -> None:
    commitments = [OpenCommitment(227, 117, opened, 1)] if opened else []
    offer = PurchaseOffer(117, "partner:117", 5.0, lead_periods=2, min_order_quantity=minimum)
    plan = _solve(stock=stock, commitments=commitments, offers=[offer])
    actions = replacement_actions(plan, origin_ref="purchase.order:228")["actions"]
    [action] = actions
    assert plan.executable and plan.unmet == 0
    assert (plan.stock_use, plan.committed_use, action["quantity"]) == (stock, opened, buy)
    lines = [{"id": 17, "product_id": 119, "uom_id": 3, "product_qty": 20,
              "qty_received": 0, "date_planned": "2026-11-10"}]
    readback = _order_readback(actions)
    [order] = readback.values()
    order["state"] = state
    [line] = order["replacement_lines"]
    assert line["product_qty"] == buy
    if arrival:
        line.update(qty_received=buy - returned, receipts=[{"date": arrival, "quantity": buy}])

    report = _replacement_evidence(plan, actions, lines, readback, goal=goal,
                                   commitments=commitments)
    record_testsuite_property(request.node.name, json.dumps(report))
    assert report["unattributed_quantity"] == gap
    [check] = report["checks"]
    credited = buy - returned if credit_net else 0
    assert check["detail"].startswith(f"{credited} of 20 by 2026-11-10")
    assert report["status"] == ("verified" if credited == 20 else "unknown")


@pytest.mark.parametrize("duplicate", [False, True], ids=["missed-first-deadline", "duplicate-line"])
def test_replacement_evidence_across_orders(duplicate, record_testsuite_property, request) -> None:
    """Two compiled orders cannot reuse a line or repair a missed earlier deadline."""
    plan = _solve(offers=[PurchaseOffer(v, f"partner:{v}", 5, lead_periods=2,
                                        capacity_per_period=10) for v in (117, 130)])
    actions = replacement_actions(plan, origin_ref="purchase.order:228")["actions"]
    lines = [{"id": 17, "product_id": 119, "uom_id": 3, "product_qty": 12,
              "qty_received": 0, "date_planned": "2026-11-10"},
             {"id": 18, "product_id": 119, "uom_id": 3, "product_qty": 8,
              "qty_received": 0, "date_planned": "2026-11-11"}]
    readback = _order_readback(actions)
    first, second = readback.values()
    if duplicate:
        second["replacement_lines"] = first["replacement_lines"]
    else:
        second["replacement_lines"][0]["date_planned"] = "2026-11-11"

    report = _replacement_evidence(plan, actions, lines, readback, goal="commitment")
    record_testsuite_property(request.node.name, json.dumps(report))
    assert report["unattributed_quantity"] == 0
    assert report["status"] == "unknown"
    if duplicate:
        [check] = report["checks"]
        assert check["code"] == "replacement_commitment:line_binding"
    else:
        assert [(c["due"], c["status"]) for c in report["checks"]] == [
            ("2026-11-10", "unknown"), ("2026-11-11", "pass")]
