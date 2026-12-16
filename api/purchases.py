"""Purchase records, purchase history, supplier bill attachments and stock updates.

This records the supplier's invoice; it deliberately does not generate a purchase bill.
"""
import json
import os
from io import BytesIO
from decimal import Decimal, InvalidOperation
from flask import jsonify, request, send_file

import lots
from db import get_db, next_number, transaction
from record_modes import active_mode
from .mode_stock import visible_cylinder_row, physical_cylinder_row, physical_supplier_empty, visible_catalog_row
from money import gst_paise, to_rupees
from . import api_bp
from .suppliers import supplier_row
from .util import (ApiError, RECEIVED_IN, body, day_field, int_field, money_field,
                   quantity_milli_field, quantity_from_milli, text)

ALLOWED_ATTACHMENTS = {".pdf", ".png", ".jpg", ".jpeg", ".webp"}
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024


def _purchase_payload(row):
    return {
        "id": row["id"], "number": row["number"], "record_mode": row["record_mode"], "supplier_invoice_number": row["supplier_invoice_number"],
        "supplier_id": row["supplier_id"], "supplier": row["supplier_name"], "gstin": row["gstin"],
        "date": row["purchase_date"],
        "subtotal": to_rupees(row["subtotal_paise"]), "gst_percent": row["gst_percent"],
        "gst": to_rupees(row["gst_paise"]), "total": to_rupees(row["total_paise"]),
        "paid": to_rupees(row["paid_paise"]), "due": to_rupees(row["due_paise"]),
        "status": "paid" if row["paid_paise"] >= row["total_paise"] else ("partial" if row["paid_paise"] else "unpaid"),
        "items_summary": row["items_summary"] or "No item quantity", "note": row["note"],
        "attachment_name": row["supplier_bill_name"], "attachment_mime": row["supplier_bill_mime"],
        "has_attachment": bool(row["has_attachment"]),
    }


def _list_sql():
    return """SELECT p.id,p.number,p.record_mode,p.supplier_id,p.purchase_date,p.created_at,
      p.subtotal_paise,p.gst_percent,p.gst_paise,p.total_paise,p.note,p.supplier_invoice_number,
      p.supplier_bill_name,p.supplier_bill_mime,
      CASE WHEN p.supplier_bill_data IS NOT NULL AND length(p.supplier_bill_data)>0 THEN 1 ELSE 0 END AS has_attachment,
      s.name AS supplier_name,s.gstin,
      COALESCE((SELECT SUM(sp.amount_paise) FROM supplier_payments sp
                WHERE sp.purchase_id=p.id AND sp.status='active' AND sp.record_mode=p.record_mode),0) AS paid_paise,
      p.total_paise-COALESCE((SELECT SUM(sp.amount_paise) FROM supplier_payments sp
                WHERE sp.purchase_id=p.id AND sp.status='active' AND sp.record_mode=p.record_mode),0) AS due_paise,
      (SELECT GROUP_CONCAT(label,' · ') FROM (
         SELECT CAST(pi.full_in_qty AS TEXT) || ' × ' || ct.name AS label
         FROM purchase_items pi JOIN cylinder_types ct ON ct.id=pi.cylinder_type_id
         WHERE pi.purchase_id=p.id AND pi.full_in_qty>0
         UNION ALL
         SELECT printf('%g', pci.quantity_milli / 1000.0) || ' ' || pci.item_name AS label
         FROM purchase_catalog_items pci WHERE pci.purchase_id=p.id
       )) AS items_summary
      FROM purchases p JOIN suppliers s ON s.id=p.supplier_id"""


def _purchase_row(pid):
    row = get_db().execute(_list_sql() + " WHERE p.id=?", (pid,)).fetchone()
    if not row:
        raise ApiError("Purchase not found.", 404)
    return row


def _date_filter(query, where, params):
    start, end = query.get("from"), query.get("to")
    parsed = {}
    for key, value, op in (("from", start, ">="), ("to", end, "<=")):
        if value:
            try:
                from datetime import date
                parsed[key] = date.fromisoformat(value)
            except (TypeError, ValueError):
                raise ApiError(f"Invalid {key} date.", field=key)
            where += f" AND p.purchase_date {op} ?"
            params.append(value)
    if parsed.get("from") and parsed.get("to") and parsed["from"] > parsed["to"]:
        raise ApiError("The start date must be on or before the end date.", field="from")
    return where, params


@api_bp.get("/purchases/options")
def purchase_options():
    """Return only active cylinder sizes linked to the selected supplier."""
    db = get_db()
    raw_sid = request.args.get("supplier_id")
    if raw_sid in (None, ""):
        return jsonify([])
    sid = int_field(raw_sid, "Supplier", minimum=1)
    supplier_row(sid)
    rows = db.execute(
        "SELECT ct.id,ct.name,ct.full_qty,ct.empty_qty,ct.purchase_price_paise,ct.security_paise,"
        "si.purchase_price_paise AS supplier_price, COALESCE(si.security_paise,ct.security_paise) AS supplier_security, "
        "COALESCE(si.new_empty_cost_paise,0) AS supplier_empty_cost FROM cylinder_types ct "
        "JOIN supplier_items si ON si.cylinder_type_id=ct.id AND si.supplier_id=? "
        "WHERE ct.active=1 ORDER BY ct.sort_order,ct.id", (sid,)
    ).fetchall()
    return jsonify([{
        "id": r["id"], "name": r["name"],
        "full_stock": visible_cylinder_row(get_db(), r)["full_qty"], "empty_stock": visible_cylinder_row(get_db(), r)["empty_qty"],
        "rate": to_rupees(r["supplier_price"]),
        "security_rate": to_rupees(r["supplier_security"]),
        "new_empty_rate": to_rupees(r["supplier_empty_cost"]),
    } for r in rows])


@api_bp.get("/purchases/catalog-options")
def purchase_catalog_options():
    sid = int_field(request.args.get("supplier_id"), "Supplier", minimum=1)
    supplier_row(sid)
    rows = get_db().execute(
        "SELECT i.id,i.name,i.unit,i.stock_qty_milli,si.purchase_price_paise "
        "FROM supplier_catalog_items si JOIN catalog_items i ON i.id=si.item_id "
        "WHERE si.supplier_id=? AND si.active=1 AND i.active=1 ORDER BY i.name COLLATE NOCASE", (sid,)
    ).fetchall()
    return jsonify([{
        "id": r["id"], "name": r["name"], "unit": r["unit"],
        "stock": quantity_from_milli(visible_catalog_row(get_db(), r)["stock_qty_milli"]),
        "stock_milli": visible_catalog_row(get_db(), r)["stock_qty_milli"],
        "rate": to_rupees(r["purchase_price_paise"]),
    } for r in rows])


@api_bp.get("/purchases")
def purchases_list():
    where, params = " WHERE p.status='active'", []
    if active_mode() == "internal" and request.args.get("record_mode") in ("normal", "internal"):
        where += " AND p.record_mode=?"; params.append(request.args.get("record_mode"))
    where, params = _date_filter(request.args, where, params)
    sid = request.args.get("supplier_id")
    if sid:
        where += " AND p.supplier_id=?"
        params.append(int_field(sid, "Supplier", minimum=1))
    q = (request.args.get("q") or "").strip()
    if q:
        where += " AND (p.number LIKE ? OR COALESCE(p.supplier_invoice_number,'') LIKE ? OR s.name LIKE ? OR s.gstin LIKE ?)"
        params += [f"%{q}%"] * 4
    rows = get_db().execute(_list_sql() + where + " ORDER BY p.purchase_date DESC,p.id DESC LIMIT 5000", params).fetchall()
    return jsonify([_purchase_payload(r) for r in rows])


@api_bp.get("/purchases/summary")
def purchases_summary():
    db = get_db()
    where, params = " WHERE p.status='active'", []
    if active_mode() == "internal" and request.args.get("record_mode") in ("normal", "internal"):
        where += " AND p.record_mode=?"; params.append(request.args.get("record_mode"))
    where, params = _date_filter(request.args, where, params)
    r = db.execute("SELECT COUNT(*) AS count,COALESCE(SUM(p.total_paise),0) AS total FROM purchases p" + where, params).fetchone()
    selected_mode = request.args.get("record_mode") if active_mode() == "internal" else None
    purchase_mode_sql = " AND p.record_mode=?" if selected_mode in ("normal", "internal") else ""
    payment_mode_sql = " AND sp.record_mode=?" if selected_mode in ("normal", "internal") else ""
    payable_params = []
    if purchase_mode_sql:
        payable_params.append(selected_mode)
    if payment_mode_sql:
        payable_params.append(selected_mode)
    # Opening balances belong to the pre-mode normal ledger; internal-only
    # filtering must not accidentally include them as internal payables.
    opening_sql = "CASE WHEN ?='internal' THEN 0 ELSE s.opening_balance_paise END"
    payable_params.insert(0, selected_mode or "all")
    payable = db.execute(
        "SELECT COALESCE(SUM(CASE WHEN balance>0 THEN balance ELSE 0 END),0) FROM ("
        "SELECT " + opening_sql + " + COALESCE((SELECT SUM(p.total_paise) FROM purchases p "
        "WHERE p.supplier_id=s.id AND p.status='active'" + purchase_mode_sql + "),0) "
        "- COALESCE((SELECT SUM(sp.amount_paise) FROM supplier_payments sp "
        "WHERE sp.supplier_id=s.id AND sp.status='active'" + payment_mode_sql + "),0) AS balance "
        "FROM suppliers s WHERE s.active=1)", payable_params
    ).fetchone()[0]
    return jsonify({"purchase_count": r["count"], "total": to_rupees(r["total"]), "payable": to_rupees(payable)})


def _read_payload():
    if request.is_json:
        return body()
    raw = request.form.get("payload")
    if not raw:
        raise ApiError("Purchase details are missing.")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise ApiError("Purchase details are invalid.")
    if not isinstance(data, dict):
        raise ApiError("Purchase details are invalid.")
    return data


def _attachment():
    f = request.files.get("supplier_bill")
    if not f or not f.filename:
        return None, None, None
    from werkzeug.utils import secure_filename
    filename = secure_filename(f.filename)
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_ATTACHMENTS:
        raise ApiError("Attach a PDF or image (PDF, PNG, JPG or WEBP).", field="supplier_bill")
    data = f.read(MAX_ATTACHMENT_BYTES + 1)
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise ApiError("Supplier bill attachment must be 5 MB or smaller.", field="supplier_bill")
    if not data:
        raise ApiError("The selected attachment is empty.", field="supplier_bill")
    mime = {".pdf":"application/pdf", ".png":"image/png", ".jpg":"image/jpeg", ".jpeg":"image/jpeg", ".webp":"image/webp"}[ext]
    return filename, mime, data


@api_bp.post("/purchases")
def purchase_create():
    data = _read_payload()
    db = get_db()
    sid = int_field(data.get("supplier_id"), "Supplier", field="supplier_id", minimum=1)
    supplier_row(sid)
    day = day_field(data)
    supplier_invoice_number = text(data, "supplier_invoice_number", "Supplier invoice number", max_len=100)
    note = text(data, "note", "Note", max_len=500)
    try:
        gst_percent = Decimal(str(data.get("gst_percent", "0") or "0"))
    except InvalidOperation:
        raise ApiError("GST rate must be a valid number.", field="gst_percent")
    if not gst_percent.is_finite() or gst_percent < 0 or gst_percent > 100:
        raise ApiError("GST rate must be a number between 0 and 100.", field="gst_percent")
    items = data.get("items", [])
    catalog_items = data.get("catalog_items", [])
    if not isinstance(items, list) or not isinstance(catalog_items, list):
        raise ApiError("Purchase items must be sent as lists.", field="items")

    wanted, wanted_catalog, subtotal = [], [], 0
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise ApiError("Invalid purchase item.")
        tid = int_field(item.get("cylinder_type_id"), "Cylinder type", minimum=1)
        if tid in seen:
            raise ApiError("A cylinder size can only appear once in a purchase.")
        seen.add(tid)
        full_in = int_field(item.get("full_in", 0), "Full cylinders received", field=f"full_{tid}")
        empty_out = int_field(item.get("empty_out", 0), "Empty cylinders returned", field=f"empty_{tid}")
        new_empty = int_field(item.get("new_empty", 0), "New empty cylinders", field=f"new_empty_{tid}")
        new_full = int_field(item.get("new_full", 0), "New full cylinders", field=f"new_full_{tid}")
        if new_full > full_in:
            raise ApiError("New full cylinders cannot be more than the full cylinders received.", field=f"new_full_{tid}")
        if full_in + empty_out + new_empty == 0:
            continue
        linked = db.execute(
            "SELECT 1 FROM supplier_items WHERE supplier_id=? AND cylinder_type_id=?", (sid, tid)
        ).fetchone()
        if not linked:
            raise ApiError("This cylinder is not supplied by the selected supplier.", 409, field=f"cylinder_{tid}")
        ct_raw = db.execute("SELECT * FROM cylinder_types WHERE id=? AND active=1", (tid,)).fetchone()
        ct = visible_cylinder_row(db, ct_raw) if ct_raw else None
        if not ct:
            raise ApiError("Cylinder type not found.", 404)
        if empty_out > ct["empty_qty"]:
            raise ApiError(f"{ct['name']}: only {ct['empty_qty']} empty cylinders are in this mode's stock to return.", 409, field=f"empty_{tid}")
        physical = physical_cylinder_row(db, tid) or {}
        physical_empty = int(physical.get("empty_qty") or 0)
        if empty_out > physical_empty:
            raise ApiError(f"{ct['name']}: only {physical_empty} empty cylinders are physically available to return.", 409, field=f"empty_{tid}")
        if empty_out and physical_supplier_empty(db, sid, tid) < empty_out:
            raise ApiError(f"{ct['name']}: supplier has only {physical_supplier_empty(db, sid, tid)} empty cylinders physically available.", 409, field=f"empty_{tid}")
        rate = money_field(item, "rate", "Purchase rate", allow_zero=(full_in == 0))
        if full_in and rate <= 0:
            raise ApiError(f"Enter a purchase rate for {ct['name']}.", field=f"rate_{tid}")
        # Deposit is editable per purchase line. Falls back to the saved deposit if not sent.
        if item.get("deposit") in (None, ""):
            own = db.execute("SELECT security_paise FROM supplier_items WHERE supplier_id=? AND cylinder_type_id=?", (sid, tid)).fetchone()
            security_rate = ct["security_paise"] if own is None or own[0] is None else own[0]
        else:
            security_rate = money_field(item, "deposit", "Deposit", allow_zero=True)
        # Separate the non-refundable shell acquisition cost from the
        # refundable supplier security deposit. Older API clients may omit
        # the field; reuse the supplier's saved default or keep it explicitly
        # uncosted (zero) for legacy compatibility.
        if item.get("new_empty_cost") in (None, ""):
            saved_cost = db.execute(
                "SELECT COALESCE(new_empty_cost_paise,0) FROM supplier_items "
                "WHERE supplier_id=? AND cylinder_type_id=?", (sid, tid)
            ).fetchone()
            new_empty_cost = int(saved_cost[0] or 0) if saved_cost else 0
        else:
            new_empty_cost = money_field(item, "new_empty_cost", "New empty shell cost", allow_zero=True)
        amount = (full_in * rate + (new_full + new_empty) * security_rate
                  + new_empty * new_empty_cost)
        subtotal += amount
        wanted.append({"id":tid,"name":ct["name"],"full_in":full_in,"empty_out":empty_out,
                       "new_empty":new_empty,"new_full":new_full,"rate":rate,"security_rate":security_rate,
                       "new_empty_cost":new_empty_cost,"amount":amount})
    seen_catalog = set()
    for item in catalog_items:
        if not isinstance(item, dict):
            raise ApiError("Invalid general catalogue item.")
        item_id = int_field(item.get("item_id"), "Item", minimum=1)
        if item_id in seen_catalog:
            raise ApiError("An item can only appear once in a purchase.")
        seen_catalog.add(item_id)
        quantity_milli = quantity_milli_field(item.get("quantity"), "Item quantity", field=f"quantity_{item_id}")
        rate = money_field(item, "rate", "Item rate", allow_zero=False)
        row = db.execute(
            "SELECT i.id,i.name,i.unit,i.stock_qty_milli FROM catalog_items i "
            "JOIN supplier_catalog_items si ON si.item_id=i.id "
            "WHERE i.id=? AND i.active=1 AND si.supplier_id=? AND si.active=1",
            (item_id, sid),
        ).fetchone()
        if not row:
            raise ApiError("This item is not currently supplied by the selected supplier.", 409, field=f"item_{item_id}")
        if row["unit"] in {"pcs", "packet", "box", "set", "pair"} and quantity_milli % 1000:
            raise ApiError(f"{row['name']} is counted in whole {row['unit']}; enter a whole quantity.", field=f"quantity_{item_id}")
        # Each amount is rounded to the nearest paisa using Decimal arithmetic.
        from decimal import ROUND_HALF_UP
        line_amount = int((Decimal(quantity_milli) * Decimal(rate) / Decimal(1000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        subtotal += line_amount
        wanted_catalog.append({
            "id": item_id, "name": row["name"], "unit": row["unit"],
            "quantity_milli": quantity_milli, "rate": rate, "amount": line_amount,
        })

    if not wanted and not wanted_catalog:
        raise ApiError("Enter a quantity for at least one item.", field="items")

    gst = gst_paise(subtotal, gst_percent)
    total = subtotal + gst
    paid = money_field(data, "paid_amount", "Paid to supplier")
    if paid > total:
        raise ApiError("Amount paid cannot exceed this purchase total. Record an extra amount as a supplier advance.", field="paid_amount")
    paid_from = data.get("paid_from", "cash")
    if paid_from not in RECEIVED_IN:
        raise ApiError("Choose Cash in hand or Bank / UPI.", field="paid_from")
    raw_update_prices = data.get("update_prices", True)
    if not isinstance(raw_update_prices, bool):
        raise ApiError("Update purchase prices must be true or false.", field="update_prices")
    update_prices = raw_update_prices
    attachment_name, attachment_mime, attachment_data = _attachment()

    with transaction(db):
        # Recheck the supplier after taking the write lock. This avoids creating
        # purchases against a supplier archived while the form was open.
        active_supplier = db.execute("SELECT id FROM suppliers WHERE id=? AND active=1", (sid,)).fetchone()
        if not active_supplier:
            raise ApiError("Supplier not found or no longer active.", 404, field="supplier_id")
        # Recheck supplier links and empty-cylinder stock after taking the write lock.
        # This prevents a purchase being saved after a supplier-item link is removed
        # while the form is open, and avoids concurrent returns of the same empties.
        for item in wanted:
            linked = db.execute(
                "SELECT 1 FROM supplier_items WHERE supplier_id=? AND cylinder_type_id=?",
                (sid, item["id"]),
            ).fetchone()
            if not linked:
                raise ApiError("This cylinder is no longer supplied by the selected supplier.", 409,
                               field=f"cylinder_{item['id']}")
            current_raw = db.execute(
                "SELECT * FROM cylinder_types WHERE id=? AND active=1", (item["id"],)
            ).fetchone()
            current_stock = visible_cylinder_row(db, current_raw) if current_raw else None
            if not current_stock or item["empty_out"] > current_stock["empty_qty"]:
                available = current_stock["empty_qty"] if current_stock else 0
                raise ApiError(f"{item['name']}: only {available} empty cylinders are in stock to return.",
                               409, field=f"empty_{item['id']}")
        record_mode = active_mode()
        number = next_number(db, "purchase_internal", "PI") if record_mode == "internal" else next_number(db, "purchase", "P")
        pid = db.execute(
            "INSERT INTO purchases(number,supplier_invoice_number,supplier_id,purchase_date,subtotal_paise,gst_percent,"
            "gst_paise,total_paise,note,supplier_bill_name,supplier_bill_mime,supplier_bill_data,record_mode) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (number,supplier_invoice_number,sid,day,subtotal,str(gst_percent),gst,total,note,
             attachment_name,attachment_mime,attachment_data,record_mode)
        ).lastrowid
        for item in wanted:
            db.execute(
                "INSERT INTO purchase_items(purchase_id,cylinder_type_id,full_in_qty,empty_out_qty,new_empty_qty,new_full_qty,"
                "new_empty_cost_paise,rate_paise,security_rate_paise,amount_paise) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (pid,item["id"],item["full_in"],item["empty_out"],item["new_empty"],item["new_full"],
                 item["new_empty_cost"],item["rate"],item["security_rate"],item["amount"]),
            )
            db.execute(
                "UPDATE cylinder_types SET full_qty=full_qty+?, empty_qty=empty_qty-?+? WHERE id=?",
                (item["full_in"],item["empty_out"],item["new_empty"],item["id"]),
            )
            db.execute(   # this supplier's own empties (never below 0)
                "UPDATE supplier_items SET empty_qty=MAX(0, empty_qty-?+?) WHERE supplier_id=? AND cylinder_type_id=?",
                (item["empty_out"], item["new_empty"], sid, item["id"]),
            )
            supplier_empty_delta = item["new_empty"] - item["empty_out"]
            if supplier_empty_delta:
                db.execute("INSERT INTO supplier_empty_movements(supplier_id,cylinder_type_id,quantity_delta,ref_type,ref_id,record_mode) VALUES(?,?,?,?,?,?)",
                           (sid, item["id"], supplier_empty_delta, "purchase", pid, record_mode))
            db.execute(
                "INSERT INTO stock_movements(cylinder_type_id,ref_type,ref_id,full_delta,empty_delta,note,record_mode) VALUES(?,?,?,?,?,?,?)",
                (item["id"],"purchase",pid,item["full_in"],item["new_empty"]-item["empty_out"],f"Purchase {number}", record_mode),
            )
            # FIFO: remember what these full cylinders cost, so later price changes never rewrite old profit.
            lots.add_lot(db, item["id"], item["full_in"], item["rate"], day, pid)
            db.execute("UPDATE stock_lots SET supplier_id=? WHERE purchase_id=? AND cylinder_type_id=?", (sid, pid, item["id"]))
            if item["new_full"] or item["new_empty"]:      # deposit paid on brand-new cylinders
                new_total = item["new_full"] + item["new_empty"]
                db.execute(
                    "INSERT INTO cylinder_deposits(cylinder_type_id,supplier_id,kind,qty,amount_paise,purchase_id,note,record_mode) VALUES(?,?,?,?,?,?,?,?)",
                    (item["id"], sid, "paid", new_total, new_total * item["security_rate"], pid, f"Purchase {number}", record_mode))
            if update_prices and item["full_in"]:
                db.execute(
                    "INSERT INTO supplier_items(supplier_id,cylinder_type_id,purchase_price_paise) VALUES(?,?,?) "
                    "ON CONFLICT(supplier_id,cylinder_type_id) DO UPDATE SET purchase_price_paise=excluded.purchase_price_paise",
                    (sid,item["id"],item["rate"]),
                )
                db.execute("UPDATE cylinder_types SET purchase_price_paise=? WHERE id=?", (item["rate"],item["id"]))
            if update_prices and (item["new_full"] or item["new_empty"]):
                db.execute("UPDATE cylinder_types SET security_paise=? WHERE id=?", (item["security_rate"],item["id"]))
                db.execute("UPDATE supplier_items SET security_paise=? WHERE supplier_id=? AND cylinder_type_id=?",
                           (item["security_rate"], sid, item["id"]))
            if update_prices and item["new_empty"]:
                db.execute(
                    "UPDATE supplier_items SET new_empty_cost_paise=? WHERE supplier_id=? AND cylinder_type_id=?",
                    (item["new_empty_cost"], sid, item["id"]),
                )
        for item in wanted_catalog:
            # Verify the supplier-item link still exists while holding the write lock.
            link = db.execute(
                "SELECT 1 FROM supplier_catalog_items WHERE supplier_id=? AND item_id=? AND active=1",
                (sid, item["id"]),
            ).fetchone()
            if not link:
                raise ApiError(f"{item['name']} is no longer supplied by this supplier.", 409)
            db.execute(
                "INSERT INTO purchase_catalog_items(purchase_id,item_id,item_name,unit,quantity_milli,rate_paise,amount_paise) "
                "VALUES(?,?,?,?,?,?,?)",
                (pid,item["id"],item["name"],item["unit"],item["quantity_milli"],item["rate"],item["amount"]),
            )
            db.execute(
                "UPDATE catalog_items SET stock_qty_milli=stock_qty_milli+? WHERE id=?",
                (item["quantity_milli"],item["id"]),
            )
            db.execute(
                "INSERT INTO catalog_stock_movements(item_id,purchase_id,quantity_delta_milli,note,record_mode) VALUES(?,?,?,?,?)",
                (item["id"],pid,item["quantity_milli"],f"Purchase {number}",record_mode),
            )
            if update_prices:
                db.execute(
                    "UPDATE supplier_catalog_items SET purchase_price_paise=? WHERE supplier_id=? AND item_id=?",
                    (item["rate"],sid,item["id"]),
                )
                db.execute("UPDATE catalog_items SET purchase_price_paise=? WHERE id=?", (item["rate"],item["id"]))

        if paid:
            payment_number = next_number(db, "supplier_payment_internal", "SPI") if record_mode == "internal" else next_number(db, "supplier_payment", "SP")
            db.execute(
                "INSERT INTO supplier_payments(number,supplier_id,purchase_id,amount_paise,payment_date,paid_from,note,record_mode) "
                "VALUES(?,?,?,?,?,?,?,?)", (payment_number,sid,pid,paid,day,paid_from,f"Initial payment for {number}", record_mode),
            )
    return jsonify(_purchase_payload(_purchase_row(pid))), 201


@api_bp.get("/purchases/<int:pid>")
def purchase_get(pid):
    row = _purchase_row(pid)
    db = get_db()
    items = db.execute(
        "SELECT pi.*,ct.name FROM purchase_items pi JOIN cylinder_types ct ON ct.id=pi.cylinder_type_id "
        "WHERE pi.purchase_id=? ORDER BY pi.id", (pid,)
    ).fetchall()
    catalog_rows = db.execute(
        "SELECT item_id,item_name,unit,quantity_milli,rate_paise,amount_paise "
        "FROM purchase_catalog_items WHERE purchase_id=? ORDER BY id", (pid,)
    ).fetchall()
    payments = db.execute(
        "SELECT id,number,amount_paise,payment_date,paid_from,note,status FROM supplier_payments "
        "WHERE purchase_id=? ORDER BY payment_date,id", (pid,)
    ).fetchall()
    result = _purchase_payload(row)
    result.update({
        "items": [{"cylinder_type_id":i["cylinder_type_id"],"name":i["name"],"full_in":i["full_in_qty"],
                   "empty_out":i["empty_out_qty"],"new_empty":i["new_empty_qty"],"new_full":i["new_full_qty"],
                   "rate":to_rupees(i["rate_paise"]),"security_rate":to_rupees(i["security_rate_paise"]),
                   "new_empty_cost":to_rupees(i["new_empty_cost_paise"]),
                   "amount":to_rupees(i["amount_paise"])} for i in items],
        "catalog_items": [{"item_id":i["item_id"],"name":i["item_name"],"unit":i["unit"],
                           "quantity":quantity_from_milli(i["quantity_milli"]),
                           "rate":to_rupees(i["rate_paise"]),"amount":to_rupees(i["amount_paise"])}
                          for i in catalog_rows],
        "payments": [{"id":p["id"],"number":p["number"],"amount":to_rupees(p["amount_paise"]),
                      "date":p["payment_date"],"paid_from":p["paid_from"],"note":p["note"],"status":p["status"]} for p in payments],
        "attachment_url": f"/api/purchases/{pid}/attachment" if row["has_attachment"] else None,
        "attachment_name": row["supplier_bill_name"],
        "attachment_mime": row["supplier_bill_mime"],
    })
    return jsonify(result)


@api_bp.put("/purchases/<int:pid>/supplier-invoice-number")
def purchase_supplier_invoice_number_update(pid):
    """Save the original supplier invoice number on an existing purchase entry."""
    data = body()
    invoice_number = text(data, "supplier_invoice_number", "Supplier invoice number", max_len=100)
    db = get_db()
    with transaction(db):
        exists = db.execute("SELECT id FROM purchases WHERE id=?", (pid,)).fetchone()
        if not exists:
            raise ApiError("Purchase not found.", 404)
        db.execute("UPDATE purchases SET supplier_invoice_number=? WHERE id=?", (invoice_number, pid))
    return jsonify(_purchase_payload(_purchase_row(pid)))


@api_bp.post("/purchases/<int:pid>/attachment")
def purchase_attachment_upload(pid):
    """Attach or replace the supplier's original invoice after the purchase is recorded."""
    filename, mime, data = _attachment()
    if not data:
        raise ApiError("Choose a supplier invoice file first.", field="supplier_bill")
    db = get_db()
    with transaction(db):
        exists = db.execute("SELECT id FROM purchases WHERE id=?", (pid,)).fetchone()
        if not exists:
            raise ApiError("Purchase not found.", 404)
        db.execute(
            "UPDATE purchases SET supplier_bill_name=?,supplier_bill_mime=?,supplier_bill_data=? WHERE id=?",
            (filename, mime, data, pid),
        )
    return jsonify({
        "ok": True,
        "attachment_name": filename,
        "attachment_mime": mime,
        "attachment_url": f"/api/purchases/{pid}/attachment",
    })


@api_bp.delete("/purchases/<int:pid>/attachment")
def purchase_attachment_delete(pid):
    """Remove an incorrect attachment while retaining the purchase ledger entry."""
    db = get_db()
    with transaction(db):
        exists = db.execute("SELECT id FROM purchases WHERE id=?", (pid,)).fetchone()
        if not exists:
            raise ApiError("Purchase not found.", 404)
        db.execute(
            "UPDATE purchases SET supplier_bill_name=NULL,supplier_bill_mime=NULL,supplier_bill_data=NULL WHERE id=?",
            (pid,),
        )
    return jsonify({"ok": True})


@api_bp.get("/purchases/<int:pid>/attachment")
def purchase_attachment(pid):
    row = get_db().execute(
        "SELECT supplier_bill_name,supplier_bill_mime,supplier_bill_data FROM purchases WHERE id=?", (pid,)
    ).fetchone()
    if not row:
        raise ApiError("Purchase not found.", 404)
    if not row["supplier_bill_data"]:
        raise ApiError("No supplier bill is attached to this purchase.", 404)
    response = send_file(BytesIO(row["supplier_bill_data"]), mimetype=row["supplier_bill_mime"],
                         download_name=row["supplier_bill_name"], as_attachment=False, max_age=0)
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


# ---------- Stock lots (FIFO) ----------
@api_bp.get("/stock-lots")
def stock_lots_list():
    """Every lot of full cylinders: bought when, from whom, at what price, how many left.

    ?cylinder_type_id=  limit to one size      ?open=1  only lots that still have cylinders
    Oldest first, which is the order cylinders are sold in.
    """
    where, params = [], []
    tid = request.args.get("cylinder_type_id")
    if tid:
        where.append("l.cylinder_type_id=?")
        params.append(int_field(tid, "Cylinder type", minimum=1))
    if request.args.get("open") == "1":
        where.append("l.qty_left>0")
    rows = get_db().execute(
        "SELECT l.*, ct.name AS cylinder, pu.number AS purchase_number, s.name AS supplier "
        "FROM stock_lots l JOIN cylinder_types ct ON ct.id=l.cylinder_type_id "
        "LEFT JOIN purchases pu ON pu.id=l.purchase_id LEFT JOIN suppliers s ON s.id=pu.supplier_id"
        + (" WHERE " + " AND ".join(where) if where else "") +
        " ORDER BY l.cylinder_type_id, CASE l.source WHEN 'opening' THEN 0 ELSE 1 END, l.lot_date, l.id", params
    ).fetchall()
    out, value_left = [], 0
    for r in rows:
        left_value = r["qty_left"] * r["unit_cost_paise"]
        value_left += left_value
        out.append({
            "id": r["id"], "cylinder_type_id": r["cylinder_type_id"], "cylinder": r["cylinder"],
            "source": r["source"], "purchase_id": r["purchase_id"], "purchase_number": r["purchase_number"],
            "supplier": r["supplier"], "date": r["lot_date"], "qty_in": r["qty_in"], "qty_left": r["qty_left"],
            "unit_cost": to_rupees(r["unit_cost_paise"]), "value_left": to_rupees(left_value),
        })
    return jsonify({"lots": out, "stock_value": to_rupees(value_left)})
