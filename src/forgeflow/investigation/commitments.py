"""Resolve open purchase commitments from the trusted event and visible source records."""
from __future__ import annotations

from .cases import require
from .event import _entities, bind_event
from .evidence import supply_products
from .sources import related


def commitments(source, contract, event):
    """Return live, in-scope open purchase lines and the event binding for each."""
    data = contract.payload()
    vendor = data["disruption"]["vendor_ref"]
    suppliers = [r for r in _entities(source, "supplier", vendor) if r["fields"]["ref"] == vendor]
    targets = [
        r
        for r in _entities(source, "product", data["product_code"])
        if r["fields"]["default_code"] == data["product_code"]
    ]
    require(len(suppliers) == len(targets) == 1, "review_subject_unproven")
    supplier = suppliers[0]
    products = supply_products(source, targets[0], lambda _: None)
    orders = {}
    for demand in related(source, "product", targets[0]["id"]):
        if demand["entity"] != "sales_order_line":
            continue
        fields = demand["fields"]
        order_id = fields["order_id"]
        if (
            int(order_id) not in data["sales_order_ids"]
            or fields["quantity"] <= fields["delivered_quantity"]
            or fields["product_id"] != targets[0]["id"]
        ):
            continue
        headers = source.query("record", {"entity": "sales_order", "id": order_id})["records"]
        if headers and headers[0]["fields"]["state"] == "sale":
            orders[order_id] = headers[0]["fields"]["name"]
    rows = []
    for po in related(source, "supplier", supplier["id"]):
        if po["entity"] != "purchase_order" or po["fields"]["state"] not in {"purchase", "done"}:
            continue
        for line in related(source, "purchase_order", po["id"]):
            f = line["fields"]
            if line["entity"] != "purchase_order_line" or f["product_id"] not in products:
                continue
            if f["quantity"] <= f["received_quantity"]:
                continue
            product = products[f["product_id"]]
            error = bind_event(event, source, supplier, po, product, lambda _: None)
            if error in {None, "event_supply_ambiguous"}:
                rows.append(
                    {
                        "purchase_order_id": po["id"],
                        "purchase_line_id": line["id"],
                        "product_id": product["id"],
                        "supplier_id": supplier["id"],
                        "name": po["fields"]["name"],
                        "product": product["fields"]["default_code"],
                        "binding": error,
                        "target_orders": orders,
                    }
                )
    return sorted(rows, key=lambda r: int(r["purchase_line_id"]))
