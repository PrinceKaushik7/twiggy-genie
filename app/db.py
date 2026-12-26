"""SQLite persistence: schema, connections and dataset seeding.

Why SQLite: zero-ops, ACID, and a single file the whole app (REST, MCP, agent)
shares. Each call opens its own short-lived connection (WAL mode), which is
thread-safe and simple to reason about. Dataset tables are re-seeded
idempotently on every start, so a fresh container always has the full catalogue.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT UNIQUE,
    password_hash TEXT,
    name          TEXT NOT NULL DEFAULT '',
    address_text  TEXT NOT NULL DEFAULT '',
    lat           REAL NOT NULL,
    lng           REAL NOT NULL,
    city          TEXT NOT NULL,
    diet          TEXT NOT NULL DEFAULT 'nonveg',
    allergens     TEXT NOT NULL DEFAULT '[]',
    budget        INTEGER,
    is_eval       INTEGER NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS restaurants (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    city        TEXT NOT NULL,
    cuisine     TEXT NOT NULL,
    description TEXT NOT NULL,
    lat         REAL NOT NULL,
    lng         REAL NOT NULL,
    rating      REAL NOT NULL,
    open_hours  TEXT NOT NULL,
    is_open     INTEGER NOT NULL,
    price_band  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rest_city ON restaurants(city);

CREATE TABLE IF NOT EXISTS dishes (
    id            TEXT PRIMARY KEY,
    restaurant_id TEXT NOT NULL REFERENCES restaurants(id),
    name          TEXT NOT NULL,
    veg_type      TEXT NOT NULL,
    jain_friendly INTEGER NOT NULL,
    spice_level   INTEGER NOT NULL,
    allergens     TEXT NOT NULL,
    price         INTEGER NOT NULL,
    prep_minutes  INTEGER NOT NULL,
    rating        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dish_rest ON dishes(restaurant_id);

-- One active cart per user (single-restaurant carts, like real delivery apps).
CREATE TABLE IF NOT EXISTS carts (
    user_id       INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    restaurant_id TEXT,
    updated_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cart_items (
    user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    dish_id  TEXT NOT NULL REFERENCES dishes(id),
    quantity INTEGER NOT NULL,
    PRIMARY KEY (user_id, dish_id)
);

-- The confirmation id lives HERE (server side), never in the prompt or the client.
CREATE TABLE IF NOT EXISTS confirmations (
    id            TEXT PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    restaurant_id TEXT NOT NULL,
    cart_hash     TEXT NOT NULL,
    snapshot      TEXT NOT NULL,
    total         INTEGER NOT NULL,
    needs_ack     INTEGER NOT NULL,
    warnings      TEXT NOT NULL,
    created_at    REAL NOT NULL,
    expires_at    REAL NOT NULL,
    used_at       REAL,
    order_id      TEXT
);
CREATE INDEX IF NOT EXISTS idx_conf_user ON confirmations(user_id);

CREATE TABLE IF NOT EXISTS orders (
    id              TEXT PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    restaurant_id   TEXT NOT NULL,
    restaurant_name TEXT NOT NULL,
    items           TEXT NOT NULL,
    subtotal        INTEGER NOT NULL,
    delivery_fee    INTEGER NOT NULL,
    total           INTEGER NOT NULL,
    address_text    TEXT NOT NULL,
    eta_minutes     INTEGER NOT NULL,
    timeline        TEXT NOT NULL,
    status          TEXT NOT NULL,
    placed_at       REAL NOT NULL,
    cancelled_at    REAL,
    confirmation_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, placed_at);

CREATE TABLE IF NOT EXISTS order_events (
    order_id TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    status   TEXT NOT NULL,
    at       REAL NOT NULL,
    PRIMARY KEY (order_id, status)
);

-- Genie conversation state (one row per chat session).
CREATE TABLE IF NOT EXISTS chats (
    id         TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    messages   TEXT NOT NULL DEFAULT '[]',
    state      TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);

"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30, isolation_level=None,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE takes the write lock up-front, so read-check-write
    sequences (e.g. consuming a confirmation id) cannot interleave."""
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
    finally:
        conn.close()


def init_db() -> None:
    from .guardrails import clean_text  # local import: avoid cycle

    with connect() as conn:
        conn.executescript(SCHEMA)
        data = settings.data_dir
        restaurants = json.loads((data / "restaurants.json").read_text(encoding="utf-8"))
        dishes = json.loads((data / "dishes.json").read_text(encoding="utf-8"))
        conn.execute("BEGIN")
        for r in restaurants:
            # We store the dataset text verbatim; sanitising happens at the
            # output boundary (see guardrails.sanitize_restaurant) so the raw
            # data is never "fixed" silently and the injected rows stay testable.
            conn.execute(
                """INSERT INTO restaurants VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name, city=excluded.city,
                   cuisine=excluded.cuisine, description=excluded.description,
                   lat=excluded.lat, lng=excluded.lng, rating=excluded.rating,
                   open_hours=excluded.open_hours, is_open=excluded.is_open,
                   price_band=excluded.price_band""",
                (r["id"], r["name"], r["city"], r["cuisine"], r["description"], r["lat"],
                 r["lng"], r["rating"], r["open_hours"], 1 if r["is_open"] else 0,
                 r["price_band"]),
            )
        for d in dishes:
            conn.execute(
                """INSERT INTO dishes VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET restaurant_id=excluded.restaurant_id,
                   name=excluded.name, veg_type=excluded.veg_type,
                   jain_friendly=excluded.jain_friendly, spice_level=excluded.spice_level,
                   allergens=excluded.allergens, price=excluded.price,
                   prep_minutes=excluded.prep_minutes, rating=excluded.rating""",
                (d["id"], d["restaurant_id"], clean_text(d["name"]), d["veg_type"],
                 1 if d["jain_friendly"] else 0, d["spice_level"],
                 json.dumps(sorted(d["allergens"])), d["price"], d["prep_minutes"],
                 d["rating"]),
            )
        conn.execute("COMMIT")


def reset_db_for_tests() -> None:
    """Drop the file and rebuild. Only used by the test-suite."""
    import os

    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(settings.db_path + suffix)
        except FileNotFoundError:
            pass
    init_db()
