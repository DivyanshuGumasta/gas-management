"""Global normal/internal record view for Agni Gas.

Normal view scopes transaction and ledger SELECTs to record_mode='normal'.
Internal view deliberately shows the complete combined ledger. Writes are
never rewritten; each API writer tags its records using active_mode().
"""
import re

TABLES = (
    "sales", "purchases", "payments", "supplier_payments", "stock_movements",
    "cylinder_ledger", "catalog_stock_movements", "catalog_sale_movements",
    "catalog_adjustments", "cylinder_deposits", "customer_deposit_events",
    "lot_consumptions", "stock_lots", "damaged_cylinder_dispatches",
    "damaged_cylinder_dispatch_items", "supplier_empty_movements",
)
_KEYWORDS = {
    "WHERE", "ON", "ORDER", "GROUP", "LIMIT", "OFFSET", "HAVING", "UNION",
    "LEFT", "RIGHT", "INNER", "OUTER", "CROSS", "FULL", "JOIN", "SET",
    "RETURNING", "INDEXED", "NOT", "WINDOW", "EXCEPT", "INTERSECT",
}
_TABLE_ALT = "|".join(re.escape(x) for x in sorted(TABLES, key=len, reverse=True))
_FROM_JOIN = re.compile(
    rf"\b(FROM|JOIN)\s+({_TABLE_ALT})\b(?:\s+(?:AS\s+)?(?!({'|'.join(_KEYWORDS)})\b)([A-Za-z_][A-Za-z0-9_]*))?",
    re.IGNORECASE,
)


def scope_normal_sql(sql: str) -> str:
    """Wrap each mode-aware table in a normal-only subquery for SELECT/WITH SQL."""
    if not isinstance(sql, str) or not re.match(r"^\s*(SELECT|WITH)\b", sql, re.IGNORECASE):
        return sql

    def replace(match):
        verb, table, _kw, alias = match.groups()
        alias = alias or table
        return f"{verb} (SELECT * FROM main.{table} WHERE record_mode='normal') AS {alias}"

    return _FROM_JOIN.sub(replace, sql)


def active_mode() -> str:
    """Current request's mode. Missing/invalid values safely mean normal."""
    try:
        from flask import has_request_context, request
        if not has_request_context():
            return "normal"
        value = request.headers.get("X-Agni-Mode")
        if value is None:
            value = request.args.get("view_mode")
        return "internal" if str(value or "").strip().lower() == "internal" else "normal"
    except Exception:
        return "normal"


def add_history_mode_filter(where, params, alias, query_args=None):
    """In Internal view, optionally filter a history list to one source mode."""
    if active_mode() != "internal":
        return
    if query_args is None:
        try:
            from flask import request
            query_args = request.args
        except Exception:
            query_args = {}
    value = query_args.get("record_mode") if query_args is not None else None
    if value in ("normal", "internal"):
        where.append(f"{alias}.record_mode=?")
        params.append(value)


def current_record_mode() -> str:
    return active_mode()
