"""PDF and Excel exports for the existing Agni page tabs.

The export layer reads the same SQLite records as the page APIs. It is intentionally
read-only and does not create or alter any schema objects.
"""
from datetime import date, datetime
from io import BytesIO
from xml.sax.saxutils import escape

from flask import request, send_file
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
import xlsxwriter

from db import get_db
from money import to_rupees
from record_modes import active_mode
from . import api_bp
from .util import ApiError, RECEIVED_IN
from . import customers as customers_api
from . import payments as payments_api
from . import purchases as purchases_api
from . import sales as sales_api
from .receipt_allocation import customer_allocation_map
from . import stock as stock_api
from . import suppliers as suppliers_api

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _report(title, columns, rows, note=""):
    return {"title": title, "columns": columns, "rows": rows, "note": note}


def _date_filters():
    start, end = request.args.get("from", "").strip(), request.args.get("to", "").strip()
    for label, value in (("from", start), ("to", end)):
        if value:
            try:
                date.fromisoformat(value)
            except ValueError:
                raise ApiError(f"Invalid {label} date.", field=label)
    if start and end and start > end:
        raise ApiError("The start date must be on or before the end date.", field="from")
    return start, end


def _append_dates(where, params, column):
    start, end = _date_filters()
    if start:
        where.append(f"{column} >= ?")
        params.append(start)
    if end:
        where.append(f"{column} <= ?")
        params.append(end)


def _rows_sales(db):
    where, params = ["1=1"], []
    if request.args.get("record_mode") in ("normal", "internal"):
        where.append("s.record_mode=?")
        params.append(request.args.get("record_mode"))
    _append_dates(where, params, "s.sale_date")
    q = (request.args.get("q") or "").strip()
    if q:
        where.append("(s.number LIKE ? OR COALESCE(c.name,'Walk-in customer') LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%"])
    clause = " AND ".join(where)
    rows = db.execute(
        "SELECT s.id,s.customer_id,s.number,s.record_mode,s.sale_date,s.created_at,s.total_paise,s.paid_paise,s.received_in,s.status,"
        "c.name AS customer_name,"
        "CASE WHEN COALESCE(s.taxable_paise,0)=0 AND NOT EXISTS("
        "SELECT 1 FROM sale_lines l WHERE l.sale_id=s.id) THEN s.total_paise "
        "ELSE COALESCE(s.taxable_paise,0)+COALESCE(s.gst_paise,0) END AS sales_value,"
        "CASE WHEN EXISTS(SELECT 1 FROM sale_lines l WHERE l.sale_id=s.id AND l.kind='product') THEN "
        "(SELECT CAST(COALESCE(SUM(l.qty_milli),0)/1000 AS INTEGER) FROM sale_lines l WHERE l.sale_id=s.id "
        "AND l.kind='product' AND l.action IN ('refill','new_full')) ELSE "
        "(SELECT COALESCE(SUM(i.qty_out),0) FROM sale_items i WHERE i.sale_id=s.id) END AS cylinders "
        "FROM sales s LEFT JOIN customers c ON c.id=s.customer_id WHERE " + clause +
        " ORDER BY s.sale_date DESC,s.id DESC", params,
    ).fetchall()
    result = []
    allocation_cache = {}
    for r in rows:
        total, paid_at_sale = int(r["total_paise"] or 0), int(r["paid_paise"] or 0)
        credits_applied = 0
        if r["status"] == "active" and r["customer_id"] is not None:
            cid = int(r["customer_id"])
            if cid not in allocation_cache:
                allocation_cache[cid] = customer_allocation_map(db, cid)
            allocation = allocation_cache[cid].get(int(r["id"]))
            if allocation:
                paid = int(allocation["paid_paise"])
                credits_applied = int(allocation["credits_applied_paise"])
                due = int(allocation["due_paise"])
            else:
                paid, due = paid_at_sale, max(0, total - paid_at_sale)
        else:
            paid, due = paid_at_sale, max(0, total - paid_at_sale)
        status = ("Cancelled" if r["status"] == "cancelled" else
                  "Paid" if paid >= total else "Udhaar" if paid == 0 else "Part paid")
        result.append({
            "date": r["sale_date"], "invoice": r["number"],
            "source_mode": "Internal" if r["record_mode"] == "internal" else "Normal",
            "customer": r["customer_name"] or "Walk-in customer",
            "sales_value": int(r["sales_value"] or 0) / 100,
            "invoice_total": total / 100, "paid_at_sale": paid_at_sale / 100,
            "credits_applied": credits_applied / 100, "paid": paid / 100,
            "due": due / 100,
            "cylinders": float(r["cylinders"] or 0),
            "received_in": RECEIVED_IN.get(r["received_in"], r["received_in"]),
            "status": status,
        })
    return _report("Sales history", [
        ("Date", "date", "text"), ("Invoice", "invoice", "text"), ("Source mode", "source_mode", "text"),
        ("Customer", "customer", "text"), ("Sales value", "sales_value", "money"),
        ("Invoice total", "invoice_total", "money"), ("Paid at Sale", "paid_at_sale", "money"),
        ("Customer Credits Applied", "credits_applied", "money"), ("Total Settled", "paid", "money"),
        ("Due", "due", "money"), ("Cylinders", "cylinders", "number"),
        ("Received in", "received_in", "text"), ("Status", "status", "text"),
    ], result, "Customer receipts and advances are allocated oldest-open-invoice-first and shown separately from the amount received when the invoice was created. Cancelled invoices are retained and marked.")


def _rows_customers(db):
    where, params = ["c.active=1"], []
    q = (request.args.get("q") or "").strip()
    if q:
        where.append("(c.name LIKE ? OR c.phone LIKE ? OR c.address LIKE ?)")
        params.extend([f"%{q}%"] * 3)
    kind = request.args.get("type")
    if kind in ("retail", "wholesale"):
        where.append("c.type=?")
        params.append(kind)
    rows = db.execute(customers_api.SELECT + " WHERE " + " AND ".join(where) + " ORDER BY c.name COLLATE NOCASE", params).fetchall()
    mapped = [customers_api._dict(r) for r in rows]
    if request.args.get("owing") == "1":
        mapped = [r for r in mapped if float(r["balance"]) > 0]
    data = [{
        "name": r["name"], "type": r["type_label"], "phone": r["phone"] or "",
        "address": r["address"] or "", "cylinders": r["cylinders"],
        "opening_balance": float(r["opening_balance"]), "balance": float(r["balance"]),
    } for r in mapped]
    return _report("Customers", [
        ("Customer", "name", "text"), ("Type", "type", "text"), ("Phone", "phone", "text"),
        ("Address", "address", "text"), ("Cylinders held", "cylinders", "number"),
        ("Opening balance", "opening_balance", "money"), ("Outstanding balance", "balance", "money"),
    ], data, "Customer balances follow the customer ledger. Positive balances are receivable; negative balances are advances.")


def _rows_payments(db):
    where, params = ["1=1"], []
    _append_dates(where, params, "p.payment_date")
    q = (request.args.get("q") or "").strip()
    if q:
        where.append("(c.name LIKE ? OR p.number LIKE ? OR p.note LIKE ?)")
        params.extend([f"%{q}%"] * 3)
    rows = db.execute(
        payments_api.PAY_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY p.payment_date DESC,p.id DESC", params
    ).fetchall()
    data = [{
        "date": r["payment_date"], "receipt": r["number"],
        "source_mode": "Internal" if r["record_mode"] == "internal" else "Normal",
        "customer": r["customer_name"],
        "received_in": RECEIVED_IN.get(r["received_in"], r["received_in"]),
        "amount": int(r["amount_paise"] or 0) / 100, "note": r["note"] or "",
        "status": "Cancelled" if r["status"] == "cancelled" else "Active",
    } for r in rows]
    return _report("Customer payment history", [
        ("Date", "date", "text"), ("Receipt", "receipt", "text"), ("Source mode", "source_mode", "text"),
        ("Customer", "customer", "text"), ("Received in", "received_in", "text"),
        ("Amount", "amount", "money"), ("Note", "note", "text"), ("Status", "status", "text"),
    ], data, "Cancelled receipts remain listed and are marked; they are not included in active customer balances.")


def _rows_customer_ledger(db, cid):
    row = customers_api.customer_row(cid, include_inactive=True)
    payload = customers_api.customer_ledger(cid).get_json()
    data = [{
        "date": r.get("date") or "Opening", "type": r.get("kind", "").capitalize(),
        "source_mode": r.get("source_mode", "Opening"),
        "detail": r.get("detail") or "", "sub": r.get("sub") or "",
        "sale": None if r.get("sale") in (None, "") else float(r["sale"]),
        "paid": None if r.get("paid") in (None, "") else float(r["paid"]),
        "balance": float(r.get("balance") or 0), "status": r.get("status", ""),
    } for r in payload["rows"]]
    return _report(f"Customer statement — {row['name']}", [
        ("Date", "date", "text"), ("Type", "type", "text"), ("Source mode", "source_mode", "text"),
        ("Detail", "detail", "text"),
        ("More information", "sub", "text"), ("Sale / debit", "sale", "money"),
        ("Payment / credit", "paid", "money"), ("Balance", "balance", "money"),
        ("Status", "status", "text"),
    ], data, f"Closing balance: Rs {payload['closing_balance']}. Cancelled records remain visible but do not change the running balance.")


def _rows_customer_cylinders(db, cid):
    customer = customers_api.customer_row(cid, include_inactive=True)
    holdings = customers_api.customer_holdings(cid).get_json()
    cylinder_data = customers_api._cylinders_payload(db, cid)
    data = [{
        "record": "Current holding", "date": "As of today",
        "source_mode": "Combined current balance" if active_mode() == "internal" else "Normal current balance",
        "cylinder": r["name"], "supplier": r.get("supplier_name") or "Unassigned", "quantity": r["qty"],
        "deposit_each": float(r["deposit_each"]), "deposit_total": float(r["deposit_total"]),
        "change": None, "detail": "Current cylinders held by customer",
    } for r in holdings]
    data.extend([{
        "record": "Movement history", "date": r["date"], "source_mode": r.get("source_mode", "Normal"),
        "cylinder": r["type"], "supplier": "", "quantity": None, "deposit_each": None, "deposit_total": None,
        "change": r["delta"], "detail": (r.get("detail") or "") +
                   ((" · " + r["note"]) if r.get("note") else ""),
    } for r in cylinder_data["history"]])
    return _report(f"Cylinder holdings — {customer['name']}", [
        ("Record", "record", "text"), ("Date", "date", "text"), ("Source mode", "source_mode", "text"),
        ("Cylinder", "cylinder", "text"),
        ("Supplier", "supplier", "text"), ("Quantity held", "quantity", "number"),
        ("Deposit each", "deposit_each", "money"), ("Deposit total", "deposit_total", "money"),
        ("Movement change", "change", "number"), ("Detail", "detail", "text"),
    ], data, "The export includes the current supplier-specific holdings and the cylinder ledger history shown on the Cylinders tab.")


def _rows_customer_prices(db, cid):
    customer = customers_api.customer_row(cid, include_inactive=True)
    rows = customers_api.customer_prices(cid).get_json()
    data = [{
        "cylinder": r.get("name", ""), "regular_price": float(r.get("default_price") or 0),
        "special_price": None if r.get("special_price") in (None, "") else float(r["special_price"]),
    } for r in rows]
    return _report(f"Special prices — {customer['name']}", [
        ("Cylinder", "cylinder", "text"), ("Regular price", "regular_price", "money"),
        ("Special price", "special_price", "money"),
    ], data)


def _rows_suppliers(db):
    where, params = ["s.active=1"], []
    q = (request.args.get("q") or "").strip()
    if q:
        where.append("(s.name LIKE ? OR s.gstin LIKE ? OR s.phone LIKE ? OR s.address LIKE ?)")
        params.extend([f"%{q}%"] * 4)
    rows = db.execute(suppliers_api.SUPPLIER_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY s.name COLLATE NOCASE", params).fetchall()
    data = [{
        "supplier": r["name"], "gstin": r["gstin"], "phone": r["phone"] or "",
        "address": r["address"] or "", "opening": int(r["opening_balance_paise"] or 0) / 100,
        "purchases": int(r["total_purchases_paise"] or 0) / 100,
        "paid": int(r["total_paid_paise"] or 0) / 100,
        "balance": int(r["balance"] or 0) / 100, "purchase_count": r["purchase_count"],
        "last_purchase": r["last_purchase"] or "",
    } for r in rows]
    return _report("Suppliers", [
        ("Supplier", "supplier", "text"), ("GSTIN", "gstin", "text"), ("Phone", "phone", "text"),
        ("Address", "address", "text"), ("Opening balance", "opening", "money"),
        ("Purchases", "purchases", "money"), ("Paid", "paid", "money"),
        ("Payable / advance", "balance", "money"), ("Purchase bills", "purchase_count", "number"),
        ("Last purchase", "last_purchase", "text"),
    ], data, "A positive supplier balance is payable; a negative balance is an advance with the supplier.")


def _rows_purchases(db, supplier_id=None):
    where, params = ["p.status='active'"], []
    if request.args.get("record_mode") in ("normal", "internal"):
        where.append("p.record_mode=?")
        params.append(request.args.get("record_mode"))
    _append_dates(where, params, "p.purchase_date")
    sid = supplier_id or request.args.get("supplier_id")
    if sid:
        try:
            sid = int(sid)
        except (TypeError, ValueError):
            raise ApiError("Invalid supplier.", field="supplier_id")
        where.append("p.supplier_id=?")
        params.append(sid)
    q = (request.args.get("q") or "").strip()
    if q:
        where.append("(p.number LIKE ? OR COALESCE(p.supplier_invoice_number,'') LIKE ? OR s.name LIKE ? OR s.gstin LIKE ?)")
        params.extend([f"%{q}%"] * 4)
    rows = db.execute(purchases_api._list_sql() + " WHERE " + " AND ".join(where) +
                      " ORDER BY p.purchase_date DESC,p.id DESC", params).fetchall()
    data = []
    for r in rows:
        p = purchases_api._purchase_payload(r)
        shell_cost = db.execute(
            "SELECT COALESCE(SUM(new_empty_qty*COALESCE(new_empty_cost_paise,0)),0) "
            "FROM purchase_items WHERE purchase_id=?", (r["id"],)
        ).fetchone()[0]
        data.append({
            "date": p["date"], "bill": p["number"],
            "source_mode": "Internal" if p["record_mode"] == "internal" else "Normal",
            "supplier_invoice": p["supplier_invoice_number"] or "",
            "supplier": p["supplier"], "items": p["items_summary"], "subtotal": float(p["subtotal"]),
            "empty_shell_cost": float(shell_cost or 0) / 100,
            "gst": float(p["gst"]), "total": float(p["total"]),
            "paid": float(p["paid"]), "due": float(p["due"]), "status": p["status"],
            "note": p["note"] or "",
        })
    title = "Supplier purchases" if supplier_id else "Purchases"
    return _report(title, [
        ("Date", "date", "text"), ("Agni Ref", "bill", "text"), ("Source mode", "source_mode", "text"),
        ("Supplier Invoice No.", "supplier_invoice", "text"), ("Supplier", "supplier", "text"),
        ("Items", "items", "text"), ("Subtotal", "subtotal", "money"),
        ("New empty shell acquisition cost (included in subtotal)", "empty_shell_cost", "money"), ("GST", "gst", "money"),
        ("Total", "total", "money"), ("Paid", "paid", "money"), ("Due", "due", "money"),
        ("Status", "status", "text"), ("Note", "note", "text"),
    ], data, "Cancelled purchase records are excluded, matching the Purchases page.")


def _rows_supplier_statement(db, sid):
    supplier = suppliers_api.supplier_row(sid, include_inactive=True)
    payload = suppliers_api.supplier_ledger(sid).get_json()
    data = [{
        "date": r.get("date") or "Opening", "source_mode": r.get("source_mode", "Opening"),
        "detail": r.get("detail") or "", "more": r.get("sub") or "",
        "purchase": None if r.get("purchase") in (None, "") else float(r["purchase"]),
        "paid": None if r.get("paid") in (None, "") else float(r["paid"]),
        "balance": float(r.get("balance") or 0), "status": r.get("status", ""),
    } for r in payload["rows"]]
    return _report(f"Supplier statement — {supplier['name']}", [
        ("Date", "date", "text"), ("Source mode", "source_mode", "text"),
        ("Detail", "detail", "text"), ("More information", "more", "text"),
        ("Purchase / debit", "purchase", "money"), ("Paid / credit", "paid", "money"),
        ("Balance", "balance", "money"), ("Status", "status", "text"),
    ], data, f"Closing balance: Rs {payload['closing_balance']}. Cancelled ledger rows remain visible but do not affect the balance.")


def _rows_supplier_items(db, sid):
    supplier = suppliers_api.supplier_row(sid, include_inactive=True)
    cylinders = suppliers_api.supplier_items_get(sid).get_json()
    goods = suppliers_api.supplier_catalog_items_get(sid).get_json()
    data = []
    for r in cylinders:
        data.append({
            "kind": "Cylinder", "item": r["name"], "unit": "cylinder", "stock": None,
            "supplier_price": float(r["purchase_price"]), "sale_price": float(r["sale_price"]),
            "security": float(r["security_price"]),
        })
    for r in goods:
        data.append({
            "kind": "Other item", "item": r["name"], "unit": r["unit"], "stock": float(r["stock"]),
            "supplier_price": float(r["purchase_price"]), "sale_price": float(r["sale_price"]),
            "security": None,
        })
    return _report(f"Items supplied — {supplier['name']}", [
        ("Type", "kind", "text"), ("Item", "item", "text"), ("Unit", "unit", "text"),
        ("Current stock", "stock", "number"), ("Supplier purchase rate", "supplier_price", "money"),
        ("Sale price", "sale_price", "money"), ("Security deposit", "security", "money"),
    ], data)


def _rows_stock(db):
    payload = stock_api._stock_payload(db)
    data = []
    for c in payload["cylinders"]:
        data.append({
            "kind": "Cylinder", "item": c["name"], "unit": "cylinder",
            "full": c["full"], "empty": c["empty"], "damaged": c["damaged"],
            "with_customers": c["with_customers"], "quantity": c["full"] + c["empty"] + c["damaged"] + c["with_customers"],
            "sale_price": float(c["sale_price"]), "wholesale": float(c["wholesale_price"]),
            "purchase": float(c["purchase_price"]), "security": float(c["security"]),
            "stock_value": float(c["stock_value"]), "margin": float(c["margin"]),
            "suppliers": ", ".join(c["suppliers"]),
        })
    for it in payload["items"]:
        data.append({
            "kind": "Other item", "item": it["name"], "unit": it["unit"],
            "full": None, "empty": None, "damaged": None, "with_customers": None,
            "quantity": float(it["qty"]), "sale_price": float(it["sale_price"]),
            "wholesale": float(it["wholesale_price"]), "purchase": float(it["purchase_price"]),
            "security": None, "stock_value": float(it["stock_value"]),
            "margin": float(it["margin"]), "suppliers": ", ".join(it["suppliers"]),
        })
    return _report("Stock & Price", [
        ("Type", "kind", "text"), ("Item", "item", "text"), ("Unit", "unit", "text"),
        ("Full", "full", "number"), ("Empty", "empty", "number"), ("Damaged", "damaged", "number"),
        ("With customers", "with_customers", "number"), ("Total quantity", "quantity", "number"),
        ("Sale price", "sale_price", "money"), ("Wholesale price", "wholesale", "money"),
        ("Purchase price", "purchase", "money"), ("Security", "security", "money"),
        ("Stock value at cost", "stock_value", "money"), ("Margin / unit", "margin", "money"),
        ("Suppliers", "suppliers", "text"),
    ], data, "Stock quantity and valuation are current snapshots, not historical balances.")


def _rows_stock_history(db):
    tid_raw = request.args.get("cylinder_type_id")
    where, params = "", []
    if tid_raw:
        try:
            tid = int(tid_raw)
            if tid < 1:
                raise ValueError
        except (TypeError, ValueError):
            raise ApiError("Invalid cylinder size.", field="cylinder_type_id")
        where = " WHERE m.cylinder_type_id=?"
        params.append(tid)
    rows = []
    sql = (
        "SELECT m.id,COALESCE(dd.dispatch_date || ' 12:00:00',m.moved_at) AS moved_at,m.ref_type,m.note,"
        "m.full_delta,m.empty_delta,m.damaged_delta,m.record_mode,t.name,"
        "COALESCE(p.number,s.number,CASE WHEN dd.id IS NOT NULL THEN 'Dispatch #' || dd.id END) AS number "
        "FROM stock_movements m JOIN cylinder_types t ON t.id=m.cylinder_type_id "
        "LEFT JOIN purchases p ON m.ref_type='purchase' AND p.id=m.ref_id "
        "LEFT JOIN sales s ON m.ref_type IN ('sale','sale_cancel') AND s.id=m.ref_id "
        "LEFT JOIN damaged_cylinder_dispatches dd ON m.ref_type='damaged_send_back' AND dd.id=m.ref_id" + where +
        " ORDER BY COALESCE(dd.dispatch_date || ' 12:00:00',m.moved_at) DESC,m.id DESC"
    )
    for r in db.execute(sql, params):
        label = stock_api.MOVEMENT_LABEL.get(r["ref_type"], (r["ref_type"] or "Change").replace("_", " ").capitalize())
        rows.append({
            "date": r["moved_at"], "item": r["name"], "movement": label,
            "source_mode": "Internal" if r["record_mode"] == "internal" else "Normal",
            "reference": r["number"] or (r["note"] if r["ref_type"] in ("adjustment", "opening") else ""),
            "full_delta": r["full_delta"], "empty_delta": r["empty_delta"], "damaged_delta": r["damaged_delta"],
            "quantity_delta": None, "unit": "cylinder",
        })
    if not tid_raw:
        catalog_rows = db.execute(
            "SELECT * FROM ("
            "SELECT a.id AS row_id,a.moved_at,a.kind,a.note,a.quantity_delta_milli AS delta,i.name,i.unit,NULL AS number,a.record_mode "
            "FROM catalog_adjustments a JOIN catalog_items i ON i.id=a.item_id "
            "UNION ALL SELECT c.id,c.moved_at,'purchase',c.note,c.quantity_delta_milli,i.name,i.unit,p.number,c.record_mode "
            "FROM catalog_stock_movements c JOIN catalog_items i ON i.id=c.item_id JOIN purchases p ON p.id=c.purchase_id "
            "UNION ALL SELECT m.id,m.moved_at,m.kind,m.note,m.quantity_delta_milli,i.name,i.unit,s.number,m.record_mode "
            "FROM catalog_sale_movements m JOIN catalog_items i ON i.id=m.item_id JOIN sales s ON s.id=m.sale_id"
            ") ORDER BY moved_at DESC,row_id DESC"
        ).fetchall()
        for r in catalog_rows:
            rows.append({
                "date": r["moved_at"], "item": r["name"],
                "source_mode": "Internal" if r["record_mode"] == "internal" else "Normal",
                "movement": stock_api.MOVEMENT_LABEL.get(r["kind"], r["kind"].replace("_", " ").capitalize()),
                "reference": r["number"] or r["note"] or "", "full_delta": None,
                "empty_delta": None, "damaged_delta": None,
                "quantity_delta": r["delta"] / 1000, "unit": r["unit"],
            })
    rows.sort(key=lambda r: r["date"] or "", reverse=True)
    return _report("Stock history", [
        ("Date / time", "date", "text"), ("Item", "item", "text"), ("Movement", "movement", "text"),
        ("Source mode", "source_mode", "text"),
        ("Reference", "reference", "text"), ("Full change", "full_delta", "number"),
        ("Empty change", "empty_delta", "number"), ("Damaged change", "damaged_delta", "number"),
        ("Other quantity change", "quantity_delta", "number"), ("Unit", "unit", "text"),
    ], rows, "The full movement history is exported, not only the rows currently loaded on screen.")


def _build_export(scope):
    db = get_db()
    parts = scope.split(":")
    if scope == "sales":
        return _rows_sales(db)
    if scope == "customers":
        return _rows_customers(db)
    if scope == "payments":
        return _rows_payments(db)
    if scope == "suppliers":
        return _rows_suppliers(db)
    if scope == "purchases":
        return _rows_purchases(db)
    if scope == "stock":
        return _rows_stock(db)
    if scope == "stock-history":
        return _rows_stock_history(db)
    if len(parts) == 2 and parts[1].isdigit():
        kind, entity_id = parts[0], int(parts[1])
        if kind == "customer":
            return _rows_customer_ledger(db, entity_id)
        if kind == "customer-cylinders":
            return _rows_customer_cylinders(db, entity_id)
        if kind == "customer-prices":
            return _rows_customer_prices(db, entity_id)
        if kind == "supplier-statement":
            return _rows_supplier_statement(db, entity_id)
        if kind == "supplier-purchases":
            return _rows_purchases(db, entity_id)
        if kind == "supplier-items":
            return _rows_supplier_items(db, entity_id)
    raise ApiError("This export is not available.", 404)


def _format_money(value):
    if value is None or value == "":
        return "—"
    return "Rs " + f"{float(value):,.2f}"


def _make_pdf(data):
    stream = BytesIO()
    page = landscape(A4)
    doc = SimpleDocTemplate(stream, pagesize=page, rightMargin=12*mm, leftMargin=12*mm,
                            topMargin=12*mm, bottomMargin=12*mm, title=data["title"])
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("ExportTitle", parent=styles["Title"], fontName="Helvetica-Bold",
                                 fontSize=17, leading=21, alignment=TA_LEFT, textColor=colors.HexColor("#172554"))
    small_style = ParagraphStyle("ExportSmall", parent=styles["Normal"], fontSize=8, leading=10,
                                 textColor=colors.HexColor("#475569"))
    cell_style = ParagraphStyle("ExportCell", parent=styles["Normal"], fontSize=7, leading=9)
    head_style = ParagraphStyle("ExportHead", parent=cell_style, textColor=colors.white, fontName="Helvetica-Bold")
    story = [Paragraph(escape(data["title"]), title_style),
             Paragraph("Agni Gas Agency · Generated " + datetime.now().strftime("%d %b %Y, %I:%M %p"), small_style),
             Spacer(1, 5*mm)]
    if data.get("note"):
        story.extend([Paragraph(escape(data["note"]), small_style), Spacer(1, 3*mm)])
    columns = data["columns"]
    table_rows = [[Paragraph(escape(col[0]), head_style) for col in columns]]
    for row in data["rows"]:
        cells = []
        for label, key, kind in columns:
            value = row.get(key)
            if kind == "money":
                text = _format_money(value)
            elif value is None or value == "":
                text = "—"
            elif kind == "number" and isinstance(value, (int, float)):
                text = f"{value:,.3f}".rstrip("0").rstrip(".")
            else:
                text = str(value)
            cells.append(Paragraph(escape(text), cell_style))
        table_rows.append(cells)
    widths = [ (page[0] - 24*mm) / max(1, len(columns)) ] * len(columns)
    table = Table(table_rows, colWidths=widths, repeatRows=1, hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E293B")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#CBD5E1")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(table)
    doc.build(story)
    stream.seek(0)
    return stream


def _make_xlsx(data):
    stream = BytesIO()
    book = xlsxwriter.Workbook(stream, {"in_memory": True})
    sheet = book.add_worksheet("Export")
    title_fmt = book.add_format({"bold": True, "font_size": 16, "font_color": "#172554"})
    meta_fmt = book.add_format({"font_color": "#64748B", "font_size": 9})
    head_fmt = book.add_format({"bold": True, "font_color": "white", "bg_color": "#1E293B", "border": 1})
    money_fmt = book.add_format({"num_format": '"Rs "#,##0.00'})
    number_fmt = book.add_format({"num_format": "#,##0.###"})
    sheet.merge_range(0, 0, 0, max(0, len(data["columns"]) - 1), data["title"], title_fmt)
    sheet.write(1, 0, "Agni Gas Agency · Generated " + datetime.now().strftime("%d %b %Y, %I:%M %p"), meta_fmt)
    if data.get("note"):
        sheet.merge_range(2, 0, 2, max(0, len(data["columns"]) - 1), data["note"], meta_fmt)
    header_row = 4 if data.get("note") else 3
    for col, (label, _key, _kind) in enumerate(data["columns"]):
        sheet.write(header_row, col, label, head_fmt)
    for row_no, row in enumerate(data["rows"], header_row + 1):
        for col_no, (_label, key, kind) in enumerate(data["columns"]):
            value = row.get(key)
            if value is None or value == "":
                continue
            if isinstance(value, bool):
                sheet.write_boolean(row_no, col_no, value)
            elif isinstance(value, (int, float)):
                fmt = money_fmt if kind == "money" else number_fmt if kind == "number" else None
                sheet.write_number(row_no, col_no, value, fmt)
            else:
                sheet.write_string(row_no, col_no, str(value))
    sheet.freeze_panes(header_row + 1, 0)
    sheet.autofilter(header_row, 0, header_row + max(1, len(data["rows"])), max(0, len(data["columns"]) - 1))
    for idx, (label, key, kind) in enumerate(data["columns"]):
        max_len = min(42, max(len(label), max((len(str(r.get(key) or "")) for r in data["rows"][:250]), default=0)) + 2)
        sheet.set_column(idx, idx, max(12, max_len), money_fmt if kind == "money" else number_fmt if kind == "number" else None)
    book.close()
    stream.seek(0)
    return stream


@api_bp.get("/exports/<path:scope>")
def export_tab(scope):
    fmt = (request.args.get("format") or "").lower()
    if fmt == "excel":
        fmt = "xlsx"
    if fmt not in ("pdf", "xlsx"):
        raise ApiError("Choose PDF or Excel export.", field="format")
    data = _build_export(scope)
    safe_scope = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in scope.lower())
    if fmt == "pdf":
        filename = f"agni-{safe_scope}.pdf"
        return send_file(_make_pdf(data), mimetype="application/pdf", as_attachment=True, download_name=filename)
    filename = f"agni-{safe_scope}.xlsx"
    return send_file(_make_xlsx(data), mimetype=XLSX_MIME, as_attachment=True, download_name=filename)
