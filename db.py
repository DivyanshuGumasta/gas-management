"""SQLite access. One connection per request (Flask `g`)."""
import os
import sqlite3

from flask import g

from record_modes import active_mode, scope_normal_sql

from paths import data_dir, resource_path

# Starting items, taken from the design. The client edits these in Stock & Price.
# (name, kg, sale, wholesale, purchase, security) - rupees
DEFAULT_CYLINDERS = [
    ("5 kg", 5, 1450, 1400, 1300, 2500),
    ("11.8 kg", 11.8, 3250, 3150, 2950, 5000),
    ("15 kg", 15, 4100, 4000, 3750, 6000),
    ("45.4 kg", 45.4, 12300, 12000, 11300, 15000),
]


def db_path() -> str:
    return os.environ.get("AGNI_DB") or os.path.join(data_dir(), "agni.db")


class AgniConnection(sqlite3.Connection):
    """SQLite connection which scopes read queries according to the UI mode."""
    def execute(self, sql, parameters=()):
        if active_mode() == "normal":
            sql = scope_normal_sql(sql)
        return super().execute(sql, parameters)

    def execute_unscoped(self, sql, parameters=()):
        """Read physical combined values when a normal-view projection needs them."""
        return super().execute(sql, parameters)


def connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or db_path(), timeout=10, factory=AgniConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(path: str | None = None) -> None:
    path = path or db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = connect(path)
    try:
        with open(resource_path("schema.sql"), encoding="utf-8") as f:
            conn.executescript(f.read())
        conn.execute(
            "CREATE TABLE IF NOT EXISTS supplier_empty_movements ("
            "id INTEGER PRIMARY KEY, supplier_id INTEGER NOT NULL REFERENCES suppliers(id), "
            "cylinder_type_id INTEGER NOT NULL REFERENCES cylinder_types(id), "
            "quantity_delta INTEGER NOT NULL, ref_type TEXT, ref_id INTEGER, "
            "record_mode TEXT NOT NULL DEFAULT 'normal', "
            "created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))"
        )
        # v0.6: HSN/GST setup, customer invoice details and permanent invoice snapshots.
        migrations = {
            "cylinder_types": {
                "hsn": "TEXT",
                "gst_rate_bp": "INTEGER",
            },
            "catalog_items": {
                "hsn": "TEXT",
                "gst_rate_bp": "INTEGER",
            },
            "customers": {
                "gstin": "TEXT",
                "state_code": "TEXT",
                "billing_address": "TEXT",
            },
            "purchases": {
                "supplier_invoice_number": "TEXT",
                "record_mode": "TEXT NOT NULL DEFAULT 'normal'",
            },
            # v0.8.0: preserve the actual non-refundable acquisition cost of a
            # new empty cylinder separately from its refundable supplier bond.
            "purchase_items": {
                "new_empty_cost_paise": "INTEGER NOT NULL DEFAULT 0",
            },
            "supplier_items": {
                "new_empty_cost_paise": "INTEGER NOT NULL DEFAULT 0",
                # These columns are consumed by the supplier-empty opening-ledger
                # backfill below, so they must be part of this early migration pass.
                "security_paise": "INTEGER",
                "empty_qty": "INTEGER NOT NULL DEFAULT 0",
            },
            "sales": {
                "cgst_paise": "INTEGER NOT NULL DEFAULT 0",
                "sgst_paise": "INTEGER NOT NULL DEFAULT 0",
                "igst_paise": "INTEGER NOT NULL DEFAULT 0",
                "taxable_paise": "INTEGER NOT NULL DEFAULT 0",
                "deposit_received_paise": "INTEGER NOT NULL DEFAULT 0",
                "deposit_refunded_paise": "INTEGER NOT NULL DEFAULT 0",
                "place_state_code": "TEXT",
                "reverse_charge": "INTEGER NOT NULL DEFAULT 0",
                "business_snapshot_json": "TEXT NOT NULL DEFAULT '{}'",
                "customer_snapshot_json": "TEXT NOT NULL DEFAULT 'null'",
                "cancel_reason": "TEXT",
                "signature_enabled": "INTEGER NOT NULL DEFAULT 1",
                "record_mode": "TEXT NOT NULL DEFAULT 'normal'",
            },
            "sale_lines": {
                "supplier_id": "INTEGER REFERENCES suppliers(id)",
                "retained_paise": "INTEGER NOT NULL DEFAULT 0",
                "default_gst_rate_bp": "INTEGER",
            },
            # Store the acquisition cost used for opening/stock-adjustment layers.
            # Existing rows stay NULL and are transparently costed at the current
            # saved purchase rate by the Reports FIFO reconstruction.
            "catalog_adjustments": {
                "unit_cost_paise": "INTEGER",
                "record_mode": "TEXT NOT NULL DEFAULT 'normal'",
            },
            "customer_deposit_events": {
                "supplier_id": "INTEGER REFERENCES suppliers(id)",
                "record_mode": "TEXT NOT NULL DEFAULT 'normal'",
            },
            "cylinder_deposits": {
                "sale_id": "INTEGER REFERENCES sales(id)",
                "status": "TEXT NOT NULL DEFAULT 'active'",
                "record_mode": "TEXT NOT NULL DEFAULT 'normal'",
            },
            # Global mode separation. Existing records become normal records.
            "payments": {"record_mode": "TEXT NOT NULL DEFAULT 'normal'"},
            "supplier_payments": {"record_mode": "TEXT NOT NULL DEFAULT 'normal'"},
            "stock_movements": {
                "record_mode": "TEXT NOT NULL DEFAULT 'normal'",
                "supplier_id": "INTEGER REFERENCES suppliers(id)",
            },
            "cylinder_ledger": {"record_mode": "TEXT NOT NULL DEFAULT 'normal'"},
            "catalog_stock_movements": {"record_mode": "TEXT NOT NULL DEFAULT 'normal'"},
            "catalog_sale_movements": {"record_mode": "TEXT NOT NULL DEFAULT 'normal'"},
            "stock_lots": {"record_mode": "TEXT NOT NULL DEFAULT 'normal'"},
            "lot_consumptions": {"record_mode": "TEXT NOT NULL DEFAULT 'normal'"},
            "damaged_cylinder_dispatches": {"record_mode": "TEXT NOT NULL DEFAULT 'normal'"},
            "damaged_cylinder_dispatch_items": {"record_mode": "TEXT NOT NULL DEFAULT 'normal'"},
            "supplier_empty_movements": {"record_mode": "TEXT NOT NULL DEFAULT 'normal'"},
        }
        for table, columns in migrations.items():
            existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for column, definition in columns.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

        # An earlier build may already have created this ledger without record_mode.
        # Create its index only after the migration above guarantees that column.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_supplier_empty_mode "
            "ON supplier_empty_movements(supplier_id,cylinder_type_id,record_mode)"
        )

        # v0.4.4 supplier fields must exist before any backfill reads them.
        # Keep this before supplier_empty_ledger_v1: old databases can have the
        # original three-column supplier_items table from schema.sql.
        conn.execute(
            "UPDATE supplier_items SET security_paise=(SELECT security_paise FROM cylinder_types "
            "WHERE id=supplier_items.cylinder_type_id) WHERE security_paise IS NULL"
        )

        # Preserve existing supplier empty-cylinder balances as normal-mode opening entries.
        if not conn.execute("SELECT 1 FROM settings WHERE key='supplier_empty_ledger_v1'").fetchone():
            conn.execute(
                "INSERT INTO supplier_empty_movements(supplier_id,cylinder_type_id,quantity_delta,ref_type,record_mode) "
                "SELECT supplier_id,cylinder_type_id,empty_qty,'opening','normal' FROM supplier_items WHERE empty_qty<>0"
            )
            conn.execute("INSERT INTO settings(key,value) VALUES('supplier_empty_ledger_v1','1')")

        # v0.3.7: brand-new full cylinders are stored separately from refills.
        cols = [r[1] for r in conn.execute("PRAGMA table_info(purchase_items)")]
        if "new_full_qty" not in cols:
            conn.execute("ALTER TABLE purchase_items ADD COLUMN new_full_qty INTEGER NOT NULL DEFAULT 0")
        if conn.execute("SELECT COUNT(*) FROM cylinder_types").fetchone()[0] == 0:
            for i, (name, kg, sale, whole, buy, sec) in enumerate(DEFAULT_CYLINDERS):
                conn.execute(
                    "INSERT INTO cylinder_types (name, kg, sale_price_paise, wholesale_price_paise,"
                    " purchase_price_paise, security_paise, sort_order) VALUES (?,?,?,?,?,?,?)",
                    (name, kg, sale * 100, whole * 100, buy * 100, sec * 100, i),
                )
        # v0.4.2: ordinary items get a wholesale price.
        if "wholesale_price_paise" not in [r[1] for r in conn.execute("PRAGMA table_info(catalog_items)")]:
            conn.execute("ALTER TABLE catalog_items ADD COLUMN wholesale_price_paise INTEGER NOT NULL DEFAULT 0")
        # v0.4: first start with stock lots - existing full stock becomes an "opening stock" lot.
        # This is a physical migration check, not a mode-filtered screen query.
        # Internal-only lots must prevent a duplicate normal opening lot on restart.
        lot_count = conn.execute_unscoped("SELECT COUNT(*) FROM stock_lots").fetchone()[0]
        if lot_count == 0:
            import lots
            lots.create_opening_lots(conn)

        # v0.4.4 stock-lot supplier association. Supplier-item columns were
        # migrated earlier because the empty-cylinder ledger backfill depends on them.
        if "supplier_id" not in [r[1] for r in conn.execute("PRAGMA table_info(stock_lots)")]:
            conn.execute("ALTER TABLE stock_lots ADD COLUMN supplier_id INTEGER REFERENCES suppliers(id)")
        conn.execute("UPDATE stock_lots SET supplier_id=(SELECT supplier_id FROM purchases WHERE id=stock_lots.purchase_id) "
                     "WHERE supplier_id IS NULL AND purchase_id IS NOT NULL")
        if "received_in" not in [r[1] for r in conn.execute("PRAGMA table_info(cylinder_deposits)")]:
            conn.execute("ALTER TABLE cylinder_deposits ADD COLUMN received_in TEXT")

        # v0.4.3: deposits already paid on earlier purchases go into the deposit history (only when it is empty).
        if conn.execute("SELECT COUNT(*) FROM cylinder_deposits").fetchone()[0] == 0:
            conn.execute(
                "INSERT INTO cylinder_deposits (cylinder_type_id, supplier_id, kind, qty, amount_paise, purchase_id, note) "
                "SELECT i.cylinder_type_id, p.supplier_id, 'paid', i.new_full_qty + i.new_empty_qty, "
                "(i.new_full_qty + i.new_empty_qty) * i.security_rate_paise, p.id, 'Purchase ' || p.number "
                "FROM purchase_items i JOIN purchases p ON p.id = i.purchase_id WHERE i.new_full_qty + i.new_empty_qty > 0")
        # v0.4.5: if this existing database has exactly one active supplier, make it
        # the default supplier for every active cylinder size and catalogue item once.
        if not conn.execute(
            "SELECT 1 FROM settings WHERE key='sole_supplier_auto_link_v1'"
        ).fetchone():
            sole_supplier_id = sole_active_supplier_id(conn)
            if sole_supplier_id is not None:
                link_all_stock_to_supplier(conn, sole_supplier_id)
        conn.commit()
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def next_number(db: sqlite3.Connection, name: str, prefix: str) -> str:
    """Next bill number, e.g. S-00006.

    Call inside the same transaction that saves the bill, so two saves can
    never get the same number (this is also what keeps the later multi-device
    version safe).
    """
    db.execute(
        "INSERT INTO counters (name, value) VALUES (?, 1) "
        "ON CONFLICT(name) DO UPDATE SET value = value + 1",
        (name,),
    )
    n = db.execute("SELECT value FROM counters WHERE name = ?", (name,)).fetchone()[0]
    return f"{prefix}-{n:05d}"


from contextlib import contextmanager  # noqa: E402


@contextmanager
def transaction(conn: sqlite3.Connection):
    """All-or-nothing write block: `with transaction(db): ...`"""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def sole_active_supplier_id(conn):
    """Return the only active supplier id, or None when there are zero or multiple."""
    rows = conn.execute(
        "SELECT id FROM suppliers WHERE active=1 ORDER BY id LIMIT 2"
    ).fetchall()
    return rows[0]["id"] if len(rows) == 1 else None


def link_all_stock_to_supplier(conn, supplier_id):
    """Link every active cylinder size and ordinary item to this supplier without overwriting existing rates."""
    conn.execute(
        "INSERT OR IGNORE INTO supplier_items "
        "(supplier_id,cylinder_type_id,purchase_price_paise,security_paise,empty_qty) "
        "SELECT ?,id,purchase_price_paise,security_paise,0 FROM cylinder_types WHERE active=1",
        (supplier_id,),
    )

    # An existing inactive catalogue association is reactivated, but its saved supplier rate is preserved.
    items = conn.execute(
        "SELECT id,purchase_price_paise FROM catalog_items WHERE active=1"
    ).fetchall()
    for item in items:
        conn.execute(
            "INSERT INTO supplier_catalog_items "
            "(supplier_id,item_id,purchase_price_paise,active) VALUES(?,?,?,1) "
            "ON CONFLICT(supplier_id,item_id) DO UPDATE SET active=1",
            (supplier_id, item["id"], item["purchase_price_paise"]),
        )

    # One-time marker prevents a manually removed link being recreated on every app launch.
    conn.execute(
        "INSERT INTO settings(key,value) VALUES('sole_supplier_auto_link_v1',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(supplier_id),),
    )


def link_new_cylinder_to_sole_supplier(conn, cylinder_type_id):
    """Link a newly created/reactivated cylinder size only when there is exactly one active supplier."""
    supplier_id = sole_active_supplier_id(conn)
    if supplier_id is None:
        return
    cylinder = conn.execute(
        "SELECT purchase_price_paise,security_paise FROM cylinder_types WHERE id=? AND active=1",
        (cylinder_type_id,),
    ).fetchone()
    if not cylinder:
        return
    conn.execute(
        "INSERT INTO supplier_items "
        "(supplier_id,cylinder_type_id,purchase_price_paise,security_paise,empty_qty) VALUES(?,?,?,?,0) "
        "ON CONFLICT(supplier_id,cylinder_type_id) DO UPDATE SET "
        "purchase_price_paise=excluded.purchase_price_paise,security_paise=excluded.security_paise",
        (supplier_id, cylinder_type_id, cylinder["purchase_price_paise"], cylinder["security_paise"]),
    )


def link_new_item_to_sole_supplier(conn, item_id):
    """Link a newly created/reactivated ordinary item only when there is exactly one active supplier."""
    supplier_id = sole_active_supplier_id(conn)
    if supplier_id is None:
        return
    item = conn.execute(
        "SELECT purchase_price_paise FROM catalog_items WHERE id=? AND active=1",
        (item_id,),
    ).fetchone()
    if not item:
        return
    conn.execute(
        "INSERT INTO supplier_catalog_items "
        "(supplier_id,item_id,purchase_price_paise,active) VALUES(?,?,?,1) "
        "ON CONFLICT(supplier_id,item_id) DO UPDATE SET "
        "purchase_price_paise=excluded.purchase_price_paise,active=1",
        (supplier_id, item_id, item["purchase_price_paise"]),
    )
