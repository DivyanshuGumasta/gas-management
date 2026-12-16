"""Stock & Price screen: numbers, cylinder cards, other items, history and the actions on them.

Cylinders live in cylinder_types (counts are full / empty / damaged / with customers).
Other items (gas pipes, stoves ...) live in catalog_items with a quantity in thousandths.
Every change to a count is written to a history table; nothing is ever silently overwritten.
Full cylinders also move through stock lots (see lots.py) so the cost of stock stays exact.
"""
from datetime import date

from flask import jsonify, request

import lots
from db import (get_db, transaction, link_new_cylinder_to_sole_supplier,
                link_new_item_to_sole_supplier)
from money import to_rupees
from record_modes import active_mode
from .mode_stock import visible_cylinder_row, visible_catalog_row, physical_cylinder_row
from . import api_bp
from .util import (ApiError, body, gst_rate_bp_field, gst_rate_text, hsn_field, int_field,
                   money_field, quantity_from_milli, quantity_milli_field, text)

LOW_CYLINDERS = 5     # a size is "LOW" when it has this many full cylinders or fewer
LOW_ITEM_MILLI = 2000  # an item is "LOW" at 2 (of its unit) or fewer

MOVEMENT_LABEL = {
    "purchase": "Purchase", "sale": "Sale", "sale_cancel": "Sale cancelled", "adjustment": "Adjusted",
    "opening": "Opening stock", "damaged": "Damaged updated", "customer_return": "Empty returned",
    "return": "Empty returned", "sent_back": "Sent back to supplier",
    "damaged_send_back": "Damaged cylinders sent back",
}


# ---------- small helpers ----------
def _blank0_money(data, key, label):
    """A price box left empty means 0."""
    if data.get(key) in (None, ""):
        return 0
    return money_field(data, key, label, allow_zero=True)


def _blank0_int(data, key, label):
    if data.get(key) in (None, ""):
        return 0
    return int_field(data.get(key), label, field=key, maximum=1_000_000)


def _weight(data):
    try:
        weight = float(data.get("weight_kg"))
    except (TypeError, ValueError):
        raise ApiError("Enter the cylinder weight in kg.", field="weight_kg")
    if not (0.1 <= weight <= 1000):
        raise ApiError("Cylinder weight must be between 0.1 and 1000 kg.", field="weight_kg")
    weight = round(weight, 3)
    return weight, f"{weight:g} kg"


def _cylinder(db, tid):
    row = db.execute("SELECT * FROM cylinder_types WHERE id=? AND active=1", (tid,)).fetchone()
    if not row:
        raise ApiError("Cylinder not found.", 404)
    return visible_cylinder_row(db, row)


def _item(db, iid):
    row = db.execute("SELECT * FROM catalog_items WHERE id=? AND active=1", (iid,)).fetchone()
    if not row:
        raise ApiError("Item not found.", 404)
    return visible_catalog_row(db, row)


def _movement(db, tid, ref_type, ref_id=None, full=0, empty=0, damaged=0, note=None, supplier_id=None):
    return db.execute(
        "INSERT INTO stock_movements (cylinder_type_id, ref_type, ref_id, full_delta, empty_delta, damaged_delta, note, record_mode, supplier_id)"
        " VALUES (?,?,?,?,?,?,?,?,?)", (tid, ref_type, ref_id, full, empty, damaged, note, active_mode(), supplier_id)).lastrowid


def _item_movement(db, iid, delta_milli, kind, note=None):
    db.execute("INSERT INTO catalog_adjustments (item_id, kind, quantity_delta_milli, note,record_mode) VALUES (?,?,?,?,?)",
               (iid, kind, delta_milli, note, active_mode()))


# ---------- page data ----------
def _cylinder_dict(r, lot_value, lot_qty, suppliers):
    covered = lot_value + max(0, r["full_qty"] - lot_qty) * r["purchase_price_paise"]   # stock the lots do not cover
    return {
        "id": r["id"], "name": r["name"], "kg": r["kg"], "hsn": r["hsn"],
        "gst_rate": gst_rate_text(r["gst_rate_bp"]),
        "full": r["full_qty"], "empty": r["empty_qty"], "damaged": r["damaged_qty"],
        "with_customers": r["with_customers_qty"],
        "sale_price": to_rupees(r["sale_price_paise"]), "wholesale_price": to_rupees(r["wholesale_price_paise"]),
        "purchase_price": to_rupees(r["purchase_price_paise"]), "security": to_rupees(r["security_paise"]),
        "low": r["full_qty"] <= LOW_CYLINDERS,
        "stock_value": to_rupees(covered),                         # what the full cylinders on the shelf cost
        "margin": to_rupees(r["sale_price_paise"] - r["purchase_price_paise"]),
        "suppliers": suppliers,
    }


def _item_dict(r, suppliers):
    value = (r["stock_qty_milli"] * r["purchase_price_paise"] + 500) // 1000
    return {
        "id": r["id"], "name": r["name"], "unit": r["unit"], "qty": quantity_from_milli(r["stock_qty_milli"]),
        "hsn": r["hsn"], "gst_rate": gst_rate_text(r["gst_rate_bp"]),
        "sale_price": to_rupees(r["sale_price_paise"]), "wholesale_price": to_rupees(r["wholesale_price_paise"]),
        "purchase_price": to_rupees(r["purchase_price_paise"]),
        "low": r["stock_qty_milli"] <= LOW_ITEM_MILLI,
        "stock_value": to_rupees(value),
        "margin": to_rupees(r["sale_price_paise"] - r["purchase_price_paise"]),
        "suppliers": suppliers,
    }


def _stock_payload(db):
    raw_cyl_rows = db.execute("SELECT * FROM cylinder_types WHERE active=1 ORDER BY sort_order, id").fetchall()
    cyl_rows = [visible_cylinder_row(db, row) for row in raw_cyl_rows]
    if active_mode() == "internal":
        lot_sql = ("SELECT cylinder_type_id,SUM(qty_left*unit_cost_paise) AS v,SUM(qty_left) AS q "
                   "FROM stock_lots GROUP BY cylinder_type_id")
    else:
        # Internal transactions may consume a physical normal FIFO lot. Rebuild the
        # normal view from normal purchases less normal consumption only.
        lot_sql = ("SELECT sl.cylinder_type_id, "
                   "SUM(MAX(0,sl.qty_in-COALESCE((SELECT SUM(lc.qty) FROM lot_consumptions lc "
                   "WHERE lc.lot_id=sl.id AND lc.status='active' AND lc.record_mode='normal'),0))*sl.unit_cost_paise) AS v, "
                   "SUM(MAX(0,sl.qty_in-COALESCE((SELECT SUM(lc.qty) FROM lot_consumptions lc "
                   "WHERE lc.lot_id=sl.id AND lc.status='active' AND lc.record_mode='normal'),0))) AS q "
                   "FROM stock_lots sl WHERE sl.record_mode='normal' GROUP BY sl.cylinder_type_id")
    lot = {r["cylinder_type_id"]: (r["v"] or 0, r["q"] or 0) for r in db.execute(lot_sql)}
    sup = {}
    for r in db.execute("SELECT si.cylinder_type_id AS k, s.name FROM supplier_items si "
                        "JOIN suppliers s ON s.id=si.supplier_id WHERE s.active=1 ORDER BY s.name COLLATE NOCASE"):
        sup.setdefault(r["k"], []).append(r["name"])
    cylinders = [_cylinder_dict(r, *lot.get(r["id"], (0, 0)), sup.get(r["id"], [])) for r in cyl_rows]

    raw_item_rows = db.execute("SELECT * FROM catalog_items WHERE active=1 ORDER BY name COLLATE NOCASE").fetchall()
    item_rows = [visible_catalog_row(db, row) for row in raw_item_rows]
    isup = {}
    for r in db.execute("SELECT sci.item_id AS k, s.name FROM supplier_catalog_items sci "
                        "JOIN suppliers s ON s.id=sci.supplier_id WHERE sci.active=1 AND s.active=1 "
                        "ORDER BY s.name COLLATE NOCASE"):
        isup.setdefault(r["k"], []).append(r["name"])
    items = [_item_dict(r, isup.get(r["id"], [])) for r in item_rows]

    cost = sum(int(round(float(c["stock_value"]) * 100)) for c in cylinders) + \
        sum((r["stock_qty_milli"] * r["purchase_price_paise"] + 500) // 1000 for r in item_rows)
    value = sum(r["full_qty"] * r["sale_price_paise"] for r in cyl_rows) + \
        sum((r["stock_qty_milli"] * r["sale_price_paise"] + 500) // 1000 for r in item_rows)
    full = sum(r["full_qty"] for r in cyl_rows)
    empty = sum(r["empty_qty"] for r in cyl_rows)
    held = sum(r["with_customers_qty"] for r in cyl_rows)
    return {
        "summary": {
            "ready": full, "to_refill": empty, "with_customers": held, "total_owned": full + empty + held,
            "other_items": len(items), "stock_cost": to_rupees(cost), "stock_value": to_rupees(value),
            "damaged_total": sum(r["damaged_qty"] for r in cyl_rows),
        },
        "cylinders": cylinders, "items": items,
    }


@api_bp.get("/stock")
def stock_overview():
    return jsonify(_stock_payload(get_db()))


@api_bp.get("/stock/history")
def stock_history():
    """Newest first. Supports repeated cylinder_type_id, from, to and supplier_id."""
    db = get_db()
    limit = int_field(request.args.get("limit", 30), "Limit", minimum=1, maximum=200)

    # Repeated cylinder_type_id values support multi-select. Keep accepting the
    # old single-value parameter for callers that still use it.
    raw_type_ids = request.args.getlist("cylinder_type_id")
    for raw in request.args.getlist("cylinder_type_ids"):
        raw_type_ids.extend(str(raw).split(","))
    type_ids = []
    for raw in raw_type_ids:
        if str(raw).strip():
            tid = int_field(raw, "Cylinder", minimum=1)
            if tid not in type_ids:
                type_ids.append(tid)

    active_type_ids = [r["id"] for r in db.execute(
        "SELECT id FROM cylinder_types WHERE active=1 ORDER BY sort_order,id"
    ).fetchall()]
    # No selection means all sizes. Explicitly selecting every available size is
    # also equivalent to All, so ordinary catalogue-item movements remain visible.
    all_sizes_selected = not type_ids or set(type_ids) == set(active_type_ids)

    def _parse_history_day(raw, field):
        raw = (raw or "").strip()
        if not raw:
            return None
        try:
            parsed = date.fromisoformat(raw)
        except ValueError:
            raise ApiError("Enter a valid date.", field=field)
        if parsed.isoformat() != raw:
            raise ApiError("Enter a valid date.", field=field)
        return parsed.isoformat()

    from_day = _parse_history_day(request.args.get("from"), "from")
    to_day = _parse_history_day(request.args.get("to"), "to")
    if from_day and to_day and from_day > to_day:
        raise ApiError("The From date cannot be after the To date.", field="from")

    supplier_raw = (request.args.get("supplier_id") or "").strip()
    supplier_id = int_field(supplier_raw, "Supplier", minimum=1) if supplier_raw else None
    if supplier_id and not db.execute("SELECT 1 FROM suppliers WHERE id=?", (supplier_id,)).fetchone():
        raise ApiError("Supplier not found.", 404, field="supplier_id")

    rows = []
    movement_time = "COALESCE(dd.dispatch_date || ' 12:00:00', m.moved_at)"
    cylinder_where, cylinder_params = [], []
    if type_ids and not all_sizes_selected:
        cylinder_where.append("m.cylinder_type_id IN (" + ",".join("?" for _ in type_ids) + ")")
        cylinder_params.extend(type_ids)
    if from_day:
        cylinder_where.append(f"substr({movement_time},1,10)>=?")
        cylinder_params.append(from_day)
    if to_day:
        cylinder_where.append(f"substr({movement_time},1,10)<=?")
        cylinder_params.append(to_day)
    if supplier_id:
        cylinder_where.append(
            "(m.supplier_id=? OR p.supplier_id=? OR EXISTS ("
            "SELECT 1 FROM damaged_cylinder_dispatch_items di "
            "WHERE di.dispatch_id=m.ref_id AND di.cylinder_type_id=m.cylinder_type_id "
            "AND di.supplier_id=?))"
        )
        cylinder_params.extend((supplier_id, supplier_id, supplier_id))

    cylinder_sql = (
        "SELECT m.id, " + movement_time + " AS moved_at, "
        "m.ref_type, m.note, m.full_delta, m.empty_delta, m.damaged_delta, t.name, "
        "COALESCE(p.number, s.number, CASE WHEN dd.id IS NOT NULL THEN 'Dispatch #' || dd.id END) AS number "
        "FROM stock_movements m "
        "JOIN cylinder_types t ON t.id=m.cylinder_type_id "
        "LEFT JOIN purchases p ON m.ref_type='purchase' AND p.id=m.ref_id "
        "LEFT JOIN sales s ON m.ref_type IN ('sale','sale_cancel') AND s.id=m.ref_id "
        "LEFT JOIN damaged_cylinder_dispatches dd ON m.ref_type='damaged_send_back' AND dd.id=m.ref_id"
        + (" WHERE " + " AND ".join(cylinder_where) if cylinder_where else "")
        + f" ORDER BY {movement_time} DESC, m.id DESC LIMIT ?"
    )
    for m in db.execute(cylinder_sql, cylinder_params + [limit + 1]):
        changes = [{"n": n, "label": label} for n, label in
                   ((m["full_delta"], "Full"), (m["empty_delta"], "Empty"), (m["damaged_delta"], "Damaged")) if n]
        label = MOVEMENT_LABEL.get(m["ref_type"], (m["ref_type"] or "Change").replace("_", " ").capitalize())
        rows.append(((m["moved_at"], 1, m["id"]), {
            "id": f"c{m['id']}", "at": m["moved_at"], "title": f"{m['name']} · {label}",
            "ref": m["number"] or (m["note"] if m["ref_type"] in ("adjustment", "opening") else None),
            "changes": changes,
        }))

    # A subset of cylinder sizes intentionally shows cylinder movements only.
    # All sizes / no size filter continues to include ordinary catalogue items.
    if all_sizes_selected:
        catalog_where, catalog_params = [], []
        if from_day:
            catalog_where.append("substr(moved_at,1,10)>=?")
            catalog_params.append(from_day)
        if to_day:
            catalog_where.append("substr(moved_at,1,10)<=?")
            catalog_params.append(to_day)
        if supplier_id:
            catalog_where.append("supplier_id=?")
            catalog_params.append(supplier_id)
        catalog_sql = (
            "SELECT * FROM ("
            "SELECT 'a' || a.id AS movement_key, a.id AS row_id, a.moved_at, a.kind, a.note, "
            "a.quantity_delta_milli AS delta, i.name, i.unit, NULL AS number, NULL AS supplier_id "
            "FROM catalog_adjustments a JOIN catalog_items i ON i.id=a.item_id "
            "UNION ALL "
            "SELECT 'p' || c.id, c.id, c.moved_at, 'purchase', c.note, c.quantity_delta_milli, "
            "i.name, i.unit, p.number, p.supplier_id "
            "FROM catalog_stock_movements c JOIN catalog_items i ON i.id=c.item_id "
            "JOIN purchases p ON p.id=c.purchase_id "
            "UNION ALL "
            "SELECT 's' || sm.id, sm.id, sm.moved_at, sm.kind, sm.note, sm.quantity_delta_milli, "
            "i.name, i.unit, s.number, NULL "
            "FROM catalog_sale_movements sm JOIN catalog_items i ON i.id=sm.item_id "
            "JOIN sales s ON s.id=sm.sale_id"
            ") AS history"
            + (" WHERE " + " AND ".join(catalog_where) if catalog_where else "")
            + " ORDER BY moved_at DESC, row_id DESC LIMIT ?"
        )
        for m in db.execute(catalog_sql, catalog_params + [limit + 1]):
            label = MOVEMENT_LABEL.get(m["kind"], m["kind"].capitalize())
            rows.append(((m["moved_at"], 0, m["row_id"]), {
                "id": m["movement_key"], "at": m["moved_at"], "title": f"{m['name']} · {label}",
                "ref": m["number"] or (m["note"] if m["kind"] in ("adjustment", "opening") else None),
                "changes": [{"n": m["delta"] / 1000, "label": m["unit"]}],
            }))

    rows.sort(key=lambda x: x[0], reverse=True)
    return jsonify([row[1] for row in rows[:limit + 1]])

# ---------- cylinders ----------
def _cylinder_response(db, tid, status=200):
    for c in _stock_payload(db)["cylinders"]:
        if c["id"] == tid:
            return jsonify(c), status
    raise ApiError("Cylinder not found.", 404)


@api_bp.post("/cylinders")
def cylinder_create():
    data = body()
    weight, label = _weight(data)
    prices = {k: _blank0_money(data, k, lab) for k, lab in (
        ("sale_price", "Sale price"), ("wholesale_price", "Wholesale price"),
        ("purchase_price", "Purchase price"), ("security", "Security"))}
    hsn = hsn_field(data)
    gst_rate_bp = gst_rate_bp_field(data)
    full, empty = _blank0_int(data, "full", "Full cylinders"), _blank0_int(data, "empty", "Empty cylinders")
    db = get_db()
    with transaction(db):
        row = db.execute("SELECT id, active FROM cylinder_types WHERE ABS(COALESCE(kg,0)-?) < 0.0005", (weight,)).fetchone()
        if row and row["active"]:
            raise ApiError(f"{label} already exists. Use Adjust stock or Update price on its card.", 409, field="weight_kg")
        if row:       # a deleted size comes back, with fresh numbers
            tid = row["id"]
            db.execute("UPDATE cylinder_types SET active=1, full_qty=0, empty_qty=0, damaged_qty=0, with_customers_qty=0 WHERE id=?", (tid,))
        else:
            order = db.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM cylinder_types").fetchone()[0]
            tid = db.execute("INSERT INTO cylinder_types (name, kg, sort_order) VALUES (?,?,?)", (label, weight, order)).lastrowid
        db.execute("UPDATE cylinder_types SET sale_price_paise=?, wholesale_price_paise=?, purchase_price_paise=?, security_paise=?,"
                   " full_qty=?, empty_qty=?, hsn=?, gst_rate_bp=? WHERE id=?",
                   (prices["sale_price"], prices["wholesale_price"], prices["purchase_price"], prices["security"],
                    full, empty, hsn, gst_rate_bp, tid))
        link_new_cylinder_to_sole_supplier(db, tid)
        if full or empty:
            _movement(db, tid, "opening", full=full, empty=empty, note="Starting stock")
        if full:
            lots.add_lot(db, tid, full, prices["purchase_price"], date.today().isoformat(), None, "opening")
    return _cylinder_response(db, tid, 201)


@api_bp.put("/cylinders/<int:tid>")
def cylinder_rename(tid):
    data = body()
    weight, label = _weight(data)
    db = get_db()
    current = _cylinder(db, tid)
    hsn = hsn_field(data) if "hsn" in data else current["hsn"]
    gst_rate_bp = gst_rate_bp_field(data) if "gst_rate" in data else current["gst_rate_bp"]
    with transaction(db):
        if db.execute("SELECT 1 FROM cylinder_types WHERE ABS(COALESCE(kg,0)-?) < 0.0005 AND id<>? AND active=1", (weight, tid)).fetchone():
            raise ApiError(f"{label} already exists.", 409, field="weight_kg")
        db.execute("UPDATE cylinder_types SET name=?, kg=?, hsn=?, gst_rate_bp=? WHERE id=?",
                   (label, weight, hsn, gst_rate_bp, tid))
    return _cylinder_response(db, tid)


@api_bp.put("/cylinders/<int:tid>/prices")
def cylinder_prices(tid):
    data = body()
    prices = [money_field(data, k, lab) for k, lab in (
        ("sale_price", "Sale price"), ("wholesale_price", "Wholesale price"),
        ("purchase_price", "Purchase price"), ("security", "Security"))]
    db = get_db()
    _cylinder(db, tid)
    with transaction(db):     # lots are not touched: cylinders already bought keep the price they were bought at
        db.execute("UPDATE cylinder_types SET sale_price_paise=?, wholesale_price_paise=?, purchase_price_paise=?, security_paise=? WHERE id=?",
                   (*prices, tid))
    return _cylinder_response(db, tid)


@api_bp.post("/cylinders/<int:tid>/adjust")
def cylinder_adjust(tid):
    """The person types what is really on the shelf; the difference becomes a history entry."""
    data = body()
    full = int_field(data.get("full"), "Full cylinders", field="full", maximum=1_000_000)
    empty = int_field(data.get("empty"), "Empty cylinders", field="empty", maximum=1_000_000)
    note = text(data, "note", "Reason", max_len=200)
    db = get_db()
    with transaction(db):
        c = _cylinder(db, tid)
        d_full, d_empty = full - c["full_qty"], empty - c["empty_qty"]
        physical = physical_cylinder_row(db, tid) or {}
        if d_full < 0 and -d_full > int(physical.get("full_qty") or 0):
            raise ApiError("That adjustment exceeds the actual full-cylinder stock across both modes.", 409)
        if d_empty < 0 and -d_empty > int(physical.get("empty_qty") or 0):
            raise ApiError("That adjustment exceeds the actual empty-cylinder stock across both modes.", 409)
        if d_full or d_empty:
            mid = _movement(db, tid, "adjustment", full=d_full, empty=d_empty, note=note)
            db.execute("UPDATE cylinder_types SET full_qty=full_qty+?, empty_qty=empty_qty+? WHERE id=?", (d_full, d_empty, tid))
            if d_full > 0:
                lots.add_lot(db, tid, d_full, c["purchase_price_paise"], date.today().isoformat(), None, "adjustment")
            elif d_full < 0:
                lots.consume_fifo(db, tid, -d_full, "adjustment", mid)
    return _cylinder_response(db, tid)


@api_bp.delete("/cylinders/<int:tid>")
def cylinder_delete(tid):
    db = get_db()
    with transaction(db):
        c = _cylinder(db, tid)
        physical = db.execute_unscoped("SELECT full_qty,empty_qty,damaged_qty,with_customers_qty FROM cylinder_types WHERE id=?", (tid,)).fetchone()
        if physical["with_customers_qty"]:
            raise ApiError(f"{c['name']}: cylinders are still held by customers. Get them back first.", 409)
        left = physical["full_qty"] + physical["empty_qty"] + physical["damaged_qty"]
        if left:
            raise ApiError(f"{c['name']} still has {left} cylinder(s) in stock. Adjust it to 0 first.", 409)
        db.execute("UPDATE cylinder_types SET active=0 WHERE id=?", (tid,))   # old bills and purchases keep pointing at it
    return jsonify({"ok": True})


@api_bp.put("/stock/damaged")
def damaged_update():
    data = body()
    counts = data.get("counts")
    if not isinstance(counts, dict):
        raise ApiError("Send the damaged counts for each size.")
    db = get_db()
    with transaction(db):
        for key, raw in counts.items():
            c = _cylinder(db, int_field(key, "Cylinder", minimum=1))
            n = int_field(raw, f"Damaged {c['name']}", field=f"d{c['id']}", maximum=1_000_000)
            if n != c["damaged_qty"]:
                delta = n - c["damaged_qty"]
                physical = physical_cylinder_row(db, c["id"]) or {}
                if delta < 0 and -delta > int(physical.get("damaged_qty") or 0):
                    raise ApiError(f"{c['name']}: the adjustment exceeds the actual damaged stock across both modes.", 409)
                _movement(db, c["id"], "damaged", damaged=delta)
                db.execute("UPDATE cylinder_types SET damaged_qty=damaged_qty+? WHERE id=?", (delta, c["id"]))
    return jsonify({"ok": True})


# ---------- other items ----------
def _item_response(db, iid, status=200):
    for it in _stock_payload(db)["items"]:
        if it["id"] == iid:
            return jsonify(it), status
    raise ApiError("Item not found.", 404)


@api_bp.post("/items")
def item_create():
    data = body()
    name = text(data, "name", "Item name", required=True, max_len=100)
    unit = text(data, "unit", "Unit", max_len=20) or "pcs"
    qty = 0 if data.get("qty") in (None, "") else quantity_milli_field(data.get("qty"), "Stock", field="qty", allow_zero=True)
    sale, wholesale, buy = (_blank0_money(data, k, lab) for k, lab in (
        ("sale_price", "Sale price"), ("wholesale_price", "Wholesale price"), ("purchase_price", "Purchase price")))
    hsn = hsn_field(data)
    gst_rate_bp = gst_rate_bp_field(data)
    db = get_db()
    with transaction(db):
        row = db.execute("SELECT id, active FROM catalog_items WHERE name=? COLLATE NOCASE", (name,)).fetchone()
        if row and row["active"]:
            raise ApiError(f"{name} already exists. Use Adjust stock or Update price on its card.", 409, field="name")
        if row:
            iid = row["id"]
            db.execute("UPDATE catalog_items SET active=1, name=?, unit=?, stock_qty_milli=0 WHERE id=?", (name, unit, iid))
        else:
            iid = db.execute("INSERT INTO catalog_items (name, unit) VALUES (?,?)", (name, unit)).lastrowid
        db.execute("UPDATE catalog_items SET sale_price_paise=?, wholesale_price_paise=?, purchase_price_paise=?,"
                   " stock_qty_milli=?, hsn=?, gst_rate_bp=? WHERE id=?",
                   (sale, wholesale, buy, qty, hsn, gst_rate_bp, iid))
        link_new_item_to_sole_supplier(db, iid)
        if qty:
            _item_movement(db, iid, qty, "opening", "Starting stock")
    return _item_response(db, iid, 201)


@api_bp.put("/items/<int:iid>")
def item_edit(iid):
    data = body()
    name = text(data, "name", "Item name", required=True, max_len=100)
    unit = text(data, "unit", "Unit", max_len=20) or "pcs"
    db = get_db()
    current = _item(db, iid)
    hsn = hsn_field(data) if "hsn" in data else current["hsn"]
    gst_rate_bp = gst_rate_bp_field(data) if "gst_rate" in data else current["gst_rate_bp"]
    with transaction(db):
        if db.execute("SELECT 1 FROM catalog_items WHERE name=? COLLATE NOCASE AND id<>?", (name, iid)).fetchone():
            raise ApiError("Another item already uses this name.", 409, field="name")
        db.execute("UPDATE catalog_items SET name=?, unit=?, hsn=?, gst_rate_bp=? WHERE id=?",
                   (name, unit, hsn, gst_rate_bp, iid))
    return _item_response(db, iid)


@api_bp.put("/items/<int:iid>/prices")
def item_prices(iid):
    data = body()
    sale, wholesale, buy = (money_field(data, k, lab) for k, lab in (
        ("sale_price", "Sale price"), ("wholesale_price", "Wholesale price"), ("purchase_price", "Purchase price")))
    db = get_db()
    _item(db, iid)
    with transaction(db):
        db.execute("UPDATE catalog_items SET sale_price_paise=?, wholesale_price_paise=?, purchase_price_paise=? WHERE id=?",
                   (sale, wholesale, buy, iid))
    return _item_response(db, iid)


@api_bp.post("/items/<int:iid>/adjust")
def item_adjust(iid):
    data = body()
    qty = quantity_milli_field(data.get("qty"), "Stock", field="qty", allow_zero=True)
    note = text(data, "note", "Reason", max_len=200)
    db = get_db()
    with transaction(db):
        it = _item(db, iid)
        delta = qty - it["stock_qty_milli"]
        if delta < 0:
            physical_item = db.execute_unscoped("SELECT stock_qty_milli FROM catalog_items WHERE id=?", (iid,)).fetchone()
            physical_qty = int(physical_item["stock_qty_milli"] or 0) if physical_item else 0
            if -delta > physical_qty:
                raise ApiError("That adjustment exceeds the actual catalogue stock across both modes.", 409)
        if delta:
            _item_movement(db, iid, delta, "adjustment", note)
            db.execute("UPDATE catalog_items SET stock_qty_milli=stock_qty_milli+? WHERE id=?", (delta, iid))
    return _item_response(db, iid)


@api_bp.delete("/items/<int:iid>")
def item_delete(iid):
    db = get_db()
    with transaction(db):
        it = _item(db, iid)
        physical_item = db.execute_unscoped("SELECT stock_qty_milli FROM catalog_items WHERE id=?", (iid,)).fetchone()
        if physical_item and physical_item["stock_qty_milli"]:
            raise ApiError(f"{it['name']} still has stock in one or both modes. Adjust it to 0 first.", 409)
        db.execute("UPDATE catalog_items SET active=0 WHERE id=?", (iid,))
        db.execute("UPDATE supplier_catalog_items SET active=0 WHERE item_id=?", (iid,))
    return jsonify({"ok": True})
