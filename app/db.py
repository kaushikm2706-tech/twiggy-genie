"""SQLite storage for everything that changes (users, tokens, carts, confirmations, orders).
One file, no server to run, easy to reason about. Tokens are stored only as SHA-256 hashes."""
from __future__ import annotations

import sqlite3
import threading

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id TEXT PRIMARY KEY, email TEXT UNIQUE, pw_hash TEXT, name TEXT,
  diet TEXT NOT NULL, allergens TEXT NOT NULL DEFAULT '[]', city TEXT NOT NULL,
  budget INTEGER, address_text TEXT, lat REAL, lng REAL,
  is_eval INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tokens(
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
  kind TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL);
CREATE TABLE IF NOT EXISTS cart_items(
  user_id TEXT NOT NULL REFERENCES users(id), dish_id TEXT NOT NULL, restaurant_id TEXT NOT NULL,
  qty INTEGER NOT NULL, eaters TEXT, PRIMARY KEY(user_id, dish_id));
CREATE TABLE IF NOT EXISTS confirmations(
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), cart_hash TEXT NOT NULL,
  restaurant_id TEXT NOT NULL, total INTEGER NOT NULL, snapshot TEXT NOT NULL,
  reasons TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS orders(
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), restaurant_id TEXT NOT NULL,
  items TEXT NOT NULL, subtotal INTEGER NOT NULL, delivery_fee INTEGER NOT NULL, total INTEGER NOT NULL,
  prep_minutes INTEGER NOT NULL, travel_minutes INTEGER NOT NULL, eta_minutes INTEGER NOT NULL,
  placed_at REAL NOT NULL, cancelled_at REAL, confirmation_id TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS security_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, ts REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), state TEXT NOT NULL,
  messages TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS groups(
  code TEXT PRIMARY KEY, host_id TEXT NOT NULL REFERENCES users(id), restaurant_id TEXT NOT NULL,
  status TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS group_picks(
  code TEXT NOT NULL REFERENCES groups(code), guest TEXT NOT NULL, diet TEXT NOT NULL, allergens TEXT NOT NULL,
  dish_id TEXT NOT NULL, qty INTEGER NOT NULL, PRIMARY KEY(code, guest, dish_id));
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, placed_at);
CREATE INDEX IF NOT EXISTS idx_events_user ON security_events(user_id, ts);
"""


class Database:
    """A tiny wrapper: one connection guarded by a lock (our traffic is small and every
    query is a few milliseconds). `transaction()` makes multi-step changes all-or-nothing."""

    def __init__(self, path: str) -> None:
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.lock = threading.RLock()

    def one(self, sql: str, args: tuple = ()):
        with self.lock:
            return self.conn.execute(sql, args).fetchone()

    def all(self, sql: str, args: tuple = ()):
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def run(self, sql: str, args: tuple = ()):
        with self.lock:
            return self.conn.execute(sql, args)

    def transaction(self):
        return _Tx(self)


class _Tx:
    def __init__(self, db: Database) -> None:
        self.db = db

    def __enter__(self):
        self.db.lock.acquire()
        self.db.conn.execute("BEGIN IMMEDIATE")
        return self.db

    def __exit__(self, exc_type, exc, tb):
        try:
            self.db.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.db.lock.release()
        return False


_db: Database | None = None


def get_db() -> Database:
    global _db
    if _db is None:
        _db = Database(config.DB_PATH)
    return _db


def reset_db_for_tests(path: str) -> Database:
    """Tests call this to get a clean database."""
    global _db
    _db = Database(path)
    return _db
