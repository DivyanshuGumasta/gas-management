"""Apply customer-level receipts to Sales views without rewriting invoices.

Receipts are allocated FIFO by the payment/invoice transaction date. This
module is deliberately read-only: the original payment ledger and invoice
snapshot remain unchanged, and cancelled entries are naturally excluded.
"""
import re

from flask import current_app, request

from db import get_db
from money import to_rupees
from sale_receipts import allocate_customer_receipts, allocate_customer_receipts_by_mode
from record_modes import active_mode

from . import api_bp


_SALE_DETAIL_PATH = re.compile(r"^/api/sales/(\d+)$")


def customer_allocation_map(db, customer_id, as_of_date=None):
    """Build effective invoice balances for one customer, optionally as of a date."""
    customer = db.execute(
        "SELECT opening_balance_paise FROM customers WHERE id=?", (customer_id,)
    ).fetchone()
    if not customer:
        return {}
    sale_where = "customer_id=? AND status='active'"
    payment_where = "customer_id=? AND status='active'"
    sale_args, payment_args = [customer_id], [customer_id]
    if as_of_date:
        sale_where += " AND sale_date<=?"
        payment_where += " AND payment_date<=?"
        sale_args.append(as_of_date)
        payment_args.append(as_of_date)
    sales = db.execute(
        "SELECT id,sale_date,created_at,total_paise,paid_paise,status,record_mode FROM sales WHERE "
        + sale_where + " ORDER BY sale_date,created_at,id", sale_args,
    ).fetchall()
    payments = db.execute(
        "SELECT id,payment_date,created_at,amount_paise,status,record_mode FROM payments WHERE "
        + payment_where + " ORDER BY payment_date,created_at,id", payment_args,
    ).fetchall()
    opening = int(customer["opening_balance_paise"] or 0)
    if active_mode() != "internal":
        # The Normal connection scope already limits both ledgers to Normal rows.
        return allocate_customer_receipts(sales, payments, opening)

    # The combined view still keeps each mode's customer account independent:
    # Internal receipts cannot silently pay a Normal invoice (or vice versa).
    return allocate_customer_receipts_by_mode(sales, payments, opening)


def _sales_query_filters():
    where, args = [], []
    day_from, day_to = request.args.get("from"), request.args.get("to")
    q = (request.args.get("q") or "").strip()
    if day_from:
        where.append("s.sale_date>=?")
        args.append(day_from)
    if day_to:
        where.append("s.sale_date<=?")
        args.append(day_to)
    if q:
        where.append("(s.number LIKE ? OR COALESCE(c.name,'Walk-in customer') LIKE ?)")
        args.extend([f"%{q}%", f"%{q}%"])
    # The Sales history source filter must also apply to the recomputed
    # outstanding summary shown above the list.
    if active_mode() == "internal" and request.args.get("record_mode") in ("normal", "internal"):
        where.append("s.record_mode=?")
        args.append(request.args.get("record_mode"))
    return (" AND " + " AND ".join(where)) if where else "", args


@api_bp.after_request
def apply_customer_receipts_to_sales(response):
    """Refresh paid/due/status in Sales JSON from the customer receipt ledger."""
    if request.method != "GET" or response.status_code != 200:
        return response
    endpoint = request.endpoint or ""
    is_sales_list = endpoint == "api.sales_list"
    is_sale_detail = endpoint == "api.sale_get" and _SALE_DETAIL_PATH.fullmatch(request.path or "")
    if not (is_sales_list or is_sale_detail):
        return response

    payload = response.get_json(silent=True)
    if not isinstance(payload, dict):
        return response
    db = get_db()
    cache = {}

    def balances_for(customer_id):
        key = int(customer_id)
        if key not in cache:
            cache[key] = customer_allocation_map(db, key)
        return cache[key]

    if is_sales_list:
        rows = payload.get("sales")
        if not isinstance(rows, list):
            return response
        for sale in rows:
            customer_id = sale.get("customer_id")
            if customer_id is None or sale.get("status") == "cancelled":
                continue
            item = balances_for(customer_id).get(int(sale["id"]))
            if not item:
                continue
            sale["effective_paid"] = to_rupees(item["paid_paise"])
            sale["customer_credits_applied"] = to_rupees(item["credits_applied_paise"])
            sale["due"] = to_rupees(item["due_paise"])
            sale["status"] = item["status"]

        # The original aggregate covers every matching invoice, not just the
        # 500 visible rows. Recompute it with effective allocations as well.
        filter_sql, filter_args = _sales_query_filters()
        matching = db.execute(
            "SELECT s.id,s.customer_id,s.total_paise,s.paid_paise,s.status "
            "FROM sales s LEFT JOIN customers c ON c.id=s.customer_id "
            "WHERE s.status='active'" + filter_sql,
            filter_args,
        ).fetchall()
        outstanding = 0
        for row in matching:
            if row["customer_id"] is None:
                outstanding += max(0, int(row["total_paise"] or 0) - int(row["paid_paise"] or 0))
            else:
                item = balances_for(row["customer_id"]).get(int(row["id"]))
                outstanding += int(item["due_paise"] if item else
                                   max(0, int(row["total_paise"] or 0) - int(row["paid_paise"] or 0)))
        if isinstance(payload.get("summary"), dict):
            payload["summary"]["udhaar"] = to_rupees(outstanding)

    else:
        sale = db.execute(
            "SELECT id,customer_id,total_paise,paid_paise,status FROM sales WHERE id=?",
            (int(_SALE_DETAIL_PATH.fullmatch(request.path).group(1)),),
        ).fetchone()
        if not sale or sale["status"] != "active" or sale["customer_id"] is None:
            return response
        item = balances_for(sale["customer_id"]).get(int(sale["id"]))
        if item:
            payload["paid_at_sale"] = to_rupees(sale["paid_paise"])
            payload["customer_credits_applied"] = to_rupees(item["credits_applied_paise"])
            # Keep `paid` as the amount received when the invoice was saved.
            # Cancellation/refund UI still uses that immutable invoice snapshot.
            payload["effective_paid"] = to_rupees(item["paid_paise"])
            payload["due"] = to_rupees(item["due_paise"])
            payload["status"] = item["status"]

    response.set_data(current_app.json.dumps(payload))
    response.headers["Content-Length"] = str(len(response.get_data()))
    return response
