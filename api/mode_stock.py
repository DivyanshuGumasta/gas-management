"""Mode-aware projections over the shared physical inventory columns."""
from record_modes import active_mode


def _raw(db, sql, params=()):
    method = getattr(db, "execute_unscoped", db.execute)
    return method(sql, params)


def visible_cylinder_row(db, row):
    result = dict(row)
    if active_mode() == "internal":
        return result
    tid = int(result["id"])
    movement = _raw(db,
        "SELECT COALESCE(SUM(full_delta),0) full_delta,COALESCE(SUM(empty_delta),0) empty_delta,"
        "COALESCE(SUM(damaged_delta),0) damaged_delta FROM stock_movements "
        "WHERE cylinder_type_id=? AND record_mode='internal'", (tid,)).fetchone()
    held = _raw(db,
        "SELECT COALESCE(SUM(delta),0) FROM cylinder_ledger WHERE cylinder_type_id=? AND record_mode='internal'",
        (tid,)).fetchone()[0]
    result["full_qty"] = int(result.get("full_qty") or 0) - int(movement["full_delta"] or 0)
    result["empty_qty"] = int(result.get("empty_qty") or 0) - int(movement["empty_delta"] or 0)
    result["damaged_qty"] = int(result.get("damaged_qty") or 0) - int(movement["damaged_delta"] or 0)
    result["with_customers_qty"] = int(result.get("with_customers_qty") or 0) - int(held or 0)
    return result


def visible_catalog_row(db, row):
    result = dict(row)
    if active_mode() == "internal":
        return result
    iid = int(result["id"])
    stock_in = _raw(db,
        "SELECT COALESCE(SUM(quantity_delta_milli),0) FROM catalog_stock_movements "
        "WHERE item_id=? AND record_mode='internal'", (iid,)).fetchone()[0]
    sales = _raw(db,
        "SELECT COALESCE(SUM(quantity_delta_milli),0) FROM catalog_sale_movements "
        "WHERE item_id=? AND record_mode='internal'", (iid,)).fetchone()[0]
    adjustments = _raw(db,
        "SELECT COALESCE(SUM(quantity_delta_milli),0) FROM catalog_adjustments "
        "WHERE item_id=? AND record_mode='internal'", (iid,)).fetchone()[0]
    result["stock_qty_milli"] = int(result.get("stock_qty_milli") or 0) - int(stock_in or 0) - int(sales or 0) - int(adjustments or 0)
    return result


def visible_supplier_empty(db, supplier_id, cylinder_type_id):
    row = db.execute(
        "SELECT COALESCE(SUM(quantity_delta),0) FROM supplier_empty_movements "
        "WHERE supplier_id=? AND cylinder_type_id=?",
        (supplier_id, cylinder_type_id),
    ).fetchone()
    return max(0, int(row[0] or 0))


def visible_cylinder_rows(db):
    return [visible_cylinder_row(db, row) for row in db.execute(
        "SELECT * FROM cylinder_types WHERE active=1 ORDER BY sort_order,id").fetchall()]


def physical_cylinder_row(db, cylinder_type_id):
    """Return the shared physical cylinder counts, regardless of the selected view."""
    row = _raw(db,
        "SELECT full_qty,empty_qty,damaged_qty,with_customers_qty FROM cylinder_types WHERE id=?",
        (int(cylinder_type_id),),
    ).fetchone()
    return dict(row) if row else None


def physical_supplier_empty(db, supplier_id, cylinder_type_id):
    """Return the actual shared supplier-empty count for operational safety checks."""
    row = _raw(db,
        "SELECT empty_qty FROM supplier_items WHERE supplier_id=? AND cylinder_type_id=?",
        (int(supplier_id), int(cylinder_type_id)),
    ).fetchone()
    return max(0, int(row[0] or 0)) if row else 0
