"""SQLite connection management and schema for the review application."""

from __future__ import annotations

import os
import sqlite3
from typing import Optional

from flask import current_app, g

DEFAULT_DB_PATH = os.path.join(os.getcwd(), "data", "review.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS pair (
    code       TEXT PRIMARY KEY,
    line_a     TEXT,
    line_b     TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS report (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_code  TEXT NOT NULL REFERENCES pair(code) ON DELETE CASCADE,
    report_date TEXT NOT NULL,              -- ISO YYYY-MM-DD
    side       TEXT NOT NULL CHECK (side IN ('test','control')),
    broken     INTEGER NOT NULL CHECK (broken BETWEEN 0 AND 100),
    source     TEXT NOT NULL DEFAULT 'manual',  -- manual | csv | seed
    note       TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE (pair_code, report_date, side)
);

CREATE INDEX IF NOT EXISTS idx_report_lookup
    ON report(pair_code, report_date, side);
CREATE INDEX IF NOT EXISTS idx_report_date ON report(report_date);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    action     TEXT NOT NULL,   -- seed | import | insert | update | delete | reject | clear
    pair_code  TEXT,
    report_date TEXT,
    side       TEXT,
    old_broken INTEGER,
    new_broken INTEGER,
    message    TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""


def resolve_db_path(path: Optional[str] = None) -> str:
    """Resolve the SQLite path from an explicit value or the DB_PATH env var."""
    chosen = path or os.environ.get("DB_PATH") or DEFAULT_DB_PATH
    return os.path.abspath(chosen)


def connect(db_path: str) -> sqlite3.Connection:
    """Open a SQLite connection with Row factory and foreign keys enabled."""
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: str) -> None:
    """Create tables/indexes if they do not exist."""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    """Return the request-scoped connection (Flask ``g``)."""
    if "db" not in g:
        g.db = connect(current_app.config["DB_PATH"])
    return g.db


def close_db(exc: Optional[BaseException] = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()
