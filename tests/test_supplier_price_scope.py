"""Recovery uses prices for the exact variant and the current inquiry date."""
from __future__ import annotations

from datetime import date

import pytest

from forgeflow.integrations.odoo20.adapter import Odoo20Adapter, Odoo20Config
from forgeflow.integrations.odoo20.procurement import (
    ProcurementError,
    _offers,
    collect_replacement_case,
    collect_replacement_cases,
)
from forgeflow.superagent.manufacturing import _offer

AS_OF = date(2026, 11, 10)
PRODUCT = {"id": 42, "product_tmpl_id": [7, "Relay"],
           "name": "24 V relay", "uom_id": [1, "Units"], "is_storable": False}


def price(**values):
    return {"id": 1, "partner_id": [10, "Supplier"],
            "product_tmpl_id": [7, "Relay"], "product_id": False,
            "price": 8.0, "min_qty": 0, "delay": 0,
            "currency_id": [1, "USD"], "company_id": [1, "Company"],
            "date_start": False, "date_end": False, **values}


class Prices:
    """Project requested fields, like XML-RPC, so omitted fields cannot pass."""

    def __init__(self, rows):
        self.rows = rows
        self.requests = []

    def search_read(self, model, domain, fields, limit=100, **kwargs):
        self.requests.append((model, domain, fields))
        if model == "product.supplierinfo":
            return [{key: row[key] for key in fields if key in row} for row in self.rows]
        if model == "res.currency":
            return [{"id": domain[0][2], "name": "EUR" if domain[0][2] == 2 else "USD"}]
        if model == "purchase.order":
            return [{"id": 5, "name": "P5", "state": "cancel", "company_id": [1, "Co"],
                     "currency_id": [1, "USD"], "date_planned": "2024-01-15 09:00:00"}]
        if model == "purchase.order.line":
            if domain == [("order_id", "=", 5)]:
                return [{"id": 8, "product_id": [42, "Relay"], "product_qty": 3,
                         "qty_received": 0, "uom_id": [1, "Units"], "date_planned": "2024-01-15 09:00:00"}]
            return []
        if model == "product.product":
            return [PRODUCT]
        return []


def selected(kind, rows, **kwargs):
    adapter = Prices(rows)
    if kind == "purchase":
        return [row.supplier_id for row in _offers(adapter, PRODUCT, 1, "USD", **kwargs)]
    result = _offer(adapter, PRODUCT, 1, "USD", **kwargs)
    return [result["partner_id"]] if result else []


@pytest.mark.parametrize("kind", ["purchase", "manufacturing"])
@pytest.mark.parametrize("fields", [
    {"product_id": [99, "12 V relay"]},
    {"date_end": "2026-11-09"},
    {"date_start": "2026-11-11"},
    {"date_start": "bad-date"},
    {"date_end": "bad-date"},
    {"company_id": [2, "Other company"]},
])
def test_inapplicable_cheap_price_cannot_win(kind, fields):
    assert selected(kind, [price(price=1.0, **fields),
                           price(id=2, partner_id=[20, "Current supplier"],
                                 product_id=[42, "24 V relay"], price=9.0)],
                    as_of=AS_OF) == [20]


@pytest.mark.parametrize("kind", ["purchase", "manufacturing"])
@pytest.mark.parametrize("fields", [
    {},
    {"product_id": [42, "24 V relay"]},
    {"date_start": "2026-11-10", "date_end": "2026-11-10"},
    {"company_id": False, "date_start": "2026-01-01"},
])
def test_generic_and_exact_variant_prices_include_both_validity_endpoints(kind, fields):
    assert selected(kind, [price(**fields)], as_of=AS_OF) == [10]


def test_replacement_collection_uses_its_snapshot_date_not_the_wall_clock():
    adapter = Prices([
        price(id=2, partner_id=[11, "Wrong variant"], product_id=[99, "12 V"], price=1.0),
        price(id=3, partner_id=[12, "Expired price"], date_end="2024-01-09", price=2.0),
        price(date_start="2024-01-01", date_end="2024-01-31"),
    ])
    case = collect_replacement_case(adapter, order_id=5, today=date(2024, 1, 10))
    assert len(case.offers) == 1
    plan = case.planner().solve()
    assert plan.executable
    assert plan.buy_by_supplier() == {"partner:10": 3}
    assert plan.cost == pytest.approx(24.0)


def test_no_applicable_purchase_prices_produces_a_shortfall():
    adapter = Prices([price(date_end="2024-01-09")])
    case = collect_replacement_case(adapter, order_id=5, today=date(2024, 1, 10))
    plan = case.planner().solve()
    assert plan.unmet == 3
    assert not plan.executable


class OrderLines(Prices):
    def __init__(self, lines, incoming=()):
        super().__init__([price()])
        self.lines, self.incoming = lines, incoming

    def search_read(self, model, domain, fields, limit=100, **kwargs):
        if model == "purchase.order.line":
            rows = self.lines if domain == [("order_id", "=", 5)] else self.incoming
            offset = kwargs.get("offset", 0)
            return [{key: row[key] for key in fields if key in row} for row in rows[offset:offset + limit]]
        if model == "product.product":
            return [{**PRODUCT, "id": domain[0][2]}]
        return super().search_read(model, domain, fields, limit=limit, **kwargs)


def purchase_line(line_id, product, ordered, received, **fields):
    return {"id": line_id, "product_id": [product, str(product)], "uom_id": [1, "Units"],
            "product_qty": ordered, "qty_received": received,
            "date_planned": "2024-01-15 09:00:00", **fields}


def test_replacement_orders_only_remaining_lines_and_excludes_received_products():
    adapter = OrderLines([
        purchase_line(1, 42, 10, 4),
        purchase_line(2, 42, 2, 5, date_planned="2024-01-11 09:00:00"),
        purchase_line(3, 43, 3, 3),
        {"id": 4, "display_type": "line_note", "product_id": False},
    ])
    cases = collect_replacement_cases(adapter, order_id=5, today=date(2024, 1, 10))
    assert len(cases) == 1
    case = cases[0]
    assert (case.product["id"], case.required_quantity, case.due_date) == (42, 6, date(2024, 1, 15))
    assert case.planner().solve().buy_by_supplier() == {"partner:10": 6}
    with pytest.raises(ProcurementError, match="commitment_not_replaceable"):
        collect_replacement_case(adapter, order_id=5, product_id=43)
    with pytest.raises(ProcurementError, match="commitment_not_replaceable"):
        collect_replacement_cases(OrderLines([purchase_line(1, 42, 10, 10)]), order_id=5)


@pytest.mark.parametrize("ordered,received,fields,code", [
    (-1, 0, {}, "commitment_quantity_invalid"),
    (10, -1, {}, "commitment_quantity_invalid"),
    (10, None, {}, "commitment_quantity_invalid"),
    (float("nan"), 0, {}, "commitment_quantity_invalid"),
    (10, 0, {"uom_id": [2, "Boxes"]}, "replacement_unit_mismatch"),
    (10, 0, {"uom_id": False}, "replacement_unit_mismatch"),
    (10, 0, {"uom_id": 1.5}, "replacement_unit_mismatch"),
    (10, 0.4, {}, "replacement_fractional_quantity_unsupported"),
])
def test_unsupported_source_quantities_stop_before_solving(ordered, received, fields, code):
    adapter = OrderLines([purchase_line(1, 42, ordered, received, **fields)])
    with pytest.raises(ProcurementError, match=code):
        collect_replacement_cases(adapter, order_id=5)


def test_collector_and_review_share_the_complete_purchase_line_limit():
    lines = [purchase_line(i, 42, 1, 1) for i in range(1, 500)]
    lines.append(purchase_line(500, 42, 3, 1))
    assert collect_replacement_cases(OrderLines(lines), order_id=5)[0].required_quantity == 2
    lines.append(purchase_line(501, 42, 1, 0))
    with pytest.raises(ProcurementError, match="purchase_order_lines_incomplete"):
        collect_replacement_cases(OrderLines(lines), order_id=5)


def test_partial_receipts_can_sum_to_exact_whole_units_and_incoming_units_must_match():
    rows = [purchase_line(1, 42, 1.9, 1.1), purchase_line(2, 42, 1.2, 1)]
    assert collect_replacement_cases(OrderLines(rows), order_id=5)[0].required_quantity == 1
    for changes, code in [({"uom_id": [2, "Boxes"]}, "replacement_unit_mismatch"),
                          ({"qty_received": 0.5}, "replacement_fractional_quantity_unsupported")]:
        incoming = {**purchase_line(3, 42, 1, 0, order_id=[10, "PO"]), **changes}
        with pytest.raises(ProcurementError, match=code):
            collect_replacement_cases(OrderLines(rows, [incoming]), order_id=5, today=date(2024, 1, 10))


def test_no_applicable_component_prices_returns_no_manufacturing_offer():
    assert _offer(Prices([price(date_end="2026-11-09")]), PRODUCT, 1, "USD",
                  as_of=AS_OF) is None


def test_real_adapter_keeps_offer_identity_validity_and_currency_fields():
    observed = []

    class Models:
        def execute_kw(self, database, uid, password, model, method, args, kwargs):
            observed.append((model, args, kwargs))
            if model == "product.supplierinfo":
                row = price(currency_id=[2, "EUR"])
                return [{key: row[key] for key in kwargs["fields"] if key in row}]
            if model == "res.currency":
                return [{"id": 2, "name": "EUR"}]
            return []

    adapter = Odoo20Adapter(Odoo20Config("http://odoo", "db", "user", "test"))
    adapter._models = lambda: Models()
    adapter._authenticate = lambda: 1
    with pytest.raises(ProcurementError, match="supplier_offer_currency_mismatch"):
        _offers(adapter, PRODUCT, 1, "USD", as_of=AS_OF)
    model, args, kwargs = observed[0]
    assert model == "product.supplierinfo"
    assert {"product_id", "date_start", "date_end", "currency_id"} <= set(kwargs["fields"])
    assert ("product_id", "=", 42) in args[0]
    assert ("date_start", "<=", "2026-11-10") in args[0]
    assert ("date_end", ">=", "2026-11-10") in args[0]


@pytest.mark.parametrize("kind", ["purchase", "manufacturing"])
def test_an_expired_foreign_currency_price_does_not_block_a_current_price(kind):
    assert selected(kind, [price(currency_id=[2, "EUR"], date_end="2026-11-09"),
                           price(id=2, partner_id=[20, "Current supplier"])],
                    as_of=AS_OF) == [20]
