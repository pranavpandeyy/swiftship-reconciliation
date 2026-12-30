"""SQLite database schema, connection management, and safe bootstrap helpers."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from src.config import DB_PATH

SCHEMA_SQL = """
PRAGMA foreign_keys = OFF;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS ingest_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_system TEXT NOT NULL,
    batch_name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    total_rows INTEGER NOT NULL DEFAULT 0,
    inserted_rows INTEGER NOT NULL DEFAULT 0,
    duplicate_rows INTEGER NOT NULL DEFAULT 0,
    quarantined_rows INTEGER NOT NULL DEFAULT 0,
    schema_notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS erp_orders (
    order_id TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL,
    customer_tier TEXT NOT NULL CHECK (customer_tier IN ('Enterprise', 'Standard')),
    carrier TEXT NOT NULL,
    order_value_usd REAL NOT NULL,
    contracted_rate_usd REAL NOT NULL,
    original_currency TEXT NOT NULL,
    original_order_value REAL NOT NULL,
    order_date TEXT NOT NULL,
    promised_date TEXT NOT NULL,
    order_status TEXT NOT NULL,
    source_batch TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tracking_events (
    event_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    carrier TEXT NOT NULL,
    status TEXT NOT NULL,
    event_timestamp TEXT NOT NULL,
    webhook_received_at TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    source_batch TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tracking_order_ts
    ON tracking_events(order_id, event_timestamp);

CREATE TABLE IF NOT EXISTS invoices (
    invoice_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    carrier TEXT NOT NULL,
    invoice_date TEXT NOT NULL,
    original_amount REAL NOT NULL,
    original_currency TEXT NOT NULL,
    fx_rate_to_usd REAL NOT NULL,
    amount_usd REAL NOT NULL,
    invoice_type TEXT NOT NULL DEFAULT 'CarrierCharge',
    source_batch TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_invoices_order
    ON invoices(order_id);

CREATE TABLE IF NOT EXISTS quarantine_records (
    quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT,
    record_fingerprint TEXT NOT NULL UNIQUE,
    source_system TEXT NOT NULL CHECK (source_system IN ('erp_orders', 'tracking_events', 'invoices')),
    source_batch TEXT NOT NULL,
    raw_record_json TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    reason_detail TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'REPLAYED')),
    replayed_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exceptions (
    exception_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    exception_type TEXT NOT NULL CHECK (
        exception_type IN ('SLA_BREACH', 'BILLING_OVERCHARGE', 'STALLED_SHIPMENT', 'ORPHAN_CONFLICT')
    ),
    carrier TEXT NOT NULL,
    customer_tier TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('CRITICAL', 'HIGH', 'MEDIUM')),
    dollar_impact_usd REAL NOT NULL DEFAULT 0.0,
    exposure_note TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    detected_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exception_actions (
    action_id INTEGER PRIMARY KEY AUTOINCREMENT,
    exception_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    action_type TEXT NOT NULL CHECK (
        action_type IN ('APPROVE_DISPUTE', 'MARK_RESOLVED', 'ESCALATE', 'REPLAY_QUARANTINE', 'NOTE')
    ),
    actor TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_actions_exception
    ON exception_actions(exception_id, created_at DESC);
"""


def get_connection(db_path: Optional[Path] = None) -> sqlite3.Connection:
    target = Path(db_path) if db_path is not None else DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def init_db(db_path: Optional[Path] = None) -> Path:
    target = Path(db_path) if db_path is not None else DB_PATH
    with get_connection(target) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    return target


def reset_db(db_path: Optional[Path] = None) -> Path:
    target = Path(db_path) if db_path is not None else DB_PATH
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(target) + suffix)
        if candidate.exists():
            candidate.unlink()
    return init_db(target)
