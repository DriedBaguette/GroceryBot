"""SQLite storage: stores, prices, coupons, shopping list and settings."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

# GROCERY_DB lets you point at a different database (e.g. a throwaway one for testing).
DB_PATH = Path(os.getenv("GROCERY_DB") or Path(__file__).resolve().parent.parent / "data" / "grocery.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS stores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    chain TEXT,
    address TEXT,
    lat REAL,
    lon REAL,
    kroger_location_id TEXT UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    delivery_available INTEGER NOT NULL DEFAULT 0,
    delivery_fee REAL NOT NULL DEFAULT 0,
    service_fee_pct REAL NOT NULL DEFAULT 0,
    price_markup_pct REAL NOT NULL DEFAULT 0,
    delivery_tip REAL NOT NULL DEFAULT 0,
    delivery_min_order REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS prices (
    store_id INTEGER NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    item TEXT NOT NULL,
    price REAL NOT NULL,
    regular_price REAL,
    product TEXT,
    product_id TEXT,
    source TEXT NOT NULL DEFAULT 'manual',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (store_id, item)
);
CREATE TABLE IF NOT EXISTS coupons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id INTEGER NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    item TEXT,
    amount REAL NOT NULL,
    min_spend REAL NOT NULL DEFAULT 0,
    description TEXT,
    expires TEXT
);
CREATE TABLE IF NOT EXISTS shopping_list (
    item TEXT PRIMARY KEY,
    qty REAL NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# Columns added after the first release; init_db adds them to databases that don't have them yet.
NEW_COLUMNS = {
    "stores": {"discount_pct": "REAL NOT NULL DEFAULT 0", "brand_discount_pct": "REAL NOT NULL DEFAULT 0",
               "brand_name": "TEXT"},
    "prices": {"discount_type": "TEXT NOT NULL DEFAULT 'normal'"},
    "coupons": {"percent": "INTEGER NOT NULL DEFAULT 0", "source": "TEXT"},
}

STORE_COLUMNS = {
    "name", "chain", "address", "lat", "lon", "kroger_location_id", "enabled",
    "delivery_available", "delivery_fee", "service_fee_pct", "price_markup_pct",
    "delivery_tip", "delivery_min_order", "discount_pct", "brand_discount_pct", "brand_name",
}


def norm_item(name: str) -> str:
    return " ".join(str(name).strip().lower().split())


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# Called after any change is committed (cloud.py uses this to upload the database).
on_write: list = []


@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
        changed = conn.total_changes > 0
    finally:
        conn.close()
    if changed:
        for fn in on_write:
            fn()


def init_db() -> None:
    with connect() as c:
        c.executescript(SCHEMA)
        for table, columns in NEW_COLUMNS.items():
            have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            for name, kind in columns.items():
                if name not in have:
                    try:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                    except sqlite3.OperationalError as e:  # another session just added it
                        if "duplicate column" not in str(e):
                            raise


# ---------- settings ----------
def get_setting(key: str, default=None):
    with connect() as c:
        row = c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_setting(key: str, value) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )


# ---------- stores ----------
def list_stores(enabled_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM stores" + (" WHERE enabled = 1" if enabled_only else "") + " ORDER BY name"
    with connect() as c:
        return [dict(r) for r in c.execute(sql)]


def add_store(**fields) -> int:
    """Add a store, or return the id of a matching one already saved."""
    fields = {k: v for k, v in fields.items() if k in STORE_COLUMNS}
    with connect() as c:
        if fields.get("kroger_location_id"):
            row = c.execute(
                "SELECT id FROM stores WHERE kroger_location_id = ?", (fields["kroger_location_id"],)
            ).fetchone()
            if row:
                return row["id"]
        if fields.get("lat") is not None:
            row = c.execute(
                "SELECT id FROM stores WHERE name = ? AND abs(lat - ?) < 0.0005 AND abs(lon - ?) < 0.0005",
                (fields["name"], fields["lat"], fields["lon"]),
            ).fetchone()
            if row:
                return row["id"]
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = c.execute(f"INSERT INTO stores({cols}) VALUES({marks})", tuple(fields.values()))
        # Discounts are chain-wide, so a new store starts with the ones set for its chain.
        c.execute("UPDATE stores SET (discount_pct, brand_discount_pct, brand_name) = "
                  "(SELECT discount_pct, brand_discount_pct, brand_name FROM stores WHERE id <> ? "
                  "AND lower(trim(chain)) = lower(trim(?)) ORDER BY discount_pct DESC LIMIT 1) "
                  "WHERE id = ? AND EXISTS (SELECT 1 FROM stores WHERE id <> ? AND lower(trim(chain)) = lower(trim(?)))",
                  (cur.lastrowid, fields.get("chain"), cur.lastrowid, cur.lastrowid, fields.get("chain")))
        return cur.lastrowid


def update_store(store_id: int, **fields) -> None:
    fields = {k: v for k, v in fields.items() if k in STORE_COLUMNS}
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE stores SET {sets} WHERE id = ?", (*fields.values(), store_id))


def delete_store(store_id: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM stores WHERE id = ?", (store_id,))


# ---------- shopping list ----------
def get_shopping_list() -> list[dict]:
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT item, qty FROM shopping_list ORDER BY item")]


def save_shopping_list(rows: list[dict]) -> None:
    merged: dict[str, float] = {}
    for r in rows:
        item = norm_item(r.get("item") or "")
        if not item:
            continue
        qty = r.get("qty")
        try:
            qty = float(qty)
        except (TypeError, ValueError):
            qty = 1.0
        if qty != qty:  # NaN
            qty = 1.0
        merged[item] = merged.get(item, 0) + qty
    with connect() as c:
        c.execute("DELETE FROM shopping_list")
        c.executemany("INSERT INTO shopping_list(item, qty) VALUES(?, ?)", merged.items())


# ---------- prices ----------
def get_prices() -> list[dict]:
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM prices")]


def upsert_price(store_id: int, item: str, price: float, *, regular_price=None, product=None,
                 product_id=None, source: str = "manual") -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO prices(store_id, item, price, regular_price, product, product_id, source, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(store_id, item) DO UPDATE SET price = excluded.price, "
            "regular_price = excluded.regular_price, product = excluded.product, "
            "product_id = excluded.product_id, source = excluded.source, updated_at = excluded.updated_at",
            (store_id, norm_item(item), float(price), regular_price, product, product_id, source, _now()),
        )


def delete_price(store_id: int, item: str) -> None:
    with connect() as c:
        c.execute("DELETE FROM prices WHERE store_id = ? AND item = ?", (store_id, norm_item(item)))


def set_discount_types(store_id: int, types: dict[str, str]) -> None:
    """Which discount each item gets at a store: 'normal', 'brand' or 'none'."""
    with connect() as c:
        c.executemany("UPDATE prices SET discount_type = ? WHERE store_id = ? AND item = ?",
                      [(t, store_id, norm_item(item)) for item, t in types.items()])


# ---------- coupons ----------
def list_coupons() -> list[dict]:
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM coupons ORDER BY store_id")]


_COUPON_FIELDS = ("item", "amount", "percent", "min_spend", "description", "expires")
_INSERT_COUPON = ("INSERT INTO coupons(store_id, item, amount, percent, min_spend, description, expires, source) "
                  "VALUES(?, ?, ?, ?, ?, ?, ?, ?)")


def _coupon_values(r: dict) -> tuple:
    return (norm_item(r["item"]) if r.get("item") else None, float(r["amount"]), int(bool(r.get("percent"))),
            float(r.get("min_spend") or 0), r.get("description") or None, r.get("expires") or None)


def save_store_coupons(store_id: int, rows: list[dict]) -> None:
    """Replace one store's coupons. Other stores' coupons aren't touched."""
    with connect() as c:
        c.execute("DELETE FROM coupons WHERE store_id = ?", (store_id,))
        c.executemany(_INSERT_COUPON, [(store_id, *_coupon_values(r), r.get("source")) for r in rows])


def add_coupons(store_ids: list[int], rows: list[dict]) -> int:
    """Add coupons to each store, skipping ones it already has. Returns how many were added."""
    added = 0
    with connect() as c:
        for sid in store_ids:
            have = {tuple(r) for r in c.execute(
                f"SELECT {', '.join(_COUPON_FIELDS)} FROM coupons WHERE store_id = ?", (sid,))}
            for r in rows:
                values = _coupon_values(r)
                if values not in have:
                    have.add(values)
                    c.execute(_INSERT_COUPON, (sid, *values, r.get("source")))
                    added += 1
    return added


def delete_coupons(ids: list[int]) -> None:
    with connect() as c:
        c.executemany("DELETE FROM coupons WHERE id = ?", [(i,) for i in ids])
