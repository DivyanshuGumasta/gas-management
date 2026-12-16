"""Reports API. Monetary DB values are paise; API monetary values are rupee strings."""
from collections import defaultdict
from datetime import date, timedelta
from io import BytesIO

from flask import jsonify, request, send_file

from db import get_db
from money import to_rupees
from . import api_bp
from .business import business_dict
from .receipt_allocation import customer_allocation_map
from .util import ApiError
from .mode_stock import visible_catalog_row

# Same sales-value rule used by api/dashboard.py.
SALES_VALUE_SQL = """CASE
 WHEN COALESCE(s.taxable_paise,0)=0 AND NOT EXISTS(
   SELECT 1 FROM sale_lines l WHERE l.sale_id=s.id
 ) THEN s.total_paise
 ELSE COALESCE(s.taxable_paise,0)+COALESCE(s.gst_paise,0)
END"""


def _parse_date(raw, field):
    try:
        value = date.fromisoformat(str(raw))
    except (TypeError, ValueError):
        raise ApiError(f"Enter a valid {field} date (YYYY-MM-DD).", field=field)
    if value > date.today() or value.year < 2000:
        raise ApiError(f"Enter a valid {field} date.", field=field)
    return value


def _period_bounds(db, args):
    today = date.today()
    key = (args.get("period") or "month").strip().lower()
    if key == "today":
        start, end, label = today, today, "Today"
    elif key == "7d":
        start, end, label = today - timedelta(days=6), today, "Last 7 days"
    elif key == "month":
        start, end, label = today.replace(day=1), today, today.strftime("%B %Y")
    elif key == "all":
        row = db.execute(
            "SELECT MIN(day) FROM (SELECT sale_date day FROM sales WHERE status='active' "
            "UNION ALL SELECT payment_date FROM payments WHERE status='active' "
            "UNION ALL SELECT purchase_date FROM purchases WHERE status='active' "
            "UNION ALL SELECT payment_date FROM supplier_payments WHERE status='active' "
            "UNION ALL SELECT substr(created_at,1,10) FROM customers)"
        ).fetchone()
        start = _parse_date(row[0], "from") if row and row[0] else today
        end, label = today, "All time"
    elif key == "custom":
        if not args.get("from") or not args.get("to"):
            raise ApiError("Choose both a start date and an end date.", field="from")
        start, end = _parse_date(args.get("from"), "from"), _parse_date(args.get("to"), "to")
        if start > end:
            raise ApiError("The start date must be on or before the end date.", field="from")
        label = f"{start:%d %b %Y} – {end:%d %b %Y}"
    else:
        raise ApiError("Choose Today, Last 7 days, This month, All, or Custom.", field="period")
    elapsed_end = min(end, today)
    days = max(1, (elapsed_end - start).days + 1)
    return {"key": key, "label": label, "from": start.isoformat(), "to": end.isoformat(),
            "days": days, "start_date": start, "end_date": end}


def _chart_series(db, period):
    rows = db.execute(
        f"SELECT s.sale_date day,COALESCE(SUM({SALES_VALUE_SQL}),0) total FROM sales s "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? GROUP BY s.sale_date",
        (period["from"], period["to"]),
    ).fetchall()
    values = {r["day"]: int(r["total"] or 0) for r in rows}
    first, last = period["start_date"], period["end_date"]
    span = (last - first).days + 1
    result = []
    if span <= 31:
        current = first
        while current <= last:
            amount = values.get(current.isoformat(), 0)
            result.append({"date": current.isoformat(), "label": current.strftime("%d %b"),
                           "total": to_rupees(amount), "_paise": amount})
            current += timedelta(days=1)
        return result

    # Build buckets by visiting every date. Advancing one day at a time avoids
    # skipping dates when a custom range begins in the middle of a week.
    monthly = span > 366
    buckets = {}
    current = first
    while current <= last:
        if monthly:
            key = current.replace(day=1)
            label = key.strftime("%b %Y")
        else:
            key = current - timedelta(days=current.weekday())
            b_start, b_end = max(first, key), min(last, key + timedelta(days=6))
            label = f"{b_start:%d %b} – {b_end:%d %b}"
        slot = buckets.setdefault(key.isoformat(), {"date": key.isoformat(), "label": label, "_paise": 0})
        slot["_paise"] += values.get(current.isoformat(), 0)
        current += timedelta(days=1)
    for slot in buckets.values():
        slot["total"] = to_rupees(slot["_paise"])
        result.append(slot)
    return result


def _sales_costs(db, start, end):
    """Return sale FIFO costs, estimated fallback units and uncosted units."""
    rows = db.execute(
        "SELECT lc.ref_id sale_id,lc.cylinder_type_id,SUM(lc.qty) qty,"
        "SUM(lc.qty*lc.unit_cost_paise) cost,"
        "SUM(CASE WHEN COALESCE(lc.unit_cost_paise,0)=0 THEN lc.qty ELSE 0 END) uncosted_qty "
        "FROM lot_consumptions lc JOIN sales s ON s.id=lc.ref_id "
        "WHERE lc.ref_type='sale' AND lc.status='active' AND s.status='active' "
        "AND s.sale_date BETWEEN ? AND ? GROUP BY lc.ref_id,lc.cylinder_type_id",
        (start, end),
    ).fetchall()
    recorded = {
        (r["sale_id"], r["cylinder_type_id"]):
            (int(r["qty"] or 0), int(r["cost"] or 0), int(r["uncosted_qty"] or 0))
        for r in rows
    }
    expected = defaultdict(int)
    for r in db.execute(
        "SELECT s.id sale_id,sl.cylinder_type_id,SUM(sl.qty_milli)/1000 qty FROM sales s "
        "JOIN sale_lines sl ON sl.sale_id=s.id WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? "
        "AND sl.kind='product' AND sl.action IN ('refill','new_full') AND sl.cylinder_type_id IS NOT NULL "
        "GROUP BY s.id,sl.cylinder_type_id", (start, end)):
        expected[(r["sale_id"], r["cylinder_type_id"])] += int(r["qty"] or 0)
    # Pre-v0.6 invoices have sale_items, but no sale_lines snapshot.
    for r in db.execute(
        "SELECT s.id sale_id,si.cylinder_type_id,SUM(si.qty_out) qty FROM sales s "
        "JOIN sale_items si ON si.sale_id=s.id WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? "
        "AND NOT EXISTS(SELECT 1 FROM sale_lines sl WHERE sl.sale_id=s.id) "
        "GROUP BY s.id,si.cylinder_type_id", (start, end)):
        expected[(r["sale_id"], r["cylinder_type_id"])] += int(r["qty"] or 0)
    prices = {r["id"]: int(r["purchase_price_paise"] or 0)
              for r in db.execute("SELECT id,purchase_price_paise FROM cylinder_types")}
    costs, fallback_units = defaultdict(int), 0
    fallback_by_sale = defaultdict(int)
    uncosted_by_sale = defaultdict(int)
    for key, qty in expected.items():
        got_qty, got_cost, zero_cost_qty = recorded.get(key, (0, 0, 0))
        costs[key] += got_cost
        # A persisted zero-cost consumption often means an old stock layer had no
        # acquisition value saved. Use today's purchase rate as a disclosed estimate.
        if zero_cost_qty:
            unit_cost = prices.get(key[1], 0)
            costs[key] += zero_cost_qty * unit_cost
            fallback_units += zero_cost_qty
            fallback_by_sale[key] += zero_cost_qty
            if unit_cost <= 0:
                uncosted_by_sale[key] += zero_cost_qty
        missing = max(0, qty - got_qty)
        if missing:
            unit_cost = prices.get(key[1], 0)
            costs[key] += missing * unit_cost
            fallback_units += missing
            fallback_by_sale[key] += missing
            if unit_cost <= 0:
                uncosted_by_sale[key] += missing
    for key, (_qty, amount, zero_cost_qty) in recorded.items():
        if key not in expected:
            costs[key] += amount
            if zero_cost_qty:
                unit_cost = prices.get(key[1], 0)
                costs[key] += zero_cost_qty * unit_cost
                fallback_units += zero_cost_qty
                fallback_by_sale[key] += zero_cost_qty
                if unit_cost <= 0:
                    uncosted_by_sale[key] += zero_cost_qty
    return (costs, fallback_units, sum(uncosted_by_sale.values()),
            dict(uncosted_by_sale), dict(fallback_by_sale))


def _paise_for_quantity(qty_milli, unit_cost_paise):
    """Round a milli-unit quantity multiplied by a paise-per-unit rate."""
    return (int(qty_milli) * int(unit_cost_paise) + 500) // 1000


def _catalog_inventory_costing(db, start, end):
    """Rebuild catalogue-item FIFO from purchase, sale and adjustment movements.

    Purchase line rates and positive stock-adjustment cost snapshots form FIFO layers.
    Older opening/adjustment rows without a saved cost and any stock shortfall use the
    currently saved purchase rate and are explicitly marked as estimated.
    """
    item_rows = db.execute(
        "SELECT id,name,unit,purchase_price_paise,stock_qty_milli FROM catalog_items"
    ).fetchall()
    item_rows = [visible_catalog_row(db, r) for r in item_rows]
    items = {int(r["id"]): {
        "name": r["name"], "unit": r["unit"],
        "purchase_price": int(r["purchase_price_paise"] or 0),
        "stock_qty": int(r["stock_qty_milli"] or 0),
    } for r in item_rows}
    events = []

    # Purchases: exact invoice-line rates are retained in purchase_catalog_items.
    for r in db.execute(
        "SELECT m.id,m.item_id,m.quantity_delta_milli,m.moved_at,p.purchase_date,p.created_at,"
        "p.number purchase_number,su.name supplier_name,pci.rate_paise,pci.item_name "
        "FROM catalog_stock_movements m JOIN purchases p ON p.id=m.purchase_id "
        "LEFT JOIN suppliers su ON su.id=p.supplier_id "
        "LEFT JOIN purchase_catalog_items pci ON pci.purchase_id=p.id AND pci.item_id=m.item_id "
        "WHERE p.status='active' AND m.quantity_delta_milli>0"
    ):
        iid = int(r["item_id"])
        if iid not in items:
            continue
        created_time = (r["created_at"] or "")[11:19] or "00:00:00"
        event_day = r["purchase_date"] or (r["moved_at"] or "")[:10]
        fallback = r["rate_paise"] is None
        unit_cost = int(r["rate_paise"] if r["rate_paise"] is not None else items[iid]["purchase_price"])
        events.append({
            "at": f"{event_day} {created_time}", "priority": 0, "id": int(r["id"]),
            "kind": "purchase", "item_id": iid, "qty": int(r["quantity_delta_milli"] or 0),
            "unit_cost": unit_cost, "fallback": fallback,
            "date": event_day, "reference": r["purchase_number"],
            "name": r["item_name"] or items[iid]["name"],
            "supplier": r["supplier_name"],
        })

    # Opening stock and manual increases/decreases.
    for r in db.execute(
        "SELECT a.id,a.item_id,a.moved_at,a.kind,a.quantity_delta_milli,a.unit_cost_paise,a.note,"
        "i.name,i.unit,i.purchase_price_paise FROM catalog_adjustments a "
        "JOIN catalog_items i ON i.id=a.item_id"
    ):
        iid = int(r["item_id"])
        qty = int(r["quantity_delta_milli"] or 0)
        if iid not in items or qty == 0:
            continue
        fallback = r["unit_cost_paise"] is None or int(r["unit_cost_paise"] or 0) <= 0
        unit_cost = int(r["unit_cost_paise"] or 0)
        if fallback:
            unit_cost = int(r["purchase_price_paise"] or 0)
        events.append({
            "at": r["moved_at"] or "", "priority": 1, "id": int(r["id"]),
            "kind": "adjustment", "item_id": iid, "qty": qty,
            "unit_cost": unit_cost, "fallback": fallback,
            "date": (r["moved_at"] or "")[:10], "reference": r["note"] or "Stock adjustment",
            "name": r["name"], "unit": r["unit"],
        })

    # Sale movements have exact quantities and can be joined back to invoice snapshots.
    for r in db.execute(
        "SELECT MIN(m.id) id,m.sale_id,m.item_id,MAX(m.moved_at) moved_at,SUM(m.quantity_delta_milli) quantity_delta_milli,"
        "m.kind movement_kind,s.sale_date,s.cancelled_at,s.created_at,s.status sale_status,s.number sale_number,"
        "c.name customer_name,i.name item_name,i.unit "
        "FROM catalog_sale_movements m JOIN sales s ON s.id=m.sale_id "
        "JOIN catalog_items i ON i.id=m.item_id LEFT JOIN customers c ON c.id=s.customer_id "
        "WHERE m.kind IN ('sale','sale_cancel') GROUP BY m.sale_id,m.item_id,m.kind"
    ):
        iid = int(r["item_id"])
        if iid not in items:
            continue
        created_time = (r["created_at"] or "")[11:19] or "00:00:00"
        if r["movement_kind"] == "sale_cancel":
            event_day = (r["cancelled_at"] or r["moved_at"] or "")[:10]
            event_kind = "sale_cancel"
            event_qty = abs(int(r["quantity_delta_milli"] or 0))
        else:
            event_day = r["sale_date"] or (r["moved_at"] or "")[:10]
            event_kind = "sale"
            event_qty = abs(int(r["quantity_delta_milli"] or 0))
        events.append({
            "at": f"{event_day} {created_time}", "priority": 2 if event_kind == "sale" else 3,
            "id": int(r["id"]), "kind": event_kind, "item_id": iid, "qty": event_qty,
            "date": event_day, "sale_id": int(r["sale_id"]),
            "sale_active": r["sale_status"] == "active",
            "sale_number": r["sale_number"], "customer": r["customer_name"],
            "name": r["item_name"], "unit": r["unit"],
        })

    # Compatibility for any older item invoice snapshots whose movement row is absent.
    for r in db.execute(
        "SELECT sl.id,sl.sale_id,sl.item_id,sl.qty_milli,s.sale_date,s.created_at,s.number sale_number,"
        "c.name customer_name,i.name item_name,i.unit FROM sale_lines sl "
        "JOIN sales s ON s.id=sl.sale_id JOIN catalog_items i ON i.id=sl.item_id "
        "LEFT JOIN customers c ON c.id=s.customer_id "
        "WHERE sl.kind='product' AND sl.action='item' AND s.status='active' "
        "AND NOT EXISTS(SELECT 1 FROM catalog_sale_movements m "
        "WHERE m.sale_id=sl.sale_id AND m.item_id=sl.item_id AND m.kind='sale')"
    ):
        iid = int(r["item_id"])
        if iid not in items:
            continue
        created_time = (r["created_at"] or "")[11:19] or "00:00:00"
        event_day = r["sale_date"] or ""
        events.append({
            "at": f"{event_day} {created_time}", "priority": 2, "id": int(r["id"]),
            "kind": "sale", "item_id": iid, "qty": int(r["qty_milli"] or 0),
            "date": event_day, "sale_id": int(r["sale_id"]),
            "sale_number": r["sale_number"], "customer": r["customer_name"],
            "name": r["item_name"], "unit": r["unit"],
        })

    events.sort(key=lambda e: (e["at"], e["priority"], e["id"]))
    layers = defaultdict(list)
    sale_costs, sale_fallback, sale_uncosted = defaultdict(int), defaultdict(int), defaultdict(int)
    sale_consumed_layers = {}
    writeoff_rows, writeoff_total, writeoff_fallback, writeoff_uncosted = [], 0, 0, 0
    period_end_layers = None

    def snapshot_layers():
        return {iid: [dict(layer) for layer in queue if layer["qty"] > 0]
                for iid, queue in layers.items()}

    def consume(iid, qty_milli):
        remaining = max(0, int(qty_milli))
        total_cost = fallback_qty = uncosted_qty = 0
        consumed_layers = []
        queue = layers[iid]
        while remaining and queue:
            layer = queue[0]
            take = min(remaining, layer["qty"])
            total_cost += _paise_for_quantity(take, layer["unit_cost"])
            if layer["fallback"]:
                fallback_qty += take
            if layer["unit_cost"] <= 0:
                uncosted_qty += take
            consumed_layers.append({"qty": take, "unit_cost": layer["unit_cost"],
                                    "fallback": layer["fallback"]})
            layer["qty"] -= take
            remaining -= take
            if layer["qty"] <= 0:
                queue.pop(0)
        if remaining:
            price = items[iid]["purchase_price"]
            total_cost += _paise_for_quantity(remaining, price)
            fallback_qty += remaining
            if price <= 0:
                uncosted_qty += remaining
            consumed_layers.append({"qty": remaining, "unit_cost": price, "fallback": True})
        return total_cost, fallback_qty, uncosted_qty, consumed_layers

    for event in events:
        if period_end_layers is None and event["date"] and event["date"] > end:
            period_end_layers = snapshot_layers()
        iid, qty = event["item_id"], event["qty"]
        if event["kind"] == "purchase":
            layers[iid].append({"qty": qty, "unit_cost": event["unit_cost"],
                                "fallback": event["fallback"]})
        elif event["kind"] == "adjustment" and qty > 0:
            layers[iid].append({"qty": qty, "unit_cost": event["unit_cost"],
                                "fallback": event["fallback"]})
            if start <= event["date"] <= end:
                writeoff_rows.append({
                    "date": event["date"], "item": event["name"], "unit": event.get("unit", ""),
                    "quantity": qty / 1000, "type": event["kind"], "cost": _paise_for_quantity(qty, event["unit_cost"]),
                    "fallback": event["fallback"], "note": event.get("reference", ""),
                })
        elif event["kind"] == "adjustment" and qty < 0:
            cost, fallback_qty, uncosted_qty, _consumed_layers = consume(iid, -qty)
            if start <= event["date"] <= end:
                writeoff_total += cost
                writeoff_fallback += fallback_qty
                writeoff_uncosted += uncosted_qty
                writeoff_rows.append({
                    "date": event["date"], "item": event["name"], "unit": event.get("unit", ""),
                    "quantity": -qty / 1000, "type": "Stock reduction / write-off", "cost": cost,
                    "fallback": bool(fallback_qty), "note": event.get("reference", ""),
                })
        elif event["kind"] == "sale":
            cost, fallback_qty, uncosted_qty, consumed_layers = consume(iid, qty)
            key = (event["sale_id"], iid)
            sale_consumed_layers[key] = consumed_layers
            if event.get("sale_active") and start <= event["date"] <= end:
                sale_costs[key] += cost
                sale_fallback[key] += fallback_qty
                sale_uncosted[key] += uncosted_qty
        elif event["kind"] == "sale_cancel":
            key = (event["sale_id"], iid)
            restored = [dict(layer) for layer in sale_consumed_layers.get(key, [])]
            restored_qty = sum(int(layer["qty"]) for layer in restored)
            missing = max(0, qty - restored_qty)
            if missing:
                price = items[iid]["purchase_price"]
                restored.append({"qty": missing, "unit_cost": price, "fallback": True})
            if restored:
                layers[iid] = restored + layers[iid]

    if period_end_layers is None:
        period_end_layers = snapshot_layers()
    period_end_stock = {}
    for iid, queue in period_end_layers.items():
        period_end_stock[iid] = {
            "qty_milli": sum(int(layer["qty"]) for layer in queue),
            "value_paise": sum(_paise_for_quantity(layer["qty"], layer["unit_cost"]) for layer in queue),
            "fallback_qty_milli": sum(int(layer["qty"]) for layer in queue if layer["fallback"]),
            "uncosted_qty_milli": sum(int(layer["qty"]) for layer in queue if int(layer["unit_cost"]) <= 0),
        }
    return {
        "sale_costs": dict(sale_costs), "sale_fallback": dict(sale_fallback),
        "sale_uncosted": dict(sale_uncosted), "writeoff_rows": writeoff_rows,
        "writeoff_total": writeoff_total, "writeoff_fallback": writeoff_fallback,
        "writeoff_uncosted": writeoff_uncosted, "items": items,
        "period_end_stock": period_end_stock,
    }

def _by_item(db, period, total_sales, total_taxable, cylinder_costs, cylinder_uncosted, catalog_costing):
    rows = db.execute(
        "SELECT s.id sale_id,sl.description,sl.action,sl.cylinder_type_id,sl.item_id,sl.qty_milli,"
        "sl.taxable_paise,sl.cgst_paise,sl.sgst_paise,sl.igst_paise FROM sales s "
        "JOIN sale_lines sl ON sl.sale_id=s.id WHERE s.status='active' "
        "AND s.sale_date BETWEEN ? AND ? AND sl.kind='product' ORDER BY sl.description COLLATE NOCASE",
        (period["from"], period["to"]),
    ).fetchall()
    qty_by_sale_type = defaultdict(int)
    for r in rows:
        if r["action"] in ("refill", "new_full") and r["cylinder_type_id"] is not None:
            qty_by_sale_type[(r["sale_id"], r["cylinder_type_id"])] += int(r["qty_milli"] or 0)

    grouped = {}
    for r in rows:
        name = (r["description"] or "Unlabelled item").strip() or "Unlabelled item"
        taxable = int(r["taxable_paise"] or 0)
        amount = taxable + sum(int(r[k] or 0) for k in ("cgst_paise", "sgst_paise", "igst_paise"))
        qty = int(r["qty_milli"] or 0)
        item = grouped.setdefault(name, {
            "type": name, "qty_milli": 0, "amount": 0, "taxable": 0,
            "cost": 0, "untracked": False,
        })
        item["qty_milli"] += qty
        item["amount"] += amount
        item["taxable"] += taxable
        if r["action"] in ("refill", "new_full") and r["cylinder_type_id"] is not None:
            sale_type = (r["sale_id"], r["cylinder_type_id"])
            total_qty = qty_by_sale_type.get(sale_type, 0)
            cost_total = int(cylinder_costs.get(sale_type, 0))
            item["cost"] += (cost_total * qty // total_qty) if total_qty else 0
            if cylinder_uncosted.get(sale_type, 0):
                item["untracked"] = True
        elif r["action"] == "item" and r["item_id"] is not None:
            key = (r["sale_id"], r["item_id"])
            item["cost"] += int(catalog_costing["sale_costs"].get(key, 0))
            if catalog_costing["sale_uncosted"].get(key, 0):
                item["untracked"] = True
        else:
            item["untracked"] = True

    # Pre-v0.6 cylinder invoices have no sale_lines snapshots.
    legacy_rows = db.execute(
        f"SELECT s.id sale_id,({SALES_VALUE_SQL}) sales_value,"
        "CASE WHEN COALESCE(s.taxable_paise,0)<>0 THEN s.taxable_paise "
        "ELSE MAX(0,s.total_paise-COALESCE(s.gst_paise,0)-COALESCE(s.deposit_received_paise,0) "
        "+COALESCE(s.deposit_refunded_paise,0)) END taxable_value "
        "FROM sales s WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? "
        "AND NOT EXISTS(SELECT 1 FROM sale_lines sl WHERE sl.sale_id=s.id)",
        (period["from"], period["to"]),
    ).fetchall()
    legacy_amount = sum(int(r["sales_value"] or 0) for r in legacy_rows)
    legacy_taxable = sum(int(r["taxable_value"] or 0) for r in legacy_rows)
    legacy_ids = {r["sale_id"] for r in legacy_rows}
    legacy_qty, legacy_cost, legacy_uncosted = 0, 0, False
    if legacy_ids:
        for r in db.execute(
            "SELECT si.sale_id,si.cylinder_type_id,SUM(si.qty_out) qty FROM sale_items si "
            "JOIN sales s ON s.id=si.sale_id WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? "
            "AND NOT EXISTS(SELECT 1 FROM sale_lines sl WHERE sl.sale_id=s.id) "
            "GROUP BY si.sale_id,si.cylinder_type_id", (period["from"], period["to"])):
            legacy_qty += int(r["qty"] or 0)
            legacy_cost += int(cylinder_costs.get((r["sale_id"], r["cylinder_type_id"]), 0))
            if cylinder_uncosted.get((r["sale_id"], r["cylinder_type_id"]), 0):
                legacy_uncosted = True
        grouped["Legacy / unclassified"] = {
            "type": "Legacy / unclassified", "qty_milli": legacy_qty * 1000,
            "amount": legacy_amount, "taxable": legacy_taxable,
            "cost": legacy_cost, "untracked": legacy_uncosted,
        }

    known_amount = sum(v["amount"] for v in grouped.values())
    residual = total_sales - known_amount
    if residual:
        grouped["Unallocated / legacy"] = {
            "type": "Unallocated / legacy", "qty_milli": 0, "amount": residual,
            "taxable": max(0, total_taxable - sum(v["taxable"] for v in grouped.values())),
            "cost": 0, "untracked": True,
        }

    result, qty_sum, amount_sum, taxable_sum, cost_sum = [], 0, 0, 0, 0
    for item in sorted(grouped.values(), key=lambda x: x["type"].casefold()):
        amount, qty, taxable, cost = (int(item[k]) for k in ("amount", "qty_milli", "taxable", "cost"))
        margin = None if item["untracked"] else to_rupees(taxable - cost)
        result.append({
            "type": item["type"], "qty": round(qty / 1000, 3), "amount": to_rupees(amount),
            "taxable": to_rupees(taxable), "cost": None if item["untracked"] else to_rupees(cost), "margin": margin,
        })
        qty_sum += qty
        amount_sum += amount
        taxable_sum += taxable
        cost_sum += cost
    total_untracked = any(item["untracked"] for item in grouped.values())
    total_row = {
        "type": "Total", "qty": round(qty_sum / 1000, 3),
        "amount": to_rupees(total_sales), "taxable": to_rupees(total_taxable),
        "cost": None if total_untracked else to_rupees(cost_sum),
        "margin": None if total_untracked else to_rupees(total_taxable - cost_sum),
    }
    return result, total_row

def _period_balances(db, end):
    customer_rows = db.execute(
        "SELECT c.id,c.name,c.opening_balance_paise + "
        "COALESCE((SELECT SUM(s.total_paise-s.paid_paise) FROM sales s "
        "WHERE s.customer_id=c.id AND s.status='active' AND s.sale_date<=?),0) - "
        "COALESCE((SELECT SUM(p.amount_paise) FROM payments p "
        "WHERE p.customer_id=c.id AND p.status='active' AND p.payment_date<=?),0) balance "
        "FROM customers c", (end, end),
    ).fetchall()
    supplier_rows = db.execute(
        "SELECT sup.id,sup.name,sup.opening_balance_paise + "
        "COALESCE((SELECT SUM(p.total_paise) FROM purchases p "
        "WHERE p.supplier_id=sup.id AND p.status='active' AND p.purchase_date<=?),0) - "
        "COALESCE((SELECT SUM(sp.amount_paise) FROM supplier_payments sp "
        "WHERE sp.supplier_id=sup.id AND sp.status='active' AND sp.payment_date<=?),0) balance "
        "FROM suppliers sup", (end, end),
    ).fetchall()
    supplier_deposit = db.execute(
        "SELECT COALESCE(SUM(CASE d.kind WHEN 'paid' THEN d.amount_paise ELSE -d.amount_paise END),0) "
        "FROM cylinder_deposits d LEFT JOIN purchases p ON p.id=d.purchase_id "
        "WHERE d.status='active' AND COALESCE(p.purchase_date,substr(d.created_at,1,10))<=?", (end,),
    ).fetchone()[0]
    customer_deposit = db.execute(
        "SELECT COALESCE(SUM(CASE e.kind WHEN 'received' THEN e.amount_paise ELSE -e.amount_paise END),0) "
        "FROM customer_deposit_events e WHERE e.status='active' AND e.event_date<=?", (end,),
    ).fetchone()[0]
    return {
        "udhaar": sum(max(0, int(r["balance"] or 0)) for r in customer_rows),
        "payable": sum(max(0, int(r["balance"] or 0)) for r in supplier_rows),
        "supplier_deposit": int(supplier_deposit or 0),
        "customer_deposit": int(customer_deposit or 0),
    }


def _new_empty_period(db, start, end):
    purchased = db.execute(
        "SELECT COALESCE(SUM(pi.new_empty_qty),0) qty,"
        "COALESCE(SUM(pi.new_empty_qty*pi.security_rate_paise),0) amount,"
        "COALESCE(SUM(pi.new_empty_qty*COALESCE(pi.new_empty_cost_paise,0)),0) shell_cost,"
        "COALESCE(SUM(CASE WHEN COALESCE(pi.new_empty_cost_paise,0)>0 THEN pi.new_empty_qty ELSE 0 END),0) costed_qty,"
        "COALESCE(SUM(CASE WHEN COALESCE(pi.new_empty_cost_paise,0)<=0 THEN pi.new_empty_qty ELSE 0 END),0) uncosted_qty "
        "FROM purchase_items pi JOIN purchases p ON p.id=pi.purchase_id "
        "WHERE p.status='active' AND p.purchase_date BETWEEN ? AND ?", (start, end),
    ).fetchone()
    issued = db.execute(
        "SELECT COALESCE(SUM(sl.qty_milli),0) qty,COALESCE(SUM(sl.amount_paise),0) amount "
        "FROM sale_lines sl JOIN sales s ON s.id=sl.sale_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? "
        "AND sl.kind='deposit' AND sl.action='new_empty'", (start, end),
    ).fetchone()
    return {
        "purchased_qty": int(purchased["qty"] or 0),
        "supplier_deposit_paid": int(purchased["amount"] or 0),
        "shell_acquisition_cost": int(purchased["shell_cost"] or 0),
        "costed_qty": int(purchased["costed_qty"] or 0),
        "uncosted_qty": int(purchased["uncosted_qty"] or 0),
        "issued_qty": int(issued["qty"] or 0) // 1000,
        "customer_deposit_received": int(issued["amount"] or 0),
    }


def _new_empty_asset_history(db, end):
    """Gross recorded shell acquisition history through period end.

    These are asset additions at actual saved purchase cost, not COGS. The
    existing cylinder custody model does not maintain a serial-level shell
    disposal/depreciation ledger, so the report labels this gross cost clearly.
    """
    rows = db.execute(
        "SELECT ct.id,ct.name,COALESCE(SUM(pi.new_empty_qty),0) qty,"
        "COALESCE(SUM(pi.new_empty_qty*COALESCE(pi.new_empty_cost_paise,0)),0) cost,"
        "COALESCE(SUM(CASE WHEN COALESCE(pi.new_empty_cost_paise,0)>0 THEN pi.new_empty_qty ELSE 0 END),0) costed_qty,"
        "COALESCE(SUM(CASE WHEN COALESCE(pi.new_empty_cost_paise,0)<=0 THEN pi.new_empty_qty ELSE 0 END),0) uncosted_qty "
        "FROM purchase_items pi JOIN purchases p ON p.id=pi.purchase_id "
        "JOIN cylinder_types ct ON ct.id=pi.cylinder_type_id "
        "WHERE p.status='active' AND p.purchase_date<=? AND pi.new_empty_qty>0 "
        "GROUP BY ct.id,ct.name ORDER BY ct.sort_order,ct.name", (end,),
    ).fetchall()
    return {int(r["id"]): {
        "name": r["name"], "qty": int(r["qty"] or 0), "cost": int(r["cost"] or 0),
        "costed_qty": int(r["costed_qty"] or 0), "uncosted_qty": int(r["uncosted_qty"] or 0),
    } for r in rows}



def _deposit_adjustments(db, start, end):
    """Return period movements where refundable cylinder deposits were forfeited."""
    supplier_forfeited = db.execute(
        "SELECT COALESCE(SUM(d.amount_paise),0) FROM cylinder_deposits d "
        "LEFT JOIN sales s ON s.id=d.sale_id "
        "WHERE d.status='active' AND d.kind='cancelled' "
        "AND COALESCE(s.sale_date,substr(d.created_at,1,10)) BETWEEN ? AND ?", (start, end),
    ).fetchone()[0]
    customer_forfeited = db.execute(
        "SELECT COALESCE(SUM(e.amount_paise),0) FROM customer_deposit_events e "
        "WHERE e.status='active' AND e.kind='forfeited' AND e.event_date BETWEEN ? AND ?", (start, end),
    ).fetchone()[0]
    return {
        "supplier_forfeited": int(supplier_forfeited or 0),
        "customer_forfeited": int(customer_forfeited or 0),
    }


def _cylinder_period_end_stock(db, end):
    """Reconstruct full/empty/damaged/held cylinder counts and full-stock FIFO value."""
    types = {int(r["id"]): {
        "name": r["name"], "purchase_price": int(r["purchase_price_paise"] or 0),
        "full_qty": 0, "empty_qty": 0, "damaged_qty": 0, "held_qty": 0,
        "full_value": 0, "lot_qty": 0, "fallback_qty": 0, "uncosted_qty": 0,
    } for r in db.execute("SELECT id,name,purchase_price_paise FROM cylinder_types")}

    movement_rows = db.execute(
        "SELECT m.cylinder_type_id,m.full_delta,m.empty_delta,m.damaged_delta,m.ref_type,m.moved_at,"
        "p.purchase_date,s.sale_date,s.cancelled_at,dd.dispatch_date "
        "FROM stock_movements m LEFT JOIN purchases p ON m.ref_type='purchase' AND p.id=m.ref_id "
        "LEFT JOIN sales s ON m.ref_type IN ('sale','sale_cancel') AND s.id=m.ref_id "
        "LEFT JOIN damaged_cylinder_dispatches dd ON m.ref_type='damaged_send_back' AND dd.id=m.ref_id"
    ).fetchall()
    for r in movement_rows:
        tid = int(r["cylinder_type_id"])
        if tid not in types:
            continue
        if r["ref_type"] == "purchase":
            event_day = r["purchase_date"] or (r["moved_at"] or "")[:10]
        elif r["ref_type"] == "sale":
            event_day = r["sale_date"] or (r["moved_at"] or "")[:10]
        elif r["ref_type"] == "sale_cancel":
            event_day = (r["cancelled_at"] or r["moved_at"] or "")[:10]
        elif r["ref_type"] == "damaged_send_back":
            event_day = r["dispatch_date"] or (r["moved_at"] or "")[:10]
        else:
            event_day = (r["moved_at"] or "")[:10]
        if event_day and event_day <= end:
            types[tid]["full_qty"] += int(r["full_delta"] or 0)
            types[tid]["empty_qty"] += int(r["empty_delta"] or 0)
            types[tid]["damaged_qty"] += int(r["damaged_delta"] or 0)

    for r in db.execute(
        "SELECT l.id,l.cylinder_type_id,l.lot_date,l.qty_in,l.unit_cost_paise "
        "FROM stock_lots l WHERE l.lot_date<=? ORDER BY l.cylinder_type_id,l.lot_date,l.id", (end,)
    ):
        used = 0
        for c in db.execute(
            "SELECT lc.qty,lc.ref_type,lc.status,s.sale_date,s.cancelled_at,sm.moved_at "
            "FROM lot_consumptions lc LEFT JOIN sales s ON lc.ref_type='sale' AND s.id=lc.ref_id "
            "LEFT JOIN stock_movements sm ON lc.ref_type='adjustment' AND sm.id=lc.ref_id "
            "WHERE lc.lot_id=?", (r["id"],)
        ):
            if c["ref_type"] == "sale":
                sale_day = c["sale_date"] or ""
                cancel_day = (c["cancelled_at"] or "")[:10]
                if sale_day <= end and (c["status"] == "active" or
                        (c["status"] == "reversed" and cancel_day and cancel_day > end)):
                    used += int(c["qty"] or 0)
            elif c["ref_type"] == "adjustment" and c["status"] == "active":
                adjustment_day = (c["moved_at"] or "")[:10]
                if adjustment_day and adjustment_day <= end:
                    used += int(c["qty"] or 0)
        remaining = max(0, int(r["qty_in"] or 0) - used)
        tid = int(r["cylinder_type_id"])
        if tid not in types:
            continue
        types[tid]["lot_qty"] += remaining
        lot_unit_cost = int(r["unit_cost_paise"] or 0)
        if lot_unit_cost <= 0 and types[tid]["purchase_price"] > 0:
            lot_unit_cost = types[tid]["purchase_price"]
            types[tid]["fallback_qty"] += remaining
        types[tid]["full_value"] += remaining * lot_unit_cost
        if lot_unit_cost <= 0:
            types[tid]["uncosted_qty"] += remaining

    held_rows = db.execute(
        "SELECT l.cylinder_type_id,l.delta,l.ref_type,l.entry_date,s.cancelled_at "
        "FROM cylinder_ledger l LEFT JOIN sales s ON l.ref_type='sale_cancel' AND s.id=l.ref_id"
    ).fetchall()
    for r in held_rows:
        tid = int(r["cylinder_type_id"])
        if tid not in types:
            continue
        event_day = ((r["cancelled_at"] or r["entry_date"] or "")[:10]
                     if r["ref_type"] == "sale_cancel" else (r["entry_date"] or "")[:10])
        if event_day and event_day <= end:
            types[tid]["held_qty"] += int(r["delta"] or 0)

    for item in types.values():
        gap = max(0, item["full_qty"] - item["lot_qty"])
        item["fallback_qty"] += gap
        item["full_value"] += gap * item["purchase_price"]
        if item["purchase_price"] <= 0:
            item["uncosted_qty"] += gap
    return types


def _cylinder_adjustments(db, start, end):
    """List physical cylinder count adjustments and value full-cylinder reductions."""
    rows = []
    writeoff_total = 0
    fallback_qty = uncosted_qty = 0
    for r in db.execute(
        "SELECT m.id,m.cylinder_type_id,m.moved_at,m.full_delta,m.empty_delta,m.damaged_delta,m.note,"
        "ct.name,ct.purchase_price_paise FROM stock_movements m "
        "JOIN cylinder_types ct ON ct.id=m.cylinder_type_id "
        "WHERE m.ref_type='adjustment' ORDER BY m.moved_at,m.id"
    ):
        event_day = (r["moved_at"] or "")[:10]
        if not (start <= event_day <= end):
            continue
        full_delta = int(r["full_delta"] or 0)
        cost = 0
        confidence = "Quantity only"
        note = r["note"] or ""
        if full_delta < 0:
            details = db.execute(
                "SELECT COALESCE(SUM(qty*unit_cost_paise),0) cost,COALESCE(SUM(qty),0) qty,"
                "COALESCE(SUM(CASE WHEN COALESCE(unit_cost_paise,0)=0 THEN qty ELSE 0 END),0) zero_cost_qty "
                "FROM lot_consumptions WHERE ref_type='adjustment' AND ref_id=? AND status='active'", (r["id"],)
            ).fetchone()
            cost = int(details["cost"] or 0)
            used_qty = int(details["qty"] or 0)
            zero_cost_qty = int(details["zero_cost_qty"] or 0)
            unit_cost = int(r["purchase_price_paise"] or 0)
            if zero_cost_qty:
                cost += zero_cost_qty * unit_cost
                fallback_qty += zero_cost_qty
                if unit_cost <= 0:
                    uncosted_qty += zero_cost_qty
            missing_qty = max(0, abs(full_delta) - used_qty)
            if missing_qty:
                cost += missing_qty * unit_cost
                fallback_qty += missing_qty
                if unit_cost <= 0:
                    uncosted_qty += missing_qty
                confidence = "Partly estimated"
            elif zero_cost_qty:
                confidence = "Partly estimated"
            else:
                confidence = "FIFO lot cost"
            writeoff_total += cost
        elif full_delta > 0:
            cost = full_delta * int(r["purchase_price_paise"] or 0)
            confidence = "Stock added; saved rate proxy"
        rows.append({
            "date": event_day, "cylinder": r["name"], "full_delta": full_delta,
            "empty_delta": int(r["empty_delta"] or 0), "damaged_delta": int(r["damaged_delta"] or 0),
            "full_cost_paise": cost, "confidence": confidence, "note": note,
        })
    return rows, writeoff_total, fallback_qty, uncosted_qty

def _get_report_data(db, args, include_internal=False):
    period = _period_bounds(db, args)
    start, end = period["from"], period["to"]
    sales = db.execute(
        f"SELECT COALESCE(SUM({SALES_VALUE_SQL}),0) sales,COUNT(*) bills,"
        "COALESCE(SUM(s.paid_paise),0) sale_paid,COALESCE(SUM(s.subtotal_paise),0) subtotal,"
        "COALESCE(SUM(s.discount_paise),0) discount,COALESCE(SUM(s.gst_paise),0) gst,"
        "COALESCE(SUM(COALESCE(s.deposit_received_paise,0)-COALESCE(s.deposit_refunded_paise,0)),0) security "
        "FROM sales s WHERE s.status='active' AND s.sale_date BETWEEN ? AND ?", (start, end)).fetchone()
    taxable_revenue = db.execute(
        "SELECT COALESCE(SUM(CASE "
        "WHEN COALESCE(s.taxable_paise,0)<>0 THEN s.taxable_paise "
        "WHEN EXISTS(SELECT 1 FROM sale_lines sl WHERE sl.sale_id=s.id AND sl.kind='product') "
        "THEN (SELECT COALESCE(SUM(sl.taxable_paise),0) FROM sale_lines sl "
        "WHERE sl.sale_id=s.id AND sl.kind='product') "
        "ELSE MAX(0,s.total_paise-COALESCE(s.gst_paise,0)-COALESCE(s.deposit_received_paise,0) "
        "+COALESCE(s.deposit_refunded_paise,0)) END),0) "
        "FROM sales s WHERE s.status='active' AND s.sale_date BETWEEN ? AND ?", (start, end),
    ).fetchone()[0]
    payment_amount = db.execute(
        "SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE status='active' AND payment_date BETWEEN ? AND ?",
        (start, end)).fetchone()[0]
    purchases = db.execute(
        "SELECT COALESCE(SUM(total_paise),0) total,COUNT(*) bills,COALESCE(SUM(gst_paise),0) gst "
        "FROM purchases WHERE status='active' AND purchase_date BETWEEN ? AND ?", (start, end)).fetchone()
    supplier_paid = db.execute(
        "SELECT COALESCE(SUM(amount_paise),0) FROM supplier_payments "
        "WHERE status='active' AND payment_date BETWEEN ? AND ?", (start, end)).fetchone()[0]

    cylinders_milli = db.execute(
        "SELECT COALESCE(SUM(sl.qty_milli),0) FROM sales s JOIN sale_lines sl ON sl.sale_id=s.id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? AND sl.kind='product' "
        "AND sl.action IN ('refill','new_full')", (start, end)).fetchone()[0]
    legacy_cylinders = db.execute(
        "SELECT COALESCE(SUM(si.qty_out),0) FROM sales s JOIN sale_items si ON si.sale_id=s.id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? "
        "AND NOT EXISTS(SELECT 1 FROM sale_lines sl WHERE sl.sale_id=s.id)", (start, end)).fetchone()[0]
    cylinders = int(cylinders_milli or 0) // 1000 + int(legacy_cylinders or 0)

    # Sale receipts count on sale_date; later udhaar recoveries count on payment_date.
    channels = defaultdict(lambda: {"count": 0, "amount": 0})
    for row in db.execute(
        "SELECT received_in method,COUNT(*) count,COALESCE(SUM(paid_paise),0) amount FROM sales s "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? AND s.paid_paise<>0 GROUP BY received_in",
        (start, end)):
        channels[row["method"]]["count"] += int(row["count"] or 0)
        channels[row["method"]]["amount"] += int(row["amount"] or 0)
    for row in db.execute(
        "SELECT received_in method,COUNT(*) count,COALESCE(SUM(amount_paise),0) amount FROM payments "
        "WHERE status='active' AND payment_date BETWEEN ? AND ? GROUP BY received_in", (start, end)):
        channels[row["method"]]["count"] += int(row["count"] or 0)
        channels[row["method"]]["amount"] += int(row["amount"] or 0)
    channel_labels = {"cash": "Cash in hand", "bank": "Bank / UPI"}
    cash_received = int(sales["sale_paid"] or 0) + int(payment_amount or 0)
    channel_sum = sum(v["amount"] for v in channels.values())
    if channel_sum != cash_received:
        channels["other"]["amount"] += cash_received - channel_sum
    money_in = [{"method": channel_labels.get(method, method or "Other"), "count": v["count"],
                 "amount": to_rupees(v["amount"])} for method, v in sorted(channels.items()) if v["count"] or v["amount"]]
    money_in.append({"method": "Total", "count": sum(v["count"] for v in channels.values()),
                     "amount": to_rupees(cash_received)})

    new_customers = db.execute(
        "SELECT COUNT(*) FROM customers WHERE substr(created_at,1,10) BETWEEN ? AND ?", (start, end)).fetchone()[0]

    total_sales = int(sales["sales"] or 0)
    total_taxable = int(taxable_revenue or 0)
    by_day = _chart_series(db, period)
    best = max(by_day, key=lambda item: item["_paise"], default=None)
    if best is not None and best["_paise"] <= 0:
        best = None
    avg = int(round(total_sales / period["days"]))

    (cylinder_costs, cylinder_fallback_units, cylinder_uncosted_units,
     cylinder_uncosted, cylinder_fallback_by_sale) = _sales_costs(db, start, end)
    catalog_costing = _catalog_inventory_costing(db, start, end)
    cylinder_cogs = sum(cylinder_costs.values())
    catalogue_cogs = sum(catalog_costing["sale_costs"].values())
    total_cogs = cylinder_cogs + catalogue_cogs
    gross_profit = total_taxable - total_cogs
    by_item, by_item_total = _by_item(
        db, period, total_sales, total_taxable, cylinder_costs, cylinder_uncosted, catalog_costing)
    by_item.append(by_item_total)
    snapshots = _period_balances(db, end)
    new_empty = _new_empty_period(db, start, end)
    new_empty_assets = _new_empty_asset_history(db, end)
    cylinder_stock = _cylinder_period_end_stock(db, end)
    cylinder_adjustment_rows, cylinder_writeoffs, cylinder_adjustment_fallback, cylinder_adjustment_uncosted = _cylinder_adjustments(db, start, end)
    deposit_adjustments = _deposit_adjustments(db, start, end)
    total_stock_writeoffs = int(catalog_costing["writeoff_total"] or 0) + int(cylinder_writeoffs or 0)
    trading_result_after_writeoffs = gross_profit - total_stock_writeoffs
    result_after_recorded_losses = trading_result_after_writeoffs - int(deposit_adjustments["supplier_forfeited"] or 0)
    uncosted_units = cylinder_uncosted_units + sum(catalog_costing["sale_uncosted"].values())
    cogs_costing_complete = uncosted_units == 0
    writeoff_costing_complete = not (catalog_costing["writeoff_uncosted"] or cylinder_adjustment_uncosted)
    trading_result_costing_complete = cogs_costing_complete and writeoff_costing_complete

    notes = [
        "Gross profit is taxable sales revenue excluding GST and refundable cylinder deposits, less FIFO cost of goods sold for full cylinders and catalogue items. It is not net profit: operating expenses, salaries, rent, utilities, depreciation and income tax are not recorded in this software.",
        "Catalogue-item cost of goods sold uses FIFO supplier purchase-line rates. Opening/stock-adjustment layers created before cost snapshots existed use the item's current saved purchase rate; those quantities are estimates.",
        "Filled-cylinder/LPG cost of goods sold uses the FIFO stock-lot consumption saved for each sale. Any missing history uses the current cylinder purchase rate and is disclosed as an estimate.",
        "Supplier security deposits paid for new empty/new full cylinders are recoverable supplier-deposit assets. Customer cylinder deposits are refundable liabilities. Neither is ordinary COGS or sales revenue.",
        "The non-refundable acquisition cost of each new empty cylinder is now captured separately and capitalised as a cylinder-shell asset. Issuing that shell to a customer against a refundable deposit is a location/ custody movement, not an expense. The supplier security deposit remains a separate recoverable balance.",
        "New-empty shell costs on purchases made before this feature was installed are not present in the old records. They are shown as uncosted rather than guessed from today's supplier rate; the CA should value or reconcile those legacy cylinders from original bills and opening stock records.",
        "Lost supplier cylinder deposits (damaged-cylinder forfeitures) and customer deposits retained/forfeited are shown separately in the deposit schedules. Their final presentation in statutory accounts should be confirmed by the CA.",
        "Result after stock write-offs and supplier deposit losses is an indicative subtotal before operating overheads; customer deposits forfeited are displayed separately and are not automatically treated as income.",
        "Purchase GST is recorded at supplier-bill level in this version; item-wise purchase HSN/GST tax splits are not stored. The CA should use the supplier's original tax invoice for ITC verification.",
        "Cancelled invoices, purchases and payment records are excluded from the financial totals. Invoice-cancellation refunds are not automatically treated as separate cash transactions.",
    ]
    if cylinder_fallback_units:
        notes.append(f"{cylinder_fallback_units} cylinder sale unit(s) had no recorded FIFO consumption and were costed using the current cylinder purchase rate.")
    catalog_fallback_units = sum(catalog_costing["sale_fallback"].values())
    if catalog_fallback_units:
        notes.append(f"{catalog_fallback_units / 1000:g} catalogue unit(s) sold used an estimated opening/adjustment/shortfall cost rather than an exact saved purchase layer.")
    if uncosted_units:
        notes.append(f"Cost is unavailable for {uncosted_units} sold unit(s) because both historical cost layers and the saved fallback purchase rate were zero. Review the Costing sheet before relying on gross profit.")
    if catalog_costing["writeoff_fallback"] or catalog_costing["writeoff_uncosted"]:
        notes.append("Some negative catalogue stock adjustments were valued from fallback purchase rates or have no saved cost; they are disclosed separately as inventory write-offs.")
    if cylinder_adjustment_fallback or cylinder_adjustment_uncosted:
        notes.append("Some full-cylinder stock reductions were valued from fallback purchase rates or have no saved FIFO cost; these estimates are identified in Cylinder Adjustments.")
    if deposit_adjustments["supplier_forfeited"]:
        notes.append("Supplier cylinder security deposits forfeited on damaged cylinders are disclosed as deposit losses, outside ordinary goods COGS.")
    if new_empty["uncosted_qty"]:
        notes.append(f"{new_empty['uncosted_qty']} new-empty cylinder(s) acquired in this period have no saved shell acquisition cost. They are not assigned a fabricated cost.")
    if sum(x["uncosted_qty"] for x in new_empty_assets.values()):
        notes.append("The cumulative new-empty shell acquisition total includes only actual recorded shell costs. Legacy quantities without recorded prices remain uncosted and require original supplier bills / opening stock records.")

    days = [{k: v for k, v in row.items() if k != "_paise"} for row in by_day]
    best_day = ({"date": best["date"], "label": best["label"], "total": best["total"]}
                if best else {"date": None, "label": "—", "total": "0.00"})
    result = {
        "period": {k: v for k, v in period.items() if k not in ("start_date", "end_date")},
        "generated_at": date.today().isoformat(),
        "agency_name": business_dict(db).get("name") or "Agni Gas Agency",
        "kpis": {
            "sales": to_rupees(total_sales), "taxable_sales": to_rupees(total_taxable),
            "bills": int(sales["bills"] or 0), "cylinders": cylinders,
            "cash_received": to_rupees(cash_received), "purchases": to_rupees(purchases["total"]),
            "purchase_bills": int(purchases["bills"] or 0), "profit": to_rupees(gross_profit),
            "gross_profit": to_rupees(gross_profit), "total_cogs": to_rupees(total_cogs),
        },
        "by_day": days, "best_day": best_day, "avg_per_day": to_rupees(avg),
        "by_item": by_item, "money_in": money_in,
        "summary": {
            "subtotal": to_rupees(sales["subtotal"]), "discount": to_rupees(sales["discount"]),
            "gst_collected": to_rupees(sales["gst"]),
            "gst_paid_on_purchases": to_rupees(purchases["gst"]),
            "security_deposit": to_rupees(sales["security"]),
            "paid_to_supplier": to_rupees(supplier_paid),
            "new_customers": int(new_customers or 0),
            "taxable_sales": to_rupees(total_taxable),
            "cogs_cylinders": to_rupees(cylinder_cogs),
            "cogs_catalogue": to_rupees(catalogue_cogs),
            "total_cogs": to_rupees(total_cogs),
            "gross_profit": to_rupees(gross_profit),
            "cogs_costing_complete": cogs_costing_complete,
            "cogs_uncosted_units": uncosted_units,
            "writeoff_costing_complete": writeoff_costing_complete,
            "trading_result_costing_complete": trading_result_costing_complete,
            "cylinder_fallback_units": cylinder_fallback_units,
            "catalogue_fallback_units": int(catalog_fallback_units),
            "catalogue_writeoffs": to_rupees(catalog_costing["writeoff_total"]),
            "cylinder_writeoffs": to_rupees(cylinder_writeoffs),
            "total_stock_writeoffs": to_rupees(total_stock_writeoffs),
            "trading_result_after_writeoffs": to_rupees(trading_result_after_writeoffs),
            "result_after_recorded_losses": to_rupees(result_after_recorded_losses),
            "supplier_deposit_forfeited": to_rupees(deposit_adjustments["supplier_forfeited"]),
            "customer_deposit_forfeited": to_rupees(deposit_adjustments["customer_forfeited"]),
            "new_empty_purchased_qty": new_empty["purchased_qty"],
            "new_empty_supplier_deposit_paid": to_rupees(new_empty["supplier_deposit_paid"]),
            "new_empty_shell_acquisition_cost": to_rupees(new_empty["shell_acquisition_cost"]),
            "new_empty_costed_qty": new_empty["costed_qty"],
            "new_empty_uncosted_qty": new_empty["uncosted_qty"],
            "new_empty_shell_gross_cost_to_date": to_rupees(sum(x["cost"] for x in new_empty_assets.values())),
            "new_empty_shell_acquired_qty_to_date": sum(x["qty"] for x in new_empty_assets.values()),
            "new_empty_shell_uncosted_qty_to_date": sum(x["uncosted_qty"] for x in new_empty_assets.values()),
            "new_empty_issued_qty": new_empty["issued_qty"],
            "new_empty_customer_deposit_received": to_rupees(new_empty["customer_deposit_received"]),
        },
        "snapshots": {
            "udhaar_outstanding": to_rupees(snapshots["udhaar"]),
            "payable_to_suppliers": to_rupees(snapshots["payable"]),
            "supplier_cylinder_deposits": to_rupees(snapshots["supplier_deposit"]),
            "customer_cylinder_deposits": to_rupees(snapshots["customer_deposit"]),
            "as_of": end,
        },
        "notes": notes,
    }
    if include_internal:
        result["_costing"] = {
            "cylinder_costs": dict(cylinder_costs),
            "cylinder_uncosted": dict(cylinder_uncosted),
            "cylinder_fallback_units": cylinder_fallback_units,
            "cylinder_fallback_by_sale": cylinder_fallback_by_sale,
            "cylinder_uncosted_units": cylinder_uncosted_units,
            "catalog": catalog_costing,
            "new_empty_assets": new_empty_assets,
            "cylinder_period_end_stock": cylinder_stock,
            "cylinder_adjustments": cylinder_adjustment_rows,
            "cylinder_adjustment_fallback": cylinder_adjustment_fallback,
            "cylinder_adjustment_uncosted": cylinder_adjustment_uncosted,
        }
    return result

def _pdf_report(data, agency_name):
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    navy, pale, grid = colors.HexColor("#20364F"), colors.HexColor("#F1F4F7"), colors.HexColor("#D7DDE4")
    base = getSampleStyleSheet()
    styles = {
        "agency": ParagraphStyle("ReportsAgency", parent=base["Heading1"], fontSize=16, textColor=navy),
        "title": ParagraphStyle("ReportsTitle", parent=base["Title"], fontSize=13, textColor=navy, alignment=2),
        "section": ParagraphStyle("ReportsSection", parent=base["Heading3"], fontSize=9, textColor=navy),
        "header": ParagraphStyle("ReportsHeader", parent=base["Normal"], fontSize=7, leading=9,
                                  textColor=colors.white),
        "cell": ParagraphStyle("ReportsCell", parent=base["Normal"], fontSize=7, leading=9),
    }
    def para(value, style="cell"):
        return Paragraph(escape(str(value if value is not None else "—")), styles[style])
    def table(headers, values, widths):
        data_rows = [[para(x, "header") for x in headers]] + [[para(x) for x in row] for row in values]
        if not values:
            data_rows.append([para("No records for this period.")] + [para("") for _ in headers[1:]])
        item = Table(data_rows, colWidths=widths, repeatRows=1)
        item.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,0), navy), ("TEXTCOLOR", (0,0), (-1,0), colors.white),
            ("GRID", (0,0), (-1,-1), .35, grid), ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white,pale]),
            ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("LEFTPADDING", (0,0), (-1,-1), 5),
            ("RIGHTPADDING", (0,0), (-1,-1), 5), ("TOPPADDING", (0,0), (-1,-1), 4),
            ("BOTTOMPADDING", (0,0), (-1,-1), 4),
        ]))
        return item

    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, leftMargin=14*mm, rightMargin=14*mm,
                            topMargin=12*mm, bottomMargin=12*mm, title="Agni Gas Agency Reports")
    story = [Table([[para(agency_name,"agency"), para("BUSINESS REPORT","title")]], colWidths=[105*mm,75*mm]),
             Spacer(1,3*mm), para(f"Period: {data['period']['label']} ({data['period']['from']} to {data['period']['to']}) · Generated: {data['generated_at']}"),
             Spacer(1,4*mm), para("Key figures","section")]
    k = data["kpis"]
    s = data["summary"]
    gross_profit_label = (k["profit"] if s["cogs_costing_complete"] else
                          f"INCOMPLETE — {s['cogs_uncosted_units']} sold unit(s) have no cost")
    story.append(table(["Metric","Value","Metric","Value"], [
        ["Sales",k["sales"],"Bills",str(k["bills"])], ["Cash received",k["cash_received"],"Cylinders",str(k["cylinders"])],
        ["Purchases",k["purchases"],"Purchase bills",str(k["purchase_bills"])],
        ["Estimated gross profit",gross_profit_label,"Average/day",data["avg_per_day"]]], [32*mm,58*mm,32*mm,58*mm]))
    story += [Spacer(1,4*mm), para("Sales by day","section")]
    story.append(table(["Date / period","Sales"], [[r["label"],r["total"]] for r in data["by_day"]], [120*mm,60*mm]))
    story += [Spacer(1,4*mm), para("Sales by item","section")]
    story.append(table(["Item","Quantity","Sales incl. GST","Gross margin excl. GST"],
        [[r["type"],str(r["qty"]),r["amount"],r["margin"] if r["margin"] is not None else "Not tracked"] for r in data["by_item"]],
        [72*mm,26*mm,40*mm,42*mm]))
    story += [Spacer(1,4*mm), para("Money in","section")]
    story.append(table(["Method","Transactions","Amount"],
        [[r["method"],str(r["count"]),r["amount"]] for r in data["money_in"]], [80*mm,40*mm,60*mm]))
    s, snap = data["summary"], data["snapshots"]
    summary = [["Taxable revenue",s["taxable_sales"]],["Cost of goods sold",s["total_cogs"]],
        ["Estimated gross profit before stock write-offs",s["gross_profit"] if s["cogs_costing_complete"] else
         f"INCOMPLETE — {s['cogs_uncosted_units']} sold unit(s) have no cost"],
        ["New empty shell acquisition cost capitalised",s["new_empty_shell_acquisition_cost"]],
        ["Gross recorded new-empty shell cost to date (before disposals / depreciation)",s["new_empty_shell_gross_cost_to_date"]],
        ["New empty shells with unknown / legacy cost",str(s["new_empty_uncosted_qty"])],
        ["Catalogue stock write-offs",s["catalogue_writeoffs"]],
        ["Cylinder stock write-offs",s["cylinder_writeoffs"]],
        ["Trading result after stock write-offs (before overheads)",s["trading_result_after_writeoffs"] if s["trading_result_costing_complete"] else
         "INCOMPLETE — see stock adjustment costing notes"],
        ["Supplier deposit forfeitures / losses",s["supplier_deposit_forfeited"]],
        ["Result after stock write-offs and supplier deposit losses (before overheads)",
         s["result_after_recorded_losses"] if s["trading_result_costing_complete"] else
         "INCOMPLETE — see stock adjustment costing notes"],
        ["Customer deposits forfeited / retained",s["customer_deposit_forfeited"]],
        ["GST collected",s["gst_collected"]],["GST on purchases (bill-level)",s["gst_paid_on_purchases"]],
        ["Udhaar outstanding (period-end)",snap["udhaar_outstanding"]],
        ["Payable to suppliers (period-end)",snap["payable_to_suppliers"]]]
    story += [Spacer(1,4*mm), para("Summary & balances","section"), table(["Metric","Value"],summary,[120*mm,60*mm]),
              Spacer(1,4*mm), para("Notes","section")]
    story.extend(para("• " + note) for note in data["notes"])
    doc.build(story)
    output.seek(0)
    return output


def _xlsx_report(db, data):
    """Build a readable CA workbook with summaries and supporting registers."""
    import xlsxwriter
    from xlsxwriter.utility import xl_col_to_name

    output = BytesIO()
    book = xlsxwriter.Workbook(output, {"in_memory": True})
    book.set_properties({
        "title": "Agni Gas Agency - Accountant Report",
        "subject": "Period-wise sales, purchases, GST, ledgers, inventory and deposits",
        "author": "Agni Gas Agency",
        "comments": "Generated by Agni Gas Agency management software.",
    })
    navy = "#20364F"
    blue = "#315B7D"
    pale = "#EAF0F5"
    muted = "#5C6B78"
    border = "#D7DEE5"
    title_fmt = book.add_format({"bold": True, "font_size": 18, "font_color": navy})
    subtitle_fmt = book.add_format({"font_size": 10, "font_color": muted})
    section_fmt = book.add_format({"bold": True, "font_size": 12, "font_color": navy,
                                  "bg_color": pale, "bottom": 1, "bottom_color": border})
    header_fmt = book.add_format({"bold": True, "font_color": "white", "bg_color": navy,
                                  "border": 1, "border_color": navy, "text_wrap": True,
                                  "valign": "vcenter"})
    text_fmt = book.add_format({"border": 1, "border_color": border, "valign": "top"})
    wrap_fmt = book.add_format({"border": 1, "border_color": border, "valign": "top", "text_wrap": True})
    money_fmt = book.add_format({"num_format": '₹#,##0.00;[Red]-₹#,##0.00',
                                 "border": 1, "border_color": border})
    number_fmt = book.add_format({"num_format": '#,##0.###', "border": 1, "border_color": border})
    percent_fmt = book.add_format({"num_format": '0.00', "border": 1, "border_color": border})
    total_label_fmt = book.add_format({"bold": True, "bg_color": pale, "top": 1, "top_color": navy})
    total_money_fmt = book.add_format({"bold": True, "bg_color": pale, "top": 1,
                                       "top_color": navy, "num_format": '₹#,##0.00;[Red]-₹#,##0.00'})
    total_number_fmt = book.add_format({"bold": True, "bg_color": pale, "top": 1,
                                        "top_color": navy, "num_format": '#,##0.###'})
    note_fmt = book.add_format({"font_color": muted, "text_wrap": True, "valign": "top"})
    metric_fmt = book.add_format({"bold": True, "font_color": navy, "bg_color": pale,
                                  "border": 1, "border_color": border})
    metric_money_fmt = book.add_format({"bold": True, "font_size": 12, "font_color": navy,
                                        "num_format": '₹#,##0.00;[Red]-₹#,##0.00',
                                        "border": 1, "border_color": border})
    date_fmt = book.add_format({"num_format": "dd-mmm-yyyy", "border": 1, "border_color": border})

    period = data["period"]
    start, end = period["from"], period["to"]
    generated = data["generated_at"]
    costing = data["_costing"]
    cylinder_costs = costing["cylinder_costs"]
    cylinder_uncosted = costing["cylinder_uncosted"]
    cylinder_fallback_by_sale = costing["cylinder_fallback_by_sale"]
    catalog = costing["catalog"]
    catalog_costs = catalog["sale_costs"]
    catalog_fallback = catalog["sale_fallback"]
    catalog_uncosted = catalog["sale_uncosted"]

    def money_rupees(paise):
        return float(int(paise or 0)) / 100

    def write_sheet(name, heading, description, headers, rows, *, money_cols=(), number_cols=(),
                    percent_cols=(), widths=None, total_cols=(), wrap_cols=(), filter_rows=True):
        ws = book.add_worksheet(name)
        ws.hide_gridlines(2)
        ws.set_zoom(90)
        ws.merge_range(0, 0, 0, len(headers)-1, heading, title_fmt)
        ws.merge_range(1, 0, 1, len(headers)-1, description, subtitle_fmt)
        ws.merge_range(2, 0, 2, len(headers)-1,
                       f"Period: {period['label']}  |  {start} to {end}  |  Generated: {generated}", subtitle_fmt)
        header_row = 4
        for col, value in enumerate(headers):
            ws.write(header_row, col, value, header_fmt)
        ws.set_row(header_row, 32)
        first_data_row = header_row + 1
        for r_index, row in enumerate(rows):
            excel_row = first_data_row + r_index
            for c_index, value in enumerate(row):
                if value is None:
                    ws.write_blank(excel_row, c_index, None, wrap_fmt if c_index in wrap_cols else text_fmt)
                elif c_index in money_cols:
                    ws.write_number(excel_row, c_index, money_rupees(value), money_fmt)
                elif c_index in number_cols:
                    ws.write_number(excel_row, c_index, float(value or 0), number_fmt)
                elif c_index in percent_cols:
                    ws.write_number(excel_row, c_index, float(value or 0), percent_fmt)
                else:
                    fmt = wrap_fmt if c_index in wrap_cols else text_fmt
                    ws.write(excel_row, c_index, str(value), fmt)
        last_data_row = first_data_row + len(rows) - 1
        if rows and filter_rows:
            ws.autofilter(header_row, 0, last_data_row, len(headers)-1)
        if total_cols and rows:
            total_row = first_data_row + len(rows)
            ws.write(total_row, 0, "TOTAL", total_label_fmt)
            for col in total_cols:
                letter = xl_col_to_name(col)
                start_excel = first_data_row + 1
                end_excel = last_data_row + 1
                fmt = total_money_fmt if col in money_cols else total_number_fmt
                ws.write_formula(total_row, col, f"=SUM({letter}{start_excel}:{letter}{end_excel})", fmt)
        for col, header in enumerate(headers):
            width = (widths[col] if widths and col < len(widths) else min(max(len(str(header))+4, 14), 26))
            ws.set_column(col, col, width)
        ws.freeze_panes(first_data_row, 0)
        ws.set_landscape()
        ws.fit_to_pages(1, 0)
        ws.repeat_rows(header_row)
        return ws

    # ---------- Main overview ----------
    overview = book.add_worksheet("Overview")
    overview.hide_gridlines(2)
    overview.set_zoom(95)
    overview.merge_range("A1:F1", data["agency_name"], title_fmt)
    overview.merge_range("A2:F2", "ACCOUNTANT'S PERIOD REPORT", section_fmt)
    overview.merge_range("A3:F3", f"{period['label']}  |  {start} to {end}  |  Generated {generated}", subtitle_fmt)
    overview.set_column("A:A", 34)
    overview.set_column("B:B", 19)
    overview.set_column("C:C", 4)
    overview.set_column("D:D", 34)
    overview.set_column("E:E", 19)
    overview.set_column("F:F", 4)
    overview.merge_range("A5:B5", "FINANCIAL SUMMARY", section_fmt)
    overview.merge_range("D5:E5", "BALANCES AT PERIOD END", section_fmt)
    s, k, snap = data["summary"], data["kpis"], data["snapshots"]
    financial_rows = [
        ("Sales billed (incl. GST; excludes refundable deposits)", k["sales"], "money"),
        ("Taxable revenue (excludes GST)", s["taxable_sales"], "money"),
        ("Output GST collected on invoices", s["gst_collected"], "money"),
        ("Cost of goods sold — filled cylinders", s["cogs_cylinders"], "money"),
        ("Cost of goods sold — catalogue items", s["cogs_catalogue"], "money"),
        ("Total cost of goods sold", s["total_cogs"], "money"),
        ("Estimated gross profit before stock losses",
         s["gross_profit"] if s["cogs_costing_complete"] else
         f"INCOMPLETE — {s['cogs_uncosted_units']} sold unit(s) have no cost", "money" if s["cogs_costing_complete"] else "text"),
        ("Catalogue stock reductions / write-offs", s["catalogue_writeoffs"], "money"),
        ("Cylinder stock reductions / write-offs", s["cylinder_writeoffs"], "money"),
        ("Total stock write-offs", s["total_stock_writeoffs"], "money"),
        ("Trading result after stock write-offs (before overheads)",
         s["trading_result_after_writeoffs"] if s["trading_result_costing_complete"] else
         "INCOMPLETE — see stock adjustment costing notes",
         "money" if s["trading_result_costing_complete"] else "text"),
        ("Supplier cylinder deposit forfeitures / losses", s["supplier_deposit_forfeited"], "money"),
        ("Result after stock write-offs and supplier deposit losses (before overheads)",
         s["result_after_recorded_losses"] if s["trading_result_costing_complete"] else
         "INCOMPLETE — see stock adjustment costing notes",
         "money" if s["trading_result_costing_complete"] else "text"),
        ("Customer deposits forfeited / retained", s["customer_deposit_forfeited"], "money"),
        ("Purchases (incl. recorded GST and cylinder deposits)", k["purchases"], "money"),
        ("GST paid on supplier bills (bill-level)", s["gst_paid_on_purchases"], "money"),
        ("Cash received (invoice receipts + later collections)", k["cash_received"], "money"),
        ("Payments made to suppliers", s["paid_to_supplier"], "money"),
        ("New empty cylinders acquired", s["new_empty_purchased_qty"], "number"),
        ("New empty shell acquisition cost capitalised", s["new_empty_shell_acquisition_cost"], "money"),
        ("Gross recorded new-empty shell cost to date (before disposals / depreciation)", s["new_empty_shell_gross_cost_to_date"], "money"),
        ("New empty cylinders with recorded shell cost", s["new_empty_costed_qty"], "number"),
        ("New empty cylinders with unknown / legacy shell cost", s["new_empty_uncosted_qty"], "number"),
        ("Supplier deposits paid for new empty cylinders", s["new_empty_supplier_deposit_paid"], "money"),
        ("New empty cylinders issued to customers", s["new_empty_issued_qty"], "number"),
        ("Customer deposits collected for new empty cylinders", s["new_empty_customer_deposit_received"], "money"),
        ("COGS costing status", "Complete" if s["cogs_costing_complete"] else
         f"INCOMPLETE — {s['cogs_uncosted_units']} sold unit(s) uncosted", "text"),
    ]
    for index, (label, value, kind) in enumerate(financial_rows, 5):
        overview.write(index, 0, label, text_fmt)
        if kind == "money":
            overview.write_number(index, 1, float(value or 0), money_fmt)
        elif kind == "number":
            overview.write_number(index, 1, float(value or 0), number_fmt)
        else:
            overview.write(index, 1, str(value), wrap_fmt)
    balance_rows = [
        ("Customer receivables / udhaar", snap["udhaar_outstanding"]),
        ("Payables to suppliers", snap["payable_to_suppliers"]),
        ("Supplier cylinder deposits (net balance)", snap["supplier_cylinder_deposits"]),
        ("Customer cylinder deposits (net balance)", snap["customer_cylinder_deposits"]),
    ]
    for index, (label, value) in enumerate(balance_rows, 5):
        overview.write(index, 3, label, text_fmt)
        overview.write_number(index, 4, money_rupees(int(round(float(value) * 100))), money_fmt)
    overview.merge_range("D12:E12", f"Balances are calculated as of {snap['as_of']}.", note_fmt)
    how_to_row = 6 + len(financial_rows)
    overview.merge_range(how_to_row, 0, how_to_row, 4, "HOW TO READ THIS WORKBOOK", section_fmt)
    how_to = [
        "1. Start with Overview. It summarises the chosen period and balances as at the period end.",
        "2. Sales Register is one row per invoice; Sales Lines contains individual goods/deposit lines, HSN, GST splits and FIFO cost.",
        "3. Purchase Bills is one row per supplier bill; Purchase Items lists individual cylinder and catalogue-item quantities, rates and deposit portions.",
        "4. Customer Receipts and Supplier Payments use the date money moved. Party ledgers show period opening and closing balances.",
        "5. Sales GST and Purchase GST help reconcile output/input tax. Purchase GST is stored only at supplier-bill level in this app.",
        "6. Inventory & COGS shows FIFO cost of goods sold. Period-end Stock reconstructs on-hand stock and its cost as at the report end date.",
        "7. Cylinder Deposits and New Empty Cylinders distinguish shell acquisition costs from recoverable supplier deposits and refundable customer deposits.",
        "8. Reconciliation compares invoice/bill headers with their saved detail lines. Investigate every REVIEW or LEGACY row.",
        "9. Cancelled Documents are shown for audit but excluded from the financial totals.",
    ]
    for index, text in enumerate(how_to, how_to_row + 1):
        overview.merge_range(index, 0, index, 4, text, note_fmt)
        overview.set_row(index, 28)
    overview.freeze_panes(5, 0)

    # ---------- Sales register: one row per invoice ----------
    invoice_rows = []
    invoice_data = db.execute(
        "SELECT s.id,s.number,s.sale_date,s.taxable_paise,s.gst_paise,s.cgst_paise,s.sgst_paise,s.igst_paise,"
        "s.deposit_received_paise,s.deposit_refunded_paise,s.total_paise,s.paid_paise,s.customer_id,s.note,"
        "c.name customer_name,c.gstin,"
        "(SELECT COUNT(*) FROM sale_lines sl WHERE sl.sale_id=s.id) line_count,"
        "(SELECT COALESCE(SUM(sl.amount_paise),0) FROM sale_lines sl WHERE sl.sale_id=s.id) line_total "
        "FROM sales s LEFT JOIN customers c ON c.id=s.customer_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? ORDER BY s.sale_date,s.number",
        (start, end),
    ).fetchall()
    allocation_cache = {}
    for r in invoice_data:
        paid_at_sale = int(r["paid_paise"] or 0)
        credits_applied = 0
        if r["customer_id"] is not None:
            cid = int(r["customer_id"])
            if cid not in allocation_cache:
                allocation_cache[cid] = customer_allocation_map(db, cid, as_of_date=end)
            allocation = allocation_cache[cid].get(int(r["id"]))
            if allocation:
                paid = int(allocation["paid_paise"])
                credits_applied = int(allocation["credits_applied_paise"])
                due = int(allocation["due_paise"])
            else:
                paid, due = paid_at_sale, max(0, int(r["total_paise"] or 0) - paid_at_sale)
        else:
            paid, due = paid_at_sale, max(0, int(r["total_paise"] or 0) - paid_at_sale)
        has_lines = int(r["line_count"] or 0) > 0
        taxable = int(r["taxable_paise"] or 0)
        if not taxable and not has_lines:
            taxable = max(0, int(r["total_paise"] or 0) - int(r["gst_paise"] or 0)
                          - int(r["deposit_received_paise"] or 0) + int(r["deposit_refunded_paise"] or 0))
        gst = int(r["gst_paise"] or 0)
        invoice_rows.append([
            r["number"], r["sale_date"], r["customer_name"] or "Walk-in customer", r["gstin"],
            taxable, int(r["cgst_paise"] or 0), int(r["sgst_paise"] or 0), int(r["igst_paise"] or 0),
            gst, taxable + gst, int(r["deposit_received_paise"] or 0) - int(r["deposit_refunded_paise"] or 0),
            int(r["total_paise"] or 0), paid_at_sale, credits_applied, paid, due,
            r["note"] or ("Line details are unavailable for this legacy invoice." if not has_lines else ""),
        ])
    write_sheet(
        "Sales Register", "SALES INVOICE REGISTER", "One row per active invoice. Customer receipts and advances are allocated oldest-open-invoice-first through the report end date; they are separated from the amount received when the invoice was first saved.",
        ["Invoice Ref", "Date", "Customer", "Customer GSTIN", "Taxable Sales", "CGST", "SGST", "IGST",
         "Output GST", "Sales incl. GST excl. Deposits", "Net Customer Deposit", "Invoice Total incl. Deposits",
         "Received on Invoice", "Customer Credits Applied", "Total Settled", "Balance Due / Advance", "Notes"],
        invoice_rows, money_cols=tuple(range(4,16)), widths=(16,13,26,18,16,14,14,14,15,22,19,23,19,22,18,20,42),
        wrap_cols=(16,), total_cols=tuple(range(4,16)),
    )

    # ---------- Sales lines: saved HSN/tax details and COGS allocation ----------
    sales_line_rows = []
    line_rows = db.execute(
        "SELECT s.id sale_id,s.number,s.sale_date,s.total_paise,s.paid_paise,s.gst_paise,"
        "c.name customer_name,c.gstin,sl.line_no,sl.kind,sl.action,sl.description,sl.hsn,sl.unit,"
        "sl.qty_milli,sl.rate_paise,sl.discount_paise,sl.taxable_paise,sl.gst_rate_bp,"
        "sl.cgst_paise,sl.sgst_paise,sl.igst_paise,sl.amount_paise,sl.retained_paise,"
        "sl.item_id,sl.cylinder_type_id,sl.detail FROM sales s "
        "JOIN sale_lines sl ON sl.sale_id=s.id LEFT JOIN customers c ON c.id=s.customer_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? ORDER BY s.sale_date,s.number,sl.line_no,sl.id",
        (start, end),
    ).fetchall()
    cyl_qtys, catalog_qtys = defaultdict(int), defaultdict(int)
    for r in line_rows:
        if r["kind"] != "product":
            continue
        if r["action"] in ("refill", "new_full") and r["cylinder_type_id"] is not None:
            cyl_qtys[(r["sale_id"], r["cylinder_type_id"])] += int(r["qty_milli"] or 0)
        elif r["action"] == "item" and r["item_id"] is not None:
            catalog_qtys[(r["sale_id"], r["item_id"])] += int(r["qty_milli"] or 0)

    for r in line_rows:
        cost = margin = None
        if r["kind"] == "product" and r["action"] in ("refill", "new_full") and r["cylinder_type_id"] is not None:
            key = (r["sale_id"], r["cylinder_type_id"])
            q_total = cyl_qtys.get(key, 0)
            cost_total = int(cylinder_costs.get(key, 0))
            cost = cost_total * int(r["qty_milli"] or 0) // q_total if q_total else 0
            if not cylinder_uncosted.get(key, 0):
                margin = int(r["taxable_paise"] or 0) - cost
        elif r["kind"] == "product" and r["action"] == "item" and r["item_id"] is not None:
            key = (r["sale_id"], r["item_id"])
            q_total = catalog_qtys.get(key, 0)
            cost_total = int(catalog_costs.get(key, 0))
            cost = cost_total * int(r["qty_milli"] or 0) // q_total if q_total else 0
            if not catalog_uncosted.get(key, 0):
                margin = int(r["taxable_paise"] or 0) - cost
        sales_line_rows.append([
            r["number"], r["sale_date"], r["customer_name"] or "Walk-in customer", r["kind"],
            r["description"], r["action"], r["hsn"], int(r["qty_milli"] or 0) / 1000, r["unit"],
            int(r["rate_paise"] or 0), int(r["discount_paise"] or 0), int(r["taxable_paise"] or 0),
            (float(r["gst_rate_bp"]) / 100 if r["gst_rate_bp"] is not None else None),
            int(r["cgst_paise"] or 0), int(r["sgst_paise"] or 0), int(r["igst_paise"] or 0),
            int(r["amount_paise"] or 0), int(r["retained_paise"] or 0), cost, margin, r["detail"],
        ])
    # Legacy invoices have no permanent line snapshots. Include one clearly-labelled summary row.
    for r in db.execute(
        "SELECT s.id,s.number,s.sale_date,s.total_paise,s.gst_paise,s.taxable_paise,s.deposit_received_paise,"
        "s.deposit_refunded_paise,c.name customer_name FROM sales s LEFT JOIN customers c ON c.id=s.customer_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? "
        "AND NOT EXISTS(SELECT 1 FROM sale_lines sl WHERE sl.sale_id=s.id)", (start, end),
    ):
        legacy_taxable = int(r["taxable_paise"] or 0) or max(
            0, int(r["total_paise"] or 0) - int(r["gst_paise"] or 0)
            - int(r["deposit_received_paise"] or 0) + int(r["deposit_refunded_paise"] or 0))
        legacy_cost = 0
        legacy_uncosted = False
        for si in db.execute("SELECT cylinder_type_id,qty_out FROM sale_items WHERE sale_id=?", (r["id"],)):
            key = (r["id"], si["cylinder_type_id"])
            legacy_cost += int(cylinder_costs.get(key, 0))
            legacy_uncosted = legacy_uncosted or bool(cylinder_uncosted.get(key, 0))
        sales_line_rows.append([
            r["number"], r["sale_date"], r["customer_name"] or "Walk-in customer", "legacy invoice",
            "Legacy invoice summary — item, HSN and line tax split unavailable", "legacy", None,
            None, None, None, None, legacy_taxable, None, None, None, None,
            legacy_taxable + int(r["gst_paise"] or 0), None, legacy_cost,
            None if legacy_uncosted else legacy_taxable - legacy_cost,
            "Use the original invoice for item-wise tax/quantity details.",
        ])
    sales_line_rows.sort(key=lambda row: (row[1] or "", row[0], str(row[4])))
    sales_lines_ws = write_sheet(
        "Sales Lines", "SALES ITEM & TAX DETAILS", "One row per saved invoice line. Includes HSN, taxable value, GST split and FIFO COGS; refundable deposit lines have no sales revenue or COGS.",
        ["Invoice Ref", "Date", "Customer", "Line Type", "Item / Description", "Action", "HSN/SAC", "Quantity",
         "Unit", "Rate", "Discount", "Taxable Value", "GST Rate (%)", "CGST", "SGST", "IGST",
         "Line Total", "Deposit Retained", "FIFO COGS", "Gross Margin", "Notes"],
        sales_line_rows, money_cols=(9,10,11,13,14,15,16,17,18,19), number_cols=(7,), percent_cols=(12,),
        widths=(16,13,26,16,38,15,14,12,10,14,14,16,13,14,14,14,16,17,14,16,42), wrap_cols=(4,20),
        total_cols=(11,13,14,15,16,17,18,19),
    )
    if not data["summary"]["cogs_costing_complete"] and sales_line_rows:
        total_row = 5 + len(sales_line_rows)
        sales_lines_ws.write(total_row, 18, "INCOMPLETE", total_label_fmt)
        sales_lines_ws.write(total_row, 19, "INCOMPLETE", total_label_fmt)

    # ---------- Purchase registers ----------
    purchase_rows = []
    for r in db.execute(
        "SELECT p.number,p.supplier_invoice_number,p.purchase_date,p.subtotal_paise,p.gst_percent,p.gst_paise,p.total_paise,"
        "p.supplier_bill_name,p.note,s.name supplier_name,s.gstin "
        "FROM purchases p JOIN suppliers s ON s.id=p.supplier_id "
        "WHERE p.status='active' AND p.purchase_date BETWEEN ? AND ? ORDER BY p.purchase_date,p.number",
        (start, end),
    ):
        purchase_rows.append([
            r["number"], r["supplier_invoice_number"] or "", r["purchase_date"],
            r["supplier_name"], r["gstin"], r["supplier_bill_name"],
            int(r["subtotal_paise"] or 0), float(r["gst_percent"] or 0), int(r["gst_paise"] or 0),
            int(r["total_paise"] or 0), r["note"],
        ])
    write_sheet(
        "Purchase Bills", "PURCHASE BILL REGISTER", "One row per active supplier bill. Supplier Invoice No. is the number from the supplier's tax invoice; Agni System Ref is only the app's internal reference. Blank supplier invoice numbers need checking against the original attachment.",
        ["Agni System Ref", "Supplier Invoice No.", "Invoice Date", "Supplier", "Supplier GSTIN",
         "Original Bill Attachment", "Recorded Bill Subtotal", "Recorded GST Rate (%)", "Recorded GST Amount",
         "Bill Total", "Notes"], purchase_rows,
        money_cols=(6,8,9), percent_cols=(7,), widths=(16,22,14,28,18,30,19,18,19,17,36), wrap_cols=(5,10),
        total_cols=(6,8,9),
    )

    purchase_item_rows = []
    for r in db.execute(
        "SELECT pi.*,p.number,p.supplier_invoice_number,p.purchase_date,s.name supplier_name FROM purchase_items pi "
        "JOIN purchases p ON p.id=pi.purchase_id JOIN suppliers s ON s.id=p.supplier_id "
        "WHERE p.status='active' AND p.purchase_date BETWEEN ? AND ? ORDER BY p.purchase_date,p.number,pi.id",
        (start, end),
    ):
        if r["full_in_qty"]:
            purchase_item_rows.append([r["number"],r["supplier_invoice_number"] or "",r["purchase_date"],r["supplier_name"],"Cylinder stock",
                "Full cylinder / gas stock",r["full_in_qty"],"NOS",int(r["rate_paise"] or 0),
                int(r["full_in_qty"] or 0)*int(r["rate_paise"] or 0),"Inventory cost; excludes security deposit"])
        if r["new_empty_qty"]:
            shell_rate = int(r["new_empty_cost_paise"] or 0)
            purchase_item_rows.append([r["number"],r["supplier_invoice_number"] or "",r["purchase_date"],r["supplier_name"],"Cylinder asset",
                "New empty cylinder — shell acquisition cost",r["new_empty_qty"],"NOS",shell_rate,
                int(r["new_empty_qty"] or 0)*shell_rate,
                "Capitalised cylinder-shell asset; separate from supplier security deposit and not immediate COGS" if shell_rate else
                "LEGACY / UNPRICED: shell cost was not recorded; reconcile against original supplier bill"])
            purchase_item_rows.append([r["number"],r["supplier_invoice_number"] or "",r["purchase_date"],r["supplier_name"],"Cylinder deposit",
                "New empty cylinder — supplier security deposit",r["new_empty_qty"],"NOS",
                int(r["security_rate_paise"] or 0),int(r["new_empty_qty"] or 0)*int(r["security_rate_paise"] or 0),
                "Recoverable supplier deposit; not ordinary COGS"])
        if r["new_full_qty"]:
            purchase_item_rows.append([r["number"],r["supplier_invoice_number"] or "",r["purchase_date"],r["supplier_name"],"Cylinder deposit",
                "New full cylinder — supplier security deposit",r["new_full_qty"],"NOS",
                int(r["security_rate_paise"] or 0),int(r["new_full_qty"] or 0)*int(r["security_rate_paise"] or 0),
                "Recoverable supplier deposit; not ordinary COGS"])
        if r["empty_out_qty"]:
            purchase_item_rows.append([r["number"],r["supplier_invoice_number"] or "",r["purchase_date"],r["supplier_name"],"Cylinder movement",
                "Empty cylinders returned to supplier",r["empty_out_qty"],"NOS",None,0,"Stock movement; no purchase cost recorded"])
    for r in db.execute(
        "SELECT pci.*,p.number,p.supplier_invoice_number,p.purchase_date,s.name supplier_name FROM purchase_catalog_items pci "
        "JOIN purchases p ON p.id=pci.purchase_id JOIN suppliers s ON s.id=p.supplier_id "
        "WHERE p.status='active' AND p.purchase_date BETWEEN ? AND ? ORDER BY p.purchase_date,p.number,pci.id",
        (start, end),
    ):
        purchase_item_rows.append([
            r["number"],r["supplier_invoice_number"] or "",r["purchase_date"],r["supplier_name"],"Catalogue item",r["item_name"],
            int(r["quantity_milli"] or 0)/1000,r["unit"],int(r["rate_paise"] or 0),int(r["amount_paise"] or 0),
            "Supplier purchase-line rate; GST recorded at purchase-bill level",
        ])
    purchase_item_rows.sort(key=lambda row: (row[2] or "", row[0], row[4], row[5]))
    write_sheet(
        "Purchase Items", "PURCHASE ITEM DETAILS", "Item-level purchase quantities and saved rates. Purchase GST is not stored by item/HSN in this app version.",
        ["Agni System Ref", "Supplier Invoice No.", "Date", "Supplier", "Category", "Item / Movement",
         "Quantity", "Unit", "Unit Rate", "Line Cost / Deposit", "Accounting Treatment / Notes"], purchase_item_rows,
        money_cols=(8,9), number_cols=(6,), widths=(16,22,13,26,19,42,12,10,15,19,50), wrap_cols=(5,10),
        total_cols=(6,9),
    )

    # ---------- Receipts and supplier payments ----------
    receipt_rows = []
    for r in db.execute(
        "SELECT s.number,s.sale_date,s.paid_paise,s.received_in,c.name customer_name "
        "FROM sales s LEFT JOIN customers c ON c.id=s.customer_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? AND s.paid_paise<>0 ORDER BY s.sale_date,s.number",
        (start, end),
    ):
        receipt_rows.append([r["sale_date"],r["number"],r["customer_name"] or "Walk-in customer",
                             "Receipt on invoice",r["received_in"],int(r["paid_paise"] or 0),
                             "Includes any refundable deposit collected on this invoice"])
    for r in db.execute(
        "SELECT p.payment_date,p.number,p.amount_paise,p.received_in,p.note,c.name customer_name "
        "FROM payments p JOIN customers c ON c.id=p.customer_id "
        "WHERE p.status='active' AND p.payment_date BETWEEN ? AND ? ORDER BY p.payment_date,p.number",
        (start, end),
    ):
        receipt_rows.append([r["payment_date"],r["number"],r["customer_name"],"Later customer collection",
                             r["received_in"],int(r["amount_paise"] or 0),r["note"]])
    receipt_rows.sort(key=lambda row: (row[0] or "", row[1]))
    write_sheet(
        "Customer Receipts", "CUSTOMER RECEIPTS", "Cash/bank receipts are reported on the date received. Later udhaar collections are not backdated to the original invoice.",
        ["Date", "Receipt / Invoice Ref", "Customer", "Receipt Type", "Received In", "Amount", "Notes"],
        receipt_rows, money_cols=(5,), widths=(13,20,28,28,16,16,42), wrap_cols=(6,), total_cols=(5,),
    )

    supplier_payment_rows = []
    for r in db.execute(
        "SELECT sp.payment_date,sp.number,s.name supplier_name,sp.purchase_id,p.number purchase_number,"
        "sp.paid_from,sp.amount_paise,sp.note FROM supplier_payments sp "
        "JOIN suppliers s ON s.id=sp.supplier_id LEFT JOIN purchases p ON p.id=sp.purchase_id "
        "WHERE sp.status='active' AND sp.payment_date BETWEEN ? AND ? ORDER BY sp.payment_date,sp.number",
        (start, end),
    ):
        supplier_payment_rows.append([r["payment_date"],r["number"],r["supplier_name"],r["purchase_number"],
                                      r["paid_from"],int(r["amount_paise"] or 0),r["note"]])
    write_sheet(
        "Supplier Payments", "SUPPLIER PAYMENT REGISTER", "Outgoing payments are reported on payment date. Payments may be linked to a purchase bill or recorded as a general supplier payment/advance.",
        ["Date", "Payment Ref", "Supplier", "Linked Purchase Ref", "Paid From", "Amount", "Notes"],
        supplier_payment_rows, money_cols=(5,), widths=(13,18,28,22,16,16,40), wrap_cols=(6,), total_cols=(5,),
    )

    # ---------- Party ledgers with opening, movement and closing balance ----------
    customer_ledger_rows = []
    for c in db.execute("SELECT id,name,opening_balance_paise FROM customers ORDER BY name COLLATE NOCASE"):
        before_sales = db.execute(
            "SELECT COALESCE(SUM(total_paise-paid_paise),0) FROM sales WHERE customer_id=? AND status='active' AND sale_date<?",
            (c["id"], start),
        ).fetchone()[0]
        before_payments = db.execute(
            "SELECT COALESCE(SUM(amount_paise),0) FROM payments WHERE customer_id=? AND status='active' AND payment_date<?",
            (c["id"], start),
        ).fetchone()[0]
        opening = int(c["opening_balance_paise"] or 0) + int(before_sales or 0) - int(before_payments or 0)
        events = []
        for r in db.execute(
            "SELECT number,sale_date,total_paise,paid_paise FROM sales WHERE customer_id=? AND status='active' "
            "AND sale_date BETWEEN ? AND ?", (c["id"], start, end)):
            total, paid = int(r["total_paise"] or 0), int(r["paid_paise"] or 0)
            events.append((r["sale_date"],0,r["number"],"Sales invoice",max(0,total),max(0,-total)))
            if paid:
                events.append((r["sale_date"],1,r["number"],"Receipt on invoice",max(0,-paid),max(0,paid)))
        for r in db.execute(
            "SELECT number,payment_date,amount_paise FROM payments WHERE customer_id=? AND status='active' "
            "AND payment_date BETWEEN ? AND ?", (c["id"], start, end)):
            events.append((r["payment_date"],2,r["number"],"Customer collection",0,int(r["amount_paise"] or 0)))
        if not events and opening == 0:
            continue
        balance = opening
        customer_ledger_rows.append([start, c["name"], "Opening balance", "", max(0,opening),max(0,-opening),balance])
        for day, _seq, ref, label, debit, credit in sorted(events):
            balance += debit - credit
            customer_ledger_rows.append([day,c["name"],label,ref,debit,credit,balance])
        customer_ledger_rows.append([end,c["name"],"Closing balance","",None,None,balance])

    write_sheet(
        "Customer Ledger", "CUSTOMER LEDGERS", "Positive running balances are amounts receivable from customers; negative balances are customer advances.",
        ["Date", "Customer", "Transaction", "Reference", "Debit", "Credit", "Running Balance"],
        customer_ledger_rows, money_cols=(4,5,6), widths=(13,28,25,18,16,16,18), total_cols=(),
    )

    supplier_ledger_rows = []
    for sup in db.execute("SELECT id,name,opening_balance_paise FROM suppliers ORDER BY name COLLATE NOCASE"):
        before_purchases = db.execute(
            "SELECT COALESCE(SUM(total_paise),0) FROM purchases WHERE supplier_id=? AND status='active' AND purchase_date<?",
            (sup["id"], start),
        ).fetchone()[0]
        before_paid = db.execute(
            "SELECT COALESCE(SUM(amount_paise),0) FROM supplier_payments WHERE supplier_id=? AND status='active' AND payment_date<?",
            (sup["id"], start),
        ).fetchone()[0]
        opening = int(sup["opening_balance_paise"] or 0) + int(before_purchases or 0) - int(before_paid or 0)
        events = []
        for r in db.execute(
            "SELECT number,purchase_date,total_paise FROM purchases WHERE supplier_id=? AND status='active' "
            "AND purchase_date BETWEEN ? AND ?", (sup["id"], start, end)):
            events.append((r["purchase_date"],0,r["number"],"Purchase bill",int(r["total_paise"] or 0),0))
        for r in db.execute(
            "SELECT number,payment_date,amount_paise FROM supplier_payments WHERE supplier_id=? AND status='active' "
            "AND payment_date BETWEEN ? AND ?", (sup["id"], start, end)):
            events.append((r["payment_date"],1,r["number"],"Payment to supplier",0,int(r["amount_paise"] or 0)))
        if not events and opening == 0:
            continue
        balance = opening
        supplier_ledger_rows.append([start,sup["name"],"Opening balance","",max(0,opening),max(0,-opening),balance])
        for day, _seq, ref, label, debit, credit in sorted(events):
            balance += debit - credit
            supplier_ledger_rows.append([day,sup["name"],label,ref,debit,credit,balance])
        supplier_ledger_rows.append([end,sup["name"],"Closing balance","",None,None,balance])
    write_sheet(
        "Supplier Ledger", "SUPPLIER LEDGERS", "Positive running balances are amounts payable to suppliers; negative balances are supplier advances.",
        ["Date", "Supplier", "Transaction", "Reference", "Debit", "Credit", "Running Balance"],
        supplier_ledger_rows, money_cols=(4,5,6), widths=(13,28,25,18,16,16,18),
    )

    # ---------- Reconciliation checks ----------
    reconciliation_rows = []
    for r in db.execute(
        "SELECT s.id,s.number,s.sale_date,s.total_paise,c.name party,"
        "(SELECT COUNT(*) FROM sale_lines sl WHERE sl.sale_id=s.id) line_count,"
        "(SELECT COALESCE(SUM(sl.amount_paise),0) FROM sale_lines sl WHERE sl.sale_id=s.id) detail_total "
        "FROM sales s LEFT JOIN customers c ON c.id=s.customer_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? ORDER BY s.sale_date,s.number", (start, end),
    ):
        if not int(r["line_count"] or 0):
            reconciliation_rows.append(["Sales invoice",r["number"],"",r["sale_date"],r["party"] or "Walk-in customer",
                                        int(r["total_paise"] or 0),None,None,
                                        "LEGACY — no saved invoice-line detail"])
            continue
        header_value, detail_value = int(r["total_paise"] or 0), int(r["detail_total"] or 0)
        difference = header_value - detail_value
        reconciliation_rows.append(["Sales invoice",r["number"],"",r["sale_date"],r["party"] or "Walk-in customer",
                                    header_value,detail_value,difference,"MATCH" if difference == 0 else "REVIEW — investigate difference"])
    for r in db.execute(
        "SELECT p.id,p.number,p.supplier_invoice_number,p.purchase_date,p.subtotal_paise,s.name party,"
        "(SELECT COALESCE(SUM(pi.amount_paise),0) FROM purchase_items pi WHERE pi.purchase_id=p.id) + "
        "(SELECT COALESCE(SUM(pci.amount_paise),0) FROM purchase_catalog_items pci WHERE pci.purchase_id=p.id) detail_total "
        "FROM purchases p JOIN suppliers s ON s.id=p.supplier_id "
        "WHERE p.status='active' AND p.purchase_date BETWEEN ? AND ? ORDER BY p.purchase_date,p.number", (start, end),
    ):
        header_value, detail_value = int(r["subtotal_paise"] or 0), int(r["detail_total"] or 0)
        difference = header_value - detail_value
        reconciliation_rows.append(["Purchase bill",r["number"],r["supplier_invoice_number"] or "",
                                    r["purchase_date"],r["party"],header_value,detail_value,difference,
                                    "MATCH" if difference == 0 else "REVIEW — investigate difference"])
    reconciliation_rows.sort(key=lambda row: (row[3] or "", row[0], row[1]))
    write_sheet(
        "Reconciliation", "DOCUMENT / LINE RECONCILIATION", "Compares invoice/bill headers with saved transaction line details. LEGACY rows have no saved sales-line snapshot; REVIEW rows need manual checking against the source document.",
        ["Document Type", "Agni System Ref", "Supplier Invoice No.", "Date", "Customer / Supplier",
         "Header Value", "Detail Lines Total", "Difference", "Result"],
        reconciliation_rows, money_cols=(5,6,7), widths=(19,18,22,13,30,18,20,18,42), wrap_cols=(8,),
    )

    # ---------- GST summaries ----------
    gst_sales_rows = []
    grouped_gst = {}
    for r in db.execute(
        "SELECT COALESCE(sl.hsn,'Not recorded') hsn,sl.gst_rate_bp,"
        "SUM(sl.taxable_paise) taxable,SUM(sl.cgst_paise) cgst,SUM(sl.sgst_paise) sgst,SUM(sl.igst_paise) igst "
        "FROM sale_lines sl JOIN sales s ON s.id=sl.sale_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? AND sl.kind='product' "
        "GROUP BY COALESCE(sl.hsn,'Not recorded'),sl.gst_rate_bp ORDER BY hsn,sl.gst_rate_bp",
        (start, end),
    ):
        gst_sales_rows.append([r["hsn"],(float(r["gst_rate_bp"])/100 if r["gst_rate_bp"] is not None else None),
                               int(r["taxable"] or 0),int(r["cgst"] or 0),int(r["sgst"] or 0),int(r["igst"] or 0)])
    legacy_gst = db.execute(
        "SELECT COALESCE(SUM(CASE WHEN COALESCE(s.taxable_paise,0)<>0 THEN s.taxable_paise "
        "ELSE MAX(0,s.total_paise-COALESCE(s.gst_paise,0)) END),0) taxable,"
        "COALESCE(SUM(s.cgst_paise),0) cgst,COALESCE(SUM(s.sgst_paise),0) sgst,COALESCE(SUM(s.igst_paise),0) igst "
        "FROM sales s WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? "
        "AND NOT EXISTS(SELECT 1 FROM sale_lines sl WHERE sl.sale_id=s.id)", (start, end),
    ).fetchone()
    if any(int(legacy_gst[k] or 0) for k in ("taxable","cgst","sgst","igst")):
        gst_sales_rows.append(["Legacy invoices — HSN/rate split unavailable",None,
                               int(legacy_gst["taxable"] or 0),int(legacy_gst["cgst"] or 0),
                               int(legacy_gst["sgst"] or 0),int(legacy_gst["igst"] or 0)])
    write_sheet(
        "Sales GST", "OUTWARD GST SUMMARY", "Active sales invoice lines grouped by HSN/SAC and rate. Legacy invoices without line snapshots are shown separately.",
        ["HSN/SAC", "GST Rate (%)", "Taxable Value", "CGST", "SGST", "IGST"], gst_sales_rows,
        money_cols=(2,3,4,5), percent_cols=(1,), widths=(34,16,18,16,16,16), total_cols=(2,3,4,5),
    )
    purchase_gst_rows = []
    for r in db.execute(
        "SELECT p.number,p.supplier_invoice_number,p.purchase_date,s.name supplier_name,s.gstin,p.subtotal_paise,p.gst_percent,p.gst_paise,p.total_paise "
        "FROM purchases p JOIN suppliers s ON s.id=p.supplier_id "
        "WHERE p.status='active' AND p.purchase_date BETWEEN ? AND ? ORDER BY p.purchase_date,p.number",
        (start, end),
    ):
        purchase_gst_rows.append([r["number"],r["supplier_invoice_number"] or "",r["purchase_date"],
                                  r["supplier_name"],r["gstin"],int(r["subtotal_paise"] or 0),
                                  float(r["gst_percent"] or 0),int(r["gst_paise"] or 0),int(r["total_paise"] or 0)])
    write_sheet(
        "Purchase GST", "INPUT GST — SUPPLIER BILL SUMMARY", "Purchase tax is stored at bill level only. This is not an item-wise ITC register; reconcile every bill with the supplier's original tax invoice and GST portal records.",
        ["Agni System Ref", "Supplier Invoice No.", "Invoice Date", "Supplier", "Supplier GSTIN",
         "Recorded Bill Subtotal", "Recorded GST Rate (%)", "Recorded GST Amount", "Bill Total"],
        purchase_gst_rows, money_cols=(5,7,8), percent_cols=(6,),
        widths=(16,22,14,28,18,19,18,19,17), total_cols=(5,7,8),
    )

    # ---------- Costing and stock adjustment schedules ----------
    inventory_rows = []
    # Catalogue sales COGS by item.
    for r in db.execute(
        "SELECT sl.item_id,sl.description,sl.unit,SUM(sl.qty_milli) qty,SUM(sl.taxable_paise) taxable "
        "FROM sale_lines sl JOIN sales s ON s.id=sl.sale_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? AND sl.kind='product' AND sl.action='item' "
        "GROUP BY sl.item_id,sl.description,sl.unit ORDER BY sl.description COLLATE NOCASE", (start, end)):
        iid = int(r["item_id"])
        keys = [key for key in catalog_costs if key[1] == iid]
        item_cost = sum(int(catalog_costs[key]) for key in keys)
        fallback_qty = sum(int(catalog_fallback.get(key, 0)) for key in keys)
        unknown_qty = sum(int(catalog_uncosted.get(key, 0)) for key in keys)
        inventory_rows.append(["Catalogue item",r["description"],int(r["qty"] or 0)/1000,
                               int(r["taxable"] or 0),item_cost,
                               None if unknown_qty else int(r["taxable"] or 0)-item_cost,
                               fallback_qty/1000,unknown_qty/1000,
                               "FIFO from purchase lines; fallback quantities are estimates"])
    # Cylinder gas cost by type (security deposits are not part of this cost).
    cylinder_groups = db.execute(
        "SELECT sl.cylinder_type_id,sl.description,SUM(sl.qty_milli) qty,SUM(sl.taxable_paise) taxable "
        "FROM sale_lines sl JOIN sales s ON s.id=sl.sale_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? AND sl.kind='product' "
        "AND sl.action IN ('refill','new_full') GROUP BY sl.cylinder_type_id,sl.description",
        (start, end),
    ).fetchall()
    for r in cylinder_groups:
        tid = int(r["cylinder_type_id"])
        keys = [key for key in cylinder_costs if key[1] == tid]
        item_cost = sum(int(cylinder_costs[key]) for key in keys)
        qty = int(r["qty"] or 0) / 1000
        fallback_qty = sum(int(cylinder_fallback_by_sale.get(key, 0)) for key in keys)
        unknown_qty = sum(int(cylinder_uncosted.get(key, 0)) for key in keys)
        inventory_rows.append(["Filled cylinder / LPG",r["description"],qty,int(r["taxable"] or 0),item_cost,
                               None if unknown_qty else int(r["taxable"] or 0)-item_cost,fallback_qty,unknown_qty,
                               "FIFO cost of full-cylinder stock; excludes refundable cylinder deposits"])
    # Legacy cylinder sales without sale_lines.
    legacy_cyl = db.execute(
        "SELECT si.cylinder_type_id,ct.name,SUM(si.qty_out) qty,SUM(si.amount_paise) taxable "
        "FROM sale_items si JOIN sales s ON s.id=si.sale_id JOIN cylinder_types ct ON ct.id=si.cylinder_type_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? "
        "AND NOT EXISTS(SELECT 1 FROM sale_lines sl WHERE sl.sale_id=s.id) "
        "GROUP BY si.cylinder_type_id,ct.name", (start, end))
    for r in legacy_cyl:
        tid = int(r["cylinder_type_id"])
        keys = [key for key in cylinder_costs if key[1] == tid]
        item_cost = sum(int(cylinder_costs[key]) for key in keys)
        unknown_qty = sum(int(cylinder_uncosted.get(key, 0)) for key in keys)
        fallback_qty = sum(int(cylinder_fallback_by_sale.get(key, 0)) for key in keys)
        inventory_rows.append(["Legacy cylinder sales",r["name"],int(r["qty"] or 0),int(r["taxable"] or 0),item_cost,
                               None if unknown_qty else int(r["taxable"] or 0)-item_cost,fallback_qty,unknown_qty,
                               "Legacy invoice lines; verify source invoice details"])
    inventory_ws = write_sheet(
        "Inventory & COGS", "INVENTORY COSTING & GROSS MARGIN", "Gross margin uses taxable sales (excluding GST) less FIFO cost. Opening/adjustment stock with no historical cost is estimated at the saved purchase rate.",
        ["Category", "Item", "Quantity Sold", "Taxable Sales", "FIFO COGS", "Gross Margin", "Fallback Qty", "Uncosted Qty", "Costing Basis"],
        inventory_rows, money_cols=(3,4,5), number_cols=(2,6,7), widths=(24,38,16,18,16,18,15,15,54),
        wrap_cols=(8,), total_cols=(2,3,4,5,6,7),
    )
    if any(float(row[7] or 0) > 0 for row in inventory_rows):
        total_row = 5 + len(inventory_rows)
        inventory_ws.write(total_row, 4, "INCOMPLETE", total_label_fmt)
        inventory_ws.write(total_row, 5, "INCOMPLETE", total_label_fmt)
    # ---------- Stock adjustments and period-end inventory ----------
    catalog_adjustment_rows = []
    for r in catalog["writeoff_rows"]:
        impact = "Inventory added" if r["type"] == "adjustment" and r["quantity"] > 0 else "Inventory reduction / write-off"
        catalog_adjustment_rows.append([r["date"],r["item"],impact,r["quantity"],r["unit"],r["cost"],
                                        "Estimated / fallback" if r["fallback"] else "Saved FIFO cost",r["note"]])
    write_sheet(
        "Catalog Adjustments", "CATALOGUE STOCK ADJUSTMENTS", "Positive rows add inventory layers. Negative rows consume FIFO stock and are treated as inventory write-offs in the adjusted trading result.",
        ["Date", "Item", "Movement", "Quantity", "Unit", "Cost Basis Value", "Cost Reliability", "Reason / Note"],
        catalog_adjustment_rows, money_cols=(5,), number_cols=(3,), widths=(13,30,30,14,12,18,24,40), wrap_cols=(7,),
    )

    cylinder_adjustment_rows = []
    for r in costing["cylinder_adjustments"]:
        impact = ("Inventory added — capitalised" if r["full_delta"] > 0 else
                  "Full-cylinder inventory write-off" if r["full_delta"] < 0 else "Quantity adjustment only")
        cylinder_adjustment_rows.append([r["date"],r["cylinder"],r["full_delta"],r["empty_delta"],
                                         r["damaged_delta"],r["full_cost_paise"],impact,r["confidence"],r["note"]])
    write_sheet(
        "Cylinder Adjustments", "CYLINDER STOCK ADJUSTMENTS", "Full-cylinder reductions are valued using recorded FIFO consumption, with disclosed fallback estimates. Positive full-stock additions are inventory, not expenses; empty/damaged count-only changes have no COGS value.",
        ["Date", "Cylinder Type", "Full Qty Delta", "Empty Qty Delta", "Damaged Qty Delta", "Cost / Value", "Accounting Impact", "Cost Reliability", "Reason / Note"],
        cylinder_adjustment_rows, money_cols=(5,), number_cols=(2,3,4), widths=(13,20,16,16,18,18,32,24,40), wrap_cols=(6,8),
    )

    stock_rows = []
    cylinder_period_end = costing["cylinder_period_end_stock"]
    for r in db.execute(
        "SELECT id,name,active FROM cylinder_types WHERE active=1 ORDER BY sort_order,name"
    ):
        stock = cylinder_period_end.get(int(r["id"]), {})
        stock_rows.append([
            "Cylinder",r["name"],int(stock.get("full_qty",0)),"NOS",int(stock.get("full_value",0)),
            int(stock.get("empty_qty",0)),int(stock.get("damaged_qty",0)),int(stock.get("held_qty",0)),
            int(stock.get("fallback_qty",0)),int(stock.get("uncosted_qty",0)),
            "Reconstructed at report period-end; full-cylinder value from remaining FIFO lots. Uncovered units use current purchase rate.",
        ])
    # Empty shells remain agency assets while held/issued against refundable deposits.
    # This is the gross recorded acquisition amount to date, not a net book value.
    for shell in costing.get("new_empty_assets", {}).values():
        stock_rows.append([
            "New empty shell asset", shell["name"], int(shell["qty"]), "NOS",
            int(shell["cost"]), None, None, None, 0, int(shell["uncosted_qty"]),
            "Gross historical acquisition quantity and actual recorded shell cost through the report end date; before disposals or depreciation. Reconcile physical custody and legacy uncosted shells.",
        ])

    catalog_period_end = catalog["period_end_stock"]
    for r in db.execute(
        "SELECT id,name,unit FROM catalog_items WHERE active=1 ORDER BY name COLLATE NOCASE"
    ):
        stock = catalog_period_end.get(int(r["id"]), {})
        stock_rows.append([
            "Catalogue item",r["name"],int(stock.get("qty_milli",0))/1000,r["unit"],
            int(stock.get("value_paise",0)),None,None,None,
            int(stock.get("fallback_qty_milli",0))/1000,int(stock.get("uncosted_qty_milli",0))/1000,
            "Reconstructed FIFO layers as at report period-end; opening layers without saved cost are valued using the current purchase rate.",
        ])
    write_sheet(
        "Period-end Stock", "PERIOD-END INVENTORY & VALUATION", f"Reconstructed quantity and cost as at {end}, not merely the current live stock screen. Full cylinders and catalogue goods are valued at FIFO cost; empty/damaged/held cylinder quantities are shown separately. New-empty shell rows show cumulative gross recorded acquisition cost before disposals/depreciation.",
        ["Stock Type", "Item", "Full / On-hand Qty", "Unit", "FIFO Stock Value", "Empty Qty", "Damaged Qty", "With Customers", "Fallback Qty", "Uncosted Qty", "Valuation Basis"],
        stock_rows, money_cols=(4,), number_cols=(2,5,6,7,8,9), widths=(20,32,18,12,19,14,14,17,15,15,66), wrap_cols=(10,),
        total_cols=(4,),
    )

    # ---------- Deposit schedules ----------
    deposit_rows = []
    for r in db.execute(
        "SELECT d.id,COALESCE(p.purchase_date,substr(d.created_at,1,10)) event_date,d.kind,d.qty,d.amount_paise,"
        "d.note,d.received_in,ct.name cylinder_name,s.name supplier_name,p.number purchase_number "
        "FROM cylinder_deposits d JOIN cylinder_types ct ON ct.id=d.cylinder_type_id "
        "LEFT JOIN suppliers s ON s.id=d.supplier_id LEFT JOIN purchases p ON p.id=d.purchase_id "
        "WHERE d.status='active' AND COALESCE(p.purchase_date,substr(d.created_at,1,10)) BETWEEN ? AND ? "
        "ORDER BY event_date,d.id", (start, end)):
        amount = int(r["amount_paise"] or 0)
        balance_effect = amount if r["kind"] == "paid" else -amount
        deposit_rows.append(["Supplier",r["event_date"],r["purchase_number"] or f"Deposit #{r['id']}",
                             r["supplier_name"] or "Unassigned supplier",r["cylinder_name"],r["kind"],
                             int(r["qty"] or 0),amount,balance_effect,r["received_in"],r["note"]])
    for r in db.execute(
        "SELECT e.id,e.event_date,e.kind,e.qty,e.amount_paise,e.note,ct.name cylinder_name,"
        "c.name customer_name,s.number sale_number FROM customer_deposit_events e "
        "JOIN cylinder_types ct ON ct.id=e.cylinder_type_id JOIN customers c ON c.id=e.customer_id "
        "LEFT JOIN sales s ON s.id=e.sale_id WHERE e.status='active' AND e.event_date BETWEEN ? AND ? "
        "ORDER BY e.event_date,e.id", (start, end)):
        amount = int(r["amount_paise"] or 0)
        balance_effect = amount if r["kind"] == "received" else -amount
        deposit_rows.append(["Customer",r["event_date"],r["sale_number"] or f"Deposit #{r['id']}",
                             r["customer_name"],r["cylinder_name"],r["kind"],int(r["qty"] or 0),
                             amount,balance_effect,None,r["note"]])
    deposit_rows.sort(key=lambda row: (row[1] or "", row[0], row[2]))
    write_sheet(
        "Cylinder Deposits", "CYLINDER SECURITY DEPOSIT LEDGERS", "Supplier deposits are recoverable assets; customer deposits are refundable liabilities. Balance Effect is positive when the deposit balance increases and negative when refunded/forfeited.",
        ["Side", "Date", "Reference", "Supplier / Customer", "Cylinder Type", "Event", "Quantity", "Amount", "Balance Effect (+/-)", "Cash / Bank", "Notes"],
        deposit_rows, money_cols=(7,8), number_cols=(6,), widths=(14,13,18,28,18,16,12,16,21,15,40), wrap_cols=(10,),
        total_cols=(7,8),
    )

    # Specific new-empty cylinder acquisition and customer issue schedule.
    new_empty_rows = []
    for r in db.execute(
        "SELECT p.purchase_date,p.number,sp.name supplier_name,ct.name cylinder_name,"
        "pi.new_empty_qty,pi.new_empty_cost_paise,pi.security_rate_paise "
        "FROM purchase_items pi JOIN purchases p ON p.id=pi.purchase_id "
        "JOIN suppliers sp ON sp.id=p.supplier_id JOIN cylinder_types ct ON ct.id=pi.cylinder_type_id "
        "WHERE p.status='active' AND p.purchase_date BETWEEN ? AND ? AND pi.new_empty_qty>0 "
        "ORDER BY p.purchase_date,p.number", (start, end)):
        qty = int(r["new_empty_qty"] or 0)
        shell_rate, deposit_rate = int(r["new_empty_cost_paise"] or 0), int(r["security_rate_paise"] or 0)
        new_empty_rows.append(["Acquired from supplier",r["purchase_date"],r["number"],r["supplier_name"],
                               r["cylinder_name"],qty,shell_rate,qty*shell_rate,deposit_rate,qty*deposit_rate,
                               "Shell cost capitalised as an asset; security deposit shown separately as recoverable."
                               if shell_rate else
                               "LEGACY / UNPRICED shell asset: cost not recorded. Supplier security deposit shown separately."])
    for r in db.execute(
        "SELECT s.sale_date,s.number,c.name customer_name,ct.name cylinder_name,sl.qty_milli,sl.rate_paise,sl.amount_paise "
        "FROM sale_lines sl JOIN sales s ON s.id=sl.sale_id LEFT JOIN customers c ON c.id=s.customer_id "
        "JOIN cylinder_types ct ON ct.id=sl.cylinder_type_id "
        "WHERE s.status='active' AND s.sale_date BETWEEN ? AND ? AND sl.kind='deposit' AND sl.action='new_empty' "
        "ORDER BY s.sale_date,s.number", (start, end)):
        new_empty_rows.append(["Issued to customer",r["sale_date"],r["number"],r["customer_name"] or "—",
                               r["cylinder_name"],int(r["qty_milli"] or 0)/1000,None,0,
                               int(r["rate_paise"] or 0),int(r["amount_paise"] or 0),
                               "Location / custody movement: shell remains an agency asset; refundable customer deposit is a liability. Cost is recorded on acquisition row."])
    new_empty_rows.sort(key=lambda row: (row[1] or "", row[0], row[2]))
    write_sheet(
        "New Empty Cylinders", "NEW EMPTY CYLINDER ASSET & DEPOSIT REGISTER", "Tracks the non-refundable shell acquisition cost separately from refundable supplier/customer security deposits. Issuing a shell to a customer does not by itself create COGS.",
        ["Movement", "Date", "Reference", "Supplier / Customer", "Cylinder Type", "Quantity", "Shell Cost / Unit", "Capitalised Shell Cost", "Deposit Rate", "Deposit Amount", "Accounting Treatment"],
        new_empty_rows, money_cols=(6,7,8,9), number_cols=(5,), widths=(24,13,18,28,18,12,18,21,16,18,70), wrap_cols=(10,),
    )

    # ---------- Cancelled documents audit ----------
    cancelled_rows = []
    for r in db.execute(
        "SELECT s.number,s.sale_date,s.cancelled_at,s.cancel_reason,s.total_paise,c.name party "
        "FROM sales s LEFT JOIN customers c ON c.id=s.customer_id "
        "WHERE s.status='cancelled' AND s.sale_date BETWEEN ? AND ? ORDER BY s.sale_date,s.number", (start, end)):
        cancelled_rows.append(["Sales invoice",r["number"],r["sale_date"],r["cancelled_at"],
                               r["party"] or "Walk-in customer",int(r["total_paise"] or 0),r["cancel_reason"]])
    for r in db.execute(
        "SELECT p.number,p.purchase_date,p.total_paise,s.name party "
        "FROM purchases p JOIN suppliers s ON s.id=p.supplier_id "
        "WHERE p.status='cancelled' AND p.purchase_date BETWEEN ? AND ? ORDER BY p.purchase_date,p.number", (start, end)):
        cancelled_rows.append(["Purchase bill",r["number"],r["purchase_date"],None,r["party"],
                               int(r["total_paise"] or 0),"Cancelled purchase; excluded from totals"])
    for r in db.execute(
        "SELECT p.number,p.payment_date,p.amount_paise,c.name party FROM payments p JOIN customers c ON c.id=p.customer_id "
        "WHERE p.status='cancelled' AND p.payment_date BETWEEN ? AND ? ORDER BY p.payment_date,p.number", (start, end)):
        cancelled_rows.append(["Customer payment",r["number"],r["payment_date"],None,r["party"],
                               int(r["amount_paise"] or 0),"Cancelled payment; excluded from totals"])
    for r in db.execute(
        "SELECT p.number,p.payment_date,p.amount_paise,s.name party FROM supplier_payments p JOIN suppliers s ON s.id=p.supplier_id "
        "WHERE p.status='cancelled' AND p.payment_date BETWEEN ? AND ? ORDER BY p.payment_date,p.number", (start, end)):
        cancelled_rows.append(["Supplier payment",r["number"],r["payment_date"],None,r["party"],
                               int(r["amount_paise"] or 0),"Cancelled payment; excluded from totals"])
    cancelled_rows.sort(key=lambda row: (row[2] or "", row[0], row[1]))
    write_sheet(
        "Cancelled Documents", "CANCELLED DOCUMENTS AUDIT", "Cancelled transactions are visible for audit and are excluded from financial totals and balances.",
        ["Document Type", "Reference", "Document Date", "Cancelled At", "Customer / Supplier", "Original Amount", "Reason / Notes"],
        cancelled_rows, money_cols=(5,), widths=(20,18,14,22,28,18,48), wrap_cols=(6,), total_cols=(5,),
    )

    # ---------- Plain-English notes ----------
    notes_rows = [["Gross profit", "Taxable sales revenue excluding GST and refundable deposits, less FIFO cost of goods sold for filled-cylinder gas and catalogue goods. It is not net profit."],
                  ["Operating expenses", "Rent, salaries, electricity, vehicle expenses, depreciation, bank charges and income tax are not recorded in this software, so net profit cannot be calculated from this workbook alone."],
                  ["Filled cylinders", "COGS is taken from stock_lots / lot_consumptions. Zero-cost or missing historical layers use the current cylinder purchase rate as an explicitly estimated fallback when available; otherwise the units are marked uncosted."],
                  ["Catalogue items", "FIFO is reconstructed from supplier purchase lines, sales stock movements and opening/adjustment movements. New positive stock adjustments save their purchase rate. Older or zero-cost adjustment layers use the current item purchase rate as an explicitly estimated fallback when available."],
                  ["New empty cylinders", "The non-refundable shell acquisition price is captured separately and reported as a cylinder-shell asset. Issuing the shell to a customer against a refundable deposit is a location/custody movement, not an immediate expense. The supplier security amount is a separate recoverable deposit asset and the customer's security is a separate refundable liability. Purchases before this feature was installed have unknown shell cost; reconcile them from original bills rather than assuming zero or using today's rate."],
                  ["Sales GST", "Sales register rows retain the invoice-line HSN, taxable value, GST rate and CGST/SGST/IGST from sale_lines. Legacy invoices without line snapshots are shown as a separate summary row."],
                  ["Purchase GST", "The app stores one GST percentage and amount per supplier bill; it does not capture item-wise purchase HSN/rates or the actual CGST/SGST/IGST split. The recorded GST is a bookkeeping entry, not proof of eligible input tax credit. Verify taxability of deposits, the supplier's original tax invoice and GST portal records before claiming ITC."],
                  ["Supplier invoice reference", "Agni's System Ref is an internal purchase number. Supplier Invoice No. is captured separately where entered. Blank values are legacy/unrecorded supplier references; verify them against the attached original invoice."],
                  ["Party balances", "Customer/supplier ledgers calculate opening balances, active invoices/purchases and active receipts/payments through the selected period end date."],
                  ["Customer receipt allocation", "Customer-level receipts first clear any opening receivable, then apply to the oldest outstanding active sales invoice by transaction date. Excess remains as customer advance and carries to later invoices. The Sales Register separates the amount received at invoice creation from customer credits applied through the report end date; the Customer Receipts sheet remains the dated cash/bank source register."],
                  ["Period-end inventory", "Period-end Stock reconstructs cylinder quantity movements, remaining filled-cylinder FIFO lots and catalogue FIFO layers as at the selected report end date. New-empty shell rows show cumulative gross recorded acquisition cost to date before disposals/depreciation; this is not a net book value. Fallback and uncosted quantities are shown separately."],
                  ["Stock write-offs", "Negative catalogue stock adjustments and negative full-cylinder stock adjustments are included in the trading result after stock write-offs. Positive stock adjustments are inventory additions, not expenses."],
                  ["Cylinder deposits", "Supplier deposit paid = recoverable supplier asset. Customer deposit received = refundable customer liability. Refunded/forfeited movements reduce the relevant balance. Supplier deposits forfeited on damaged cylinders are shown separately as a deposit loss."],
                  ["Cancelled records", "Cancelled sales, purchases and payments are excluded from totals. This software does not automatically create a cash refund entry when an invoice is cancelled; verify actual cash/bank movements separately."],
                  ["Tax/accounting review", "This workbook is an accounting support report, not a GST return, audited financial statement or substitute for the CA's verification of source invoices, GST portal data and applicable accounting treatment."],
                  ["Profit basis", "Estimated gross profit = taxable sales excluding GST and refundable deposits minus filled-cylinder and catalogue COGS. Trading result after stock write-offs deducts recorded inventory losses, but still excludes rent, salaries, utilities, vehicle expenses, depreciation, finance charges and income tax."],
                  ["Reconciliation", "The Reconciliation sheet compares saved document header values with saved detail-line totals. LEGACY records have no saved sales-line snapshots. Review mismatches against original source documents."]]
    write_sheet(
        "Report Notes", "REPORT BASIS & ACCOUNTING NOTES", "Read this sheet before using the workbook for bookkeeping, GST reconciliation or filing.",
        ["Topic", "Definition / Limitation"], notes_rows, widths=(28,110), wrap_cols=(1,), filter_rows=False,
    )

    book.close()
    output.seek(0)
    return output


@api_bp.get("/reports")
def reports_get():
    return jsonify(_get_report_data(get_db(), request.args))


@api_bp.get("/reports/export.pdf")
def reports_export_pdf():
    db = get_db()
    data = _get_report_data(db, request.args)
    name = data["agency_name"]
    stream = _pdf_report(data, name)
    filename = f"agni-reports-{data['period']['from']}-to-{data['period']['to']}.pdf"
    return send_file(stream, mimetype="application/pdf", as_attachment=True, download_name=filename)


@api_bp.get("/reports/export.xlsx")
def reports_export_xlsx():
    db = get_db()
    data = _get_report_data(db, request.args, include_internal=True)
    stream = _xlsx_report(db, data)
    filename = f"agni-reports-{data['period']['from']}-to-{data['period']['to']}.xlsx"
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return send_file(stream, mimetype=mime, as_attachment=True, download_name=filename)
