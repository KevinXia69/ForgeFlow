"""Read the facts a replacement plan is allowed to rely on from Odoo 20.

The collector is deliberately read-only and small: a cancelled purchase order,
its lines, the supplier offers that exist for the product, stock on hand and the
open commitments that can still cover part of the loss.  Anything it cannot read
is reported as missing rather than assumed -- the planner then reports a
shortfall instead of inventing supply.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from ...planning.replacement import (
    OpenCommitment,
    Period,
    PurchaseOffer,
    ReplacementDemand,
    ReplacementPlanner,
    parse_odoo_datetime,
    periods_until,
)
from .adapter import currency_name, relation_id
from .resolver import read_purchase_order_lines
from .supplier_prices import applicable_supplier_prices

#: Purchase-line states that still represent a commitment.
OPEN_LINE_STATES = ("draft", "sent", "purchase", "to approve")


class ProcurementError(ValueError):
    """A bounded, machine-readable refusal."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ReplacementCase:
    """The read-only Odoo facts a replacement decision may use."""

    order: dict[str, Any]
    line: dict[str, Any]
    product: dict[str, Any]
    company_id: int
    currency: str
    unit: str
    required_quantity: int
    due_date: date
    stock: int
    commitments: tuple[OpenCommitment, ...]
    offers: tuple[PurchaseOffer, ...]
    today: date
    periods: tuple[Period, ...]
    due_period: int

    def planner(self, *, time_limit_seconds: float = 10.0) -> ReplacementPlanner:
        return ReplacementPlanner(
            periods=list(self.periods),
            demand=ReplacementDemand(
                product_id=int(self.product["id"]),
                product_code=str(self.product.get("default_code")
                                 or self.product.get("name") or self.product["id"]),
                quantity=int(self.required_quantity),
                due_period=int(self.due_period),
                origin_refs=({"model": "purchase.order",
                              "id": int(self.order["id"])},),
            ),
            stock=int(self.stock),
            commitments=list(self.commitments),
            offers=list(self.offers),
            time_limit_seconds=time_limit_seconds,
        )


def _as_date(value: Any) -> date | None:
    parsed = parse_odoo_datetime(value)
    return parsed.date() if parsed else None


def _quantity(value) -> Decimal:
    if type(value) not in (float, int):
        raise ProcurementError("commitment_quantity_invalid")
    quantity = Decimal(str(value))
    if not quantity.is_finite() or quantity < 0:
        raise ProcurementError("commitment_quantity_invalid")
    return quantity


def _whole_units(quantity: Decimal) -> int:
    if quantity != quantity.to_integral_value():
        raise ProcurementError("replacement_fractional_quantity_unsupported")
    return int(quantity)


def _unit_id(value) -> int:
    if isinstance(value, (list, tuple)) and value:
        value = value[0]
    if type(value) is not int or value <= 0:
        raise ProcurementError("replacement_unit_mismatch")
    return value


def _remaining(line: dict[str, Any]) -> Decimal:
    # An over-receipt on one line does not discharge a different commitment.
    return max(Decimal(0), _quantity(line.get("product_qty")) - _quantity(line.get("qty_received")))


def _order_lines(adapter, order_id: int):
    orders = adapter.search_read(
        "purchase.order", [("id", "=", order_id)],
        ["id", "name", "state", "partner_id", "company_id", "date_planned",
         "date_order", "currency_id"], limit=1)
    if not orders:
        raise ProcurementError("purchase_order_not_found")
    lines, completeness = read_purchase_order_lines(adapter, order_id)
    return orders[0], _group_order_lines(lines, complete=completeness["complete"])


def _group_order_lines(lines, *, complete):
    by_product = {}
    if not complete:
        raise ProcurementError("purchase_order_lines_incomplete")
    line_ids = [line.get("id") for line in lines]
    if not all(line_ids) or len(set(line_ids)) != len(line_ids):
        raise ProcurementError("purchase_order_lines_incomplete")
    for line in lines:
        if line.get("display_type") in {"line_section", "line_note"} and not line.get("product_id"):
            continue
        pid = relation_id(line.get("product_id"))
        if not pid:
            raise ProcurementError("purchase_line_product_missing")
        by_product.setdefault(pid, []).append(line)
    if not by_product:
        raise ProcurementError("purchase_order_has_no_lines")
    return by_product


def _replacement_case(adapter, order, lines, product_id: int, moment: date):
    rows = adapter.search_read(
        "product.product", [("id", "=", product_id)],
        ["id", "name", "default_code", "product_tmpl_id", "type", "is_storable",
         "uom_id"], limit=1)
    if not rows:
        raise ProcurementError("product_not_found")
    product = rows[0]
    company_id = relation_id(order.get("company_id"))
    currency = currency_name(adapter, order.get("currency_id"), company_id)

    unit = product.get("uom_id")
    if not isinstance(unit, (list, tuple)) or len(unit) != 2 or not unit[1]:
        raise ProcurementError("replacement_unit_mismatch")
    unit_id = _unit_id(unit)
    required = Decimal(0)
    outstanding = []
    for item in lines:
        if _unit_id(item.get("uom_id")) != unit_id:
            raise ProcurementError("replacement_unit_mismatch")
        remaining = _remaining(item)
        if order.get("state") != "cancel" and item["qty_received"] > 0:
            raise ProcurementError("commitment_partially_received")
        if remaining:
            required += remaining
            outstanding.append(item)
    if order.get("state") == "done":
        raise ProcurementError("commitment_not_replaceable")
    if not outstanding:
        return None
    quantity = _whole_units(required)

    # A fully received, earlier line does not set the remaining delivery deadline.
    def due_date(item):
        return _as_date(item.get("date_planned")) or _as_date(order.get("date_planned")) or moment

    line = min(outstanding, key=due_date)
    due = due_date(line)
    due = max(due, moment)
    periods = periods_until(moment, due)
    due_period = max(0, (due - moment).days)

    stock = _stock_on_hand(adapter, product, company_id)
    commitments = _open_commitments(adapter, product_id, company_id, int(order["id"]),
                                    moment, due_period, unit_id)
    offers = _offers(adapter, product, company_id, currency, as_of=moment)
    return ReplacementCase(
        order=order, line=line, product=product, company_id=company_id,
        currency=currency, unit=str(unit[1]), required_quantity=quantity,
        due_date=due, stock=stock, commitments=commitments, offers=offers,
        today=moment, periods=tuple(periods), due_period=due_period)


def _stock_on_hand(adapter, product: dict[str, Any], company_id: int) -> int:
    if not product.get("is_storable"):
        # A consumable is not stock-managed; reporting a stock figure for it
        # would be an invented fact.
        return 0
    quants = adapter.search_read(
        "stock.quant", [("product_id", "=", int(product["id"]))],
        ["quantity", "reserved_quantity", "location_id", "company_id"], limit=500)
    location_ids = {relation_id(row.get("location_id")) for row in quants}
    location_ids.discard(0)
    usages = {}
    if location_ids:
        for row in adapter.search_read(
                "stock.location", [("id", "in", sorted(location_ids))],
                ["id", "usage"], limit=500):
            usages[int(row["id"])] = str(row.get("usage") or "")
    total = Decimal(0)
    for row in quants:
        if company_id and row.get("company_id") and (
                relation_id(row.get("company_id")) != company_id):
            continue
        if usages and usages.get(relation_id(row.get("location_id"))) != "internal":
            continue
        available = _quantity(row.get("quantity")) - _quantity(row.get("reserved_quantity"))
        total += max(0, available)
    return _whole_units(total)


def collect_replacement_case(adapter, *, order_id: int,
                             today: date | None = None,
                             product_id: int | None = None) -> ReplacementCase:
    """Collect an outstanding commitment for a single product."""
    order, groups = _order_lines(adapter, int(order_id))
    if product_id is None:
        if len(groups) != 1:
            raise ProcurementError("multi_product_commitment_unsupported")
        product_id = next(iter(groups))
    product_id = int(product_id)
    if product_id not in groups:
        raise ProcurementError("purchase_order_has_no_lines")
    case = _replacement_case(adapter, order, groups[product_id], product_id,
                             today or datetime.now(UTC).date())
    if case is None:
        raise ProcurementError("commitment_not_replaceable")
    return case


def collect_replacement_cases(adapter, *, order_id: int, today: date | None = None,
                              snapshot: dict | None = None) -> tuple[ReplacementCase, ...]:
    """Collect the remaining line quantities on one order read, grouped by product."""
    if snapshot is None:
        order, groups = _order_lines(adapter, int(order_id))
    else:
        order = snapshot["order"]
        if order["id"] != order_id:
            raise ProcurementError("purchase_order_not_found")
        groups = _group_order_lines(snapshot["lines"], complete=snapshot["completeness"]["lines_complete"])
    moment = today or datetime.now(UTC).date()
    cases = []
    for product_id, lines in groups.items():
        case = _replacement_case(adapter, order, lines, product_id, moment)
        if case is not None:
            cases.append(case)
    if not cases:
        raise ProcurementError("commitment_not_replaceable")
    return tuple(cases)


def _open_commitments(adapter, product_id: int, company_id: int, order_id: int,
                      today: date, due_period: int, unit_id: int) -> tuple[OpenCommitment, ...]:
    domain: list[Any] = [("product_id", "=", product_id),
                         ("state", "in", list(OPEN_LINE_STATES))]
    if company_id:
        domain.append(("company_id", "=", company_id))
    rows = adapter.search_read(
        "purchase.order.line", domain,
        ["id", "order_id", "uom_id", "product_qty", "qty_received", "price_unit",
         "date_planned"], limit=200)
    result = []
    for row in rows:
        if relation_id(row.get("order_id")) == int(order_id):
            continue
        arrival = _as_date(row.get("date_planned"))
        if arrival is None:
            continue
        available_period = max(0, (arrival - today).days)
        if available_period > due_period:
            continue
        # Received units are already in stock; counting the full ordered
        # quantity would double-count them against the same demand.
        if _unit_id(row.get("uom_id")) != unit_id:
            raise ProcurementError("replacement_unit_mismatch")
        quantity = _whole_units(_remaining(row))
        if quantity <= 0:
            continue
        result.append(OpenCommitment(
            line_id=int(row["id"]), partner_id=0, quantity=quantity,
            available_period=available_period,
            unit_price=float(row.get("price_unit") or 0)))
    return tuple(result)


def _offers(adapter, product: dict[str, Any], company_id: int,
            currency: str, *, as_of: date | None = None) -> tuple[PurchaseOffer, ...]:
    rows = applicable_supplier_prices(
        adapter, product, company_id, as_of=as_of or datetime.now(UTC).date())
    offers = []
    for row in rows:
        partner = relation_id(row.get("partner_id"))
        if partner <= 0:
            continue
        row_company = relation_id(row.get("company_id"))
        if row_company and company_id and row_company != company_id:
            continue
        offer_currency = currency_name(adapter, row.get("currency_id"), company_id)
        if currency and offer_currency and offer_currency != currency:
            # The planner compares offer prices directly; silently treating a
            # foreign-currency quote as the order currency would be wrong.
            raise ProcurementError("supplier_offer_currency_mismatch")
        price = float(row.get("price") or 0)
        if price <= 0:
            # A zero or missing price is not an offer: publishing it would make a
            # free purchase look cheapest.
            continue
        delay = row.get("delay")
        lead = int(delay) if isinstance(delay, (int, float)) and delay >= 0 else 0
        offers.append(PurchaseOffer(
            supplier_id=partner, supplier_ref=f"partner:{partner}", price=price,
            currency=offer_currency or currency,
            min_order_quantity=_whole_units(_quantity(row.get("min_qty", 0))),
            capacity_per_period=None, lead_periods=lead))
    return tuple(offers)
