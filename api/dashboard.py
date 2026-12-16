"""GET /api/dashboard - everything the Home screen shows, in one call.

Money is returned as rupee strings ("4100.00"); see money.py.
The JSON shape is the contract static/js/dashboard.js depends on.
"""
from datetime import date, datetime, timedelta

from flask import jsonify

from db import get_db
from money import to_rupees

from . import api_bp
from .receipt_allocation import customer_allocation_map
from .mode_stock import visible_cylinder_rows


def _time_label(created_at: str) -> str:
    try:
        return datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S").strftime("%I:%M %p")
    except (TypeError, ValueError):
        return ""


@api_bp.get("/dashboard")
def dashboard():
    db = get_db()
    today = date.today()
    t = today.isoformat()

    # --- today's numbers (cancelled bills never count) ---
    s = db.execute(
        """
        SELECT COALESCE(SUM(CASE
                   WHEN COALESCE(taxable_paise,0)=0 AND NOT EXISTS(
                       SELECT 1 FROM sale_lines l WHERE l.sale_id=sales.id
                   ) THEN total_paise
                   ELSE COALESCE(taxable_paise,0)+COALESCE(gst_paise,0)
               END), 0) AS sales,
               COALESCE(SUM(paid_paise), 0) AS paid
        FROM sales WHERE sale_date = ? AND status = 'active'
        """,
        (t,),
    ).fetchone()
    received = db.execute(
        "SELECT COALESCE(SUM(amount_paise), 0) FROM payments WHERE payment_date = ? AND status = 'active'",
        (t,),
    ).fetchone()[0]

    # Match the Sales register: later receipts and customer advances are
    # allocated FIFO, rather than treating the original invoice payment as
    # the invoice's permanent paid amount.
    allocation_cache = {}

    def invoice_due(row):
        total = int(row["total_paise"] or 0)
        paid_at_sale = int(row["paid_paise"] or 0)
        customer_id = row["customer_id"]

        # Walk-in invoices have no customer receipt ledger.
        if customer_id is None:
            return max(0, total - paid_at_sale)

        customer_id = int(customer_id)
        if customer_id not in allocation_cache:
            allocation_cache[customer_id] = customer_allocation_map(db, customer_id)

        allocation = allocation_cache[customer_id].get(int(row["id"]))
        if allocation is None:
            return max(0, total - paid_at_sale)
        return int(allocation["due_paise"])

    today_due_paise = 0
    today_due_customers = set()
    today_sales = db.execute(
        "SELECT id, customer_id, total_paise, paid_paise FROM sales "
        "WHERE sale_date = ? AND status = 'active'",
        (t,),
    ).fetchall()
    for row in today_sales:
        due = invoice_due(row)
        today_due_paise += due
        if due > 0 and row["customer_id"] is not None:
            today_due_customers.add(int(row["customer_id"]))


    # --- stock cards ---
    cylinder_rows = visible_cylinder_rows(db)
    st = {
        "full": sum(int(row.get("full_qty") or 0) for row in cylinder_rows),
        "empty": sum(int(row.get("empty_qty") or 0) for row in cylinder_rows),
        "with_customers": sum(int(row.get("with_customers_qty") or 0) for row in cylinder_rows),
    }
    customer_count = db.execute("SELECT COUNT(*) FROM customers WHERE active = 1").fetchone()[0]

    # --- last 7 days (today is the last bar) ---
    start = (today - timedelta(days=6)).isoformat()
    per_day = {
        r["sale_date"]: r["total"]
        for r in db.execute(
            "SELECT sale_date, SUM(CASE "
            "WHEN COALESCE(taxable_paise,0)=0 AND NOT EXISTS("
            "SELECT 1 FROM sale_lines l WHERE l.sale_id=sales.id) THEN total_paise "
            "ELSE COALESCE(taxable_paise,0)+COALESCE(gst_paise,0) END) AS total FROM sales "
            "WHERE sale_date BETWEEN ? AND ? AND status = 'active' GROUP BY sale_date",
            (start, t),
        )
    }
    last7, week_total = [], 0
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        total = per_day.get(d.isoformat(), 0)
        week_total += total
        last7.append({"date": d.isoformat(), "label": d.strftime("%d %b"), "total": to_rupees(total)})

    # --- recent sales ---
    recent = []
    rows = db.execute(
        """
        SELECT s.id, s.customer_id, s.number, s.record_mode, s.created_at, s.total_paise, s.paid_paise, c.name AS customer
        FROM sales s LEFT JOIN customers c ON c.id = s.customer_id
        WHERE s.status = 'active'
        ORDER BY s.created_at DESC, s.id DESC LIMIT 4
        """
    ).fetchall()
    for r in rows:
        items = db.execute(
            "SELECT si.qty_out, ct.name FROM sale_items si "
            "JOIN cylinder_types ct ON ct.id = si.cylinder_type_id "
            "WHERE si.sale_id = ? AND si.qty_out > 0 ORDER BY si.id",
            (r["id"],),
        ).fetchall()
        recent.append(
            {
                "id": r["id"],
                "number": r["number"],
                "record_mode": r["record_mode"],
                "customer": r["customer"] or "Walk-in customer",
                "walk_in": r["customer"] is None,
                "time": _time_label(r["created_at"]),
                "items": ", ".join(f"{i['qty_out']} x {i['name']}" for i in items),
                "amount": to_rupees(r["total_paise"]),
                "status": "paid" if invoice_due(r) == 0 else "pending",
            }
        )

    return jsonify(
        {
            "today": {
                "sales": to_rupees(s["sales"]),
                "payments": to_rupees(s["paid"] + received),
                "udhaar_amount": to_rupees(today_due_paise),
                "udhaar_customers": len(today_due_customers),
            },
            "stock": {
                "full": st["full"],
                "empty": st["empty"],
                "with_customers": st["with_customers"],
                "total_customers": customer_count,
            },
            "last7": last7,
            "last7_total": to_rupees(week_total),
            "recent": recent,
        }
    )
