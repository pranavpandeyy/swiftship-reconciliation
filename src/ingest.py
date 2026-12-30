"""Idempotent ingestion, quarantine-don't-drop, UI replay, and dirty-feed simulator."""

from __future__ import annotations

import csv
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from src.config import AS_OF_TIME, DB_PATH, SEED_DIR
from src.db import get_connection, init_db
from src.parsers import (
    ParseError,
    canonicalize_row,
    parse_carrier,
    parse_iso_datetime,
    parse_money,
    parse_order_status,
    parse_tier,
    parse_tracking_status,
    resolve_erp_columns,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fingerprint(source_system: str, raw_record: Dict) -> str:
    canonical = json.dumps(raw_record, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(f"{source_system}|{canonical}".encode("utf-8")).hexdigest()[:24]


def _quarantine(
    conn,
    source_system: str,
    source_batch: str,
    raw_record: Dict,
    reason_code: str,
    reason_detail: str,
) -> bool:
    """Insert unreadable record into quarantine_records idempotently. Returns True if newly added."""
    fp = _fingerprint(source_system, raw_record)
    raw_json = json.dumps(raw_record, ensure_ascii=False, default=str)
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO quarantine_records
            (record_fingerprint, source_system, source_batch, raw_record_json, reason_code, reason_detail, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?)
        """,
        (fp, source_system, source_batch, raw_json, reason_code, reason_detail, _now_iso()),
    )
    return cur.rowcount == 1


def _validate_and_parse_erp(row: Dict) -> Dict:
    order_id = str(row.get("order_id") or "").strip().upper()
    if not order_id:
        raise ParseError("MISSING_ORDER_ID", "ERP row is missing order_id.")

    customer_name = str(row.get("customer_name") or "").strip()
    if not customer_name:
        raise ParseError("MISSING_CUSTOMER", f"Order {order_id} is missing customer_name.")

    customer_tier = parse_tier(row.get("customer_tier"))
    carrier = parse_carrier(row.get("carrier"), allow_empty=False)

    explicit_curr = row.get("currency")
    orig_val, curr, _, val_usd = parse_money(
        row.get("order_value"),
        explicit_currency=explicit_curr,
        field_name="order_value",
    )
    _, _, _, rate_usd = parse_money(
        row.get("contracted_rate"),
        explicit_currency=row.get("rate_currency"),
        field_name="contracted_rate",
    )

    order_date = parse_iso_datetime(row.get("order_date"), "order_date", end_of_day_if_date_only=False)
    promised_date = parse_iso_datetime(row.get("promised_date"), "promised_date", end_of_day_if_date_only=True)
    order_status = parse_order_status(row.get("order_status"))

    return {
        "order_id": order_id,
        "customer_name": customer_name,
        "customer_tier": customer_tier,
        "carrier": carrier,
        "order_value_usd": val_usd,
        "contracted_rate_usd": rate_usd,
        "original_currency": curr,
        "original_order_value": orig_val,
        "order_date": order_date,
        "promised_date": promised_date,
        "order_status": order_status,
    }


def _validate_and_parse_tracking(row: Dict) -> Dict:
    event_id = str(row.get("event_id") or "").strip().upper()
    if not event_id:
        raise ParseError("MISSING_EVENT_ID", "Tracking webhook is missing event_id.")

    order_id = str(row.get("order_id") or "").strip().upper()
    if not order_id:
        raise ParseError("MISSING_ORDER_ID", f"Tracking event {event_id} is missing order_id.")

    carrier = parse_carrier(row.get("carrier"), allow_empty=True)
    status = parse_tracking_status(row.get("status"))
    event_ts = parse_iso_datetime(row.get("event_timestamp"), "event_timestamp")
    received_ts = parse_iso_datetime(
        row.get("webhook_received_at") or event_ts,
        "webhook_received_at",
    )

    return {
        "event_id": event_id,
        "order_id": order_id,
        "carrier": carrier,
        "status": status,
        "event_timestamp": event_ts,
        "webhook_received_at": received_ts,
        "location": str(row.get("location") or "").strip(),
        "notes": str(row.get("notes") or "").strip(),
    }


def _validate_and_parse_invoice(row: Dict) -> Dict:
    invoice_id = str(row.get("invoice_id") or "").strip().upper()
    if not invoice_id:
        raise ParseError("MISSING_INVOICE_ID", "Invoice row is missing invoice_id.")

    order_id = str(row.get("order_id") or "").strip().upper()
    if not order_id:
        raise ParseError("MISSING_ORDER_ID", f"Invoice {invoice_id} is missing order_id.")

    carrier = parse_carrier(row.get("carrier"), allow_empty=True)
    invoice_date = parse_iso_datetime(row.get("invoice_date"), "invoice_date")
    orig_amount, curr, fx_rate, amount_usd = parse_money(
        row.get("amount"),
        explicit_currency=row.get("currency"),
        field_name="amount",
    )
    invoice_type = str(row.get("invoice_type") or "CarrierCharge").strip() or "CarrierCharge"

    return {
        "invoice_id": invoice_id,
        "order_id": order_id,
        "carrier": carrier,
        "invoice_date": invoice_date,
        "original_amount": orig_amount,
        "original_currency": curr,
        "fx_rate_to_usd": fx_rate,
        "amount_usd": amount_usd,
        "invoice_type": invoice_type,
    }


def ingest_erp_rows(
    rows: List[Dict],
    batch_name: str,
    db_path: Optional[Path] = None,
) -> Dict[str, object]:
    """Ingest ERP rows with automatic column-rename tolerance, dedupe, and quarantine."""
    init_db(db_path)
    headers = list(rows[0].keys()) if rows else []
    col_map, rename_notes = resolve_erp_columns(headers)
    schema_notes = "; ".join(rename_notes) if rename_notes else "Exact schema match"

    inserted = 0
    duplicates = 0
    quarantined = 0
    now = _now_iso()

    with get_connection(db_path) as conn:
        for raw_row in rows:
            canon = canonicalize_row(raw_row, col_map)
            try:
                parsed = _validate_and_parse_erp(canon)
            except ParseError as err:
                if _quarantine(conn, "erp_orders", batch_name, raw_row, err.code, err.message):
                    quarantined += 1
                else:
                    duplicates += 1
                continue

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO erp_orders (
                    order_id, customer_name, customer_tier, carrier,
                    order_value_usd, contracted_rate_usd, original_currency, original_order_value,
                    order_date, promised_date, order_status, source_batch, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    parsed["order_id"],
                    parsed["customer_name"],
                    parsed["customer_tier"],
                    parsed["carrier"],
                    parsed["order_value_usd"],
                    parsed["contracted_rate_usd"],
                    parsed["original_currency"],
                    parsed["original_order_value"],
                    parsed["order_date"],
                    parsed["promised_date"],
                    parsed["order_status"],
                    batch_name,
                    now,
                ),
            )
            if cur.rowcount == 1:
                inserted += 1
            else:
                duplicates += 1

        conn.execute(
            """
            INSERT INTO ingest_runs
                (source_system, batch_name, started_at, total_rows, inserted_rows, duplicate_rows, quarantined_rows, schema_notes)
            VALUES ('erp_orders', ?, ?, ?, ?, ?, ?, ?)
            """,
            (batch_name, now, len(rows), inserted, duplicates, quarantined, schema_notes),
        )
        conn.commit()

    return {
        "source_system": "erp_orders",
        "batch_name": batch_name,
        "total": len(rows),
        "inserted": inserted,
        "duplicates": duplicates,
        "quarantined": quarantined,
        "schema_notes": schema_notes,
    }


def ingest_tracking_rows(
    rows: List[Dict],
    batch_name: str,
    db_path: Optional[Path] = None,
) -> Dict[str, object]:
    init_db(db_path)
    inserted = 0
    duplicates = 0
    quarantined = 0
    now = _now_iso()

    with get_connection(db_path) as conn:
        for raw_row in rows:
            try:
                parsed = _validate_and_parse_tracking(raw_row)
            except ParseError as err:
                if _quarantine(conn, "tracking_events", batch_name, raw_row, err.code, err.message):
                    quarantined += 1
                else:
                    duplicates += 1
                continue

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO tracking_events (
                    event_id, order_id, carrier, status,
                    event_timestamp, webhook_received_at, location, notes, source_batch, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    parsed["event_id"],
                    parsed["order_id"],
                    parsed["carrier"],
                    parsed["status"],
                    parsed["event_timestamp"],
                    parsed["webhook_received_at"],
                    parsed["location"],
                    parsed["notes"],
                    batch_name,
                    now,
                ),
            )
            if cur.rowcount == 1:
                inserted += 1
            else:
                duplicates += 1

        conn.execute(
            """
            INSERT INTO ingest_runs
                (source_system, batch_name, started_at, total_rows, inserted_rows, duplicate_rows, quarantined_rows, schema_notes)
            VALUES ('tracking_events', ?, ?, ?, ?, ?, ?, 'JSON webhook feed')
            """,
            (batch_name, now, len(rows), inserted, duplicates, quarantined),
        )
        conn.commit()

    return {
        "source_system": "tracking_events",
        "batch_name": batch_name,
        "total": len(rows),
        "inserted": inserted,
        "duplicates": duplicates,
        "quarantined": quarantined,
    }


def ingest_invoice_rows(
    rows: List[Dict],
    batch_name: str,
    db_path: Optional[Path] = None,
) -> Dict[str, object]:
    init_db(db_path)
    inserted = 0
    duplicates = 0
    quarantined = 0
    now = _now_iso()

    with get_connection(db_path) as conn:
        for raw_row in rows:
            try:
                parsed = _validate_and_parse_invoice(raw_row)
            except ParseError as err:
                if _quarantine(conn, "invoices", batch_name, raw_row, err.code, err.message):
                    quarantined += 1
                else:
                    duplicates += 1
                continue

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO invoices (
                    invoice_id, order_id, carrier, invoice_date,
                    original_amount, original_currency, fx_rate_to_usd, amount_usd,
                    invoice_type, source_batch, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    parsed["invoice_id"],
                    parsed["order_id"],
                    parsed["carrier"],
                    parsed["invoice_date"],
                    parsed["original_amount"],
                    parsed["original_currency"],
                    parsed["fx_rate_to_usd"],
                    parsed["amount_usd"],
                    parsed["invoice_type"],
                    batch_name,
                    now,
                ),
            )
            if cur.rowcount == 1:
                inserted += 1
            else:
                duplicates += 1

        conn.execute(
            """
            INSERT INTO ingest_runs
                (source_system, batch_name, started_at, total_rows, inserted_rows, duplicate_rows, quarantined_rows, schema_notes)
            VALUES ('invoices', ?, ?, ?, ?, ?, ?, 'JSON billing ledger')
            """,
            (batch_name, now, len(rows), inserted, duplicates, quarantined),
        )
        conn.commit()

    return {
        "source_system": "invoices",
        "batch_name": batch_name,
        "total": len(rows),
        "inserted": inserted,
        "duplicates": duplicates,
        "quarantined": quarantined,
    }


def ingest_erp_csv(csv_path: Path, batch_name: Optional[str] = None, db_path: Optional[Path] = None) -> Dict[str, object]:
    with Path(csv_path).open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    return ingest_erp_rows(rows, batch_name or Path(csv_path).name, db_path=db_path)


def ingest_tracking_json(json_path: Path, batch_name: Optional[str] = None, db_path: Optional[Path] = None) -> Dict[str, object]:
    with Path(json_path).open("r", encoding="utf-8") as fh:
        rows = json.load(fh)
    return ingest_tracking_rows(rows, batch_name or Path(json_path).name, db_path=db_path)


def ingest_invoice_json(json_path: Path, batch_name: Optional[str] = None, db_path: Optional[Path] = None) -> Dict[str, object]:
    with Path(json_path).open("r", encoding="utf-8") as fh:
        rows = json.load(fh)
    return ingest_invoice_rows(rows, batch_name or Path(json_path).name, db_path=db_path)


def load_seed_dataset(seed_dir: Optional[Path] = None, db_path: Optional[Path] = None) -> List[Dict[str, object]]:
    """Load all 3 seed exports safely (safe to call twice!)."""
    sdir = Path(seed_dir) if seed_dir is not None else SEED_DIR
    return [
        ingest_erp_csv(sdir / "erp_orders.csv", batch_name="seed_erp_orders_v1", db_path=db_path),
        ingest_tracking_json(sdir / "tracking_events.json", batch_name="seed_tracking_events_v1", db_path=db_path),
        ingest_invoice_json(sdir / "invoices.json", batch_name="seed_invoices_v1", db_path=db_path),
    ]


def replay_quarantined_record(
    quarantine_id: int,
    edited_payload: Dict,
    actor: str = "Ops Analyst",
    db_path: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Validate an edited quarantine payload, insert into target table, and log replay."""
    init_db(db_path)
    now = _now_iso()
    with get_connection(db_path) as conn:
        qrow = conn.execute(
            "SELECT * FROM quarantine_records WHERE quarantine_id = ?",
            (quarantine_id,),
        ).fetchone()
        if qrow is None:
            return False, f"Quarantine record #{quarantine_id} not found."

        source_system = qrow["source_system"]
        batch_name = f"replay_q{quarantine_id}"

        try:
            if source_system == "erp_orders":
                col_map, _ = resolve_erp_columns(edited_payload.keys())
                parsed = _validate_and_parse_erp(canonicalize_row(edited_payload, col_map))
                conn.execute(
                    """
                    INSERT OR IGNORE INTO erp_orders (
                        order_id, customer_name, customer_tier, carrier,
                        order_value_usd, contracted_rate_usd, original_currency, original_order_value,
                        order_date, promised_date, order_status, source_batch, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["order_id"],
                        parsed["customer_name"],
                        parsed["customer_tier"],
                        parsed["carrier"],
                        parsed["order_value_usd"],
                        parsed["contracted_rate_usd"],
                        parsed["original_currency"],
                        parsed["original_order_value"],
                        parsed["order_date"],
                        parsed["promised_date"],
                        parsed["order_status"],
                        batch_name,
                        now,
                    ),
                )
                ref_id = parsed["order_id"]

            elif source_system == "tracking_events":
                parsed = _validate_and_parse_tracking(edited_payload)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tracking_events (
                        event_id, order_id, carrier, status,
                        event_timestamp, webhook_received_at, location, notes, source_batch, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["event_id"],
                        parsed["order_id"],
                        parsed["carrier"],
                        parsed["status"],
                        parsed["event_timestamp"],
                        parsed["webhook_received_at"],
                        parsed["location"],
                        parsed["notes"],
                        batch_name,
                        now,
                    ),
                )
                ref_id = parsed["order_id"]

            else:
                parsed = _validate_and_parse_invoice(edited_payload)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO invoices (
                        invoice_id, order_id, carrier, invoice_date,
                        original_amount, original_currency, fx_rate_to_usd, amount_usd,
                        invoice_type, source_batch, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["invoice_id"],
                        parsed["order_id"],
                        parsed["carrier"],
                        parsed["invoice_date"],
                        parsed["original_amount"],
                        parsed["original_currency"],
                        parsed["fx_rate_to_usd"],
                        parsed["amount_usd"],
                        parsed["invoice_type"],
                        batch_name,
                        now,
                    ),
                )
                ref_id = parsed["order_id"]

        except ParseError as err:
            return False, f"Validation failed ({err.code}): {err.message}"

        conn.execute(
            """
            UPDATE quarantine_records
            SET status = 'REPLAYED', replayed_at = ?, raw_record_json = ?
            WHERE quarantine_id = ?
            """,
            (now, json.dumps(edited_payload, ensure_ascii=False), quarantine_id),
        )
        conn.execute(
            """
            INSERT INTO exception_actions (exception_id, order_id, action_type, actor, comment, created_at)
            VALUES (?, ?, 'REPLAY_QUARANTINE', ?, ?, ?)
            """,
            (f"QUAR-{quarantine_id}", ref_id, actor, f"Fixed and replayed {source_system} record #{quarantine_id}.", now),
        )
        conn.commit()
    return True, f"Replayed {source_system} record #{quarantine_id} into the pipeline (order {ref_id})."


def simulate_dirty_feed(db_path: Optional[Path] = None) -> List[Dict[str, object]]:
    """Push a live dirty batch across all 3 systems, including a renamed ERP column."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        existing_live = conn.execute(
            "SELECT COUNT(*) AS cnt FROM ingest_runs WHERE batch_name LIKE 'dirty_feed_%'"
        ).fetchone()["cnt"]
    batch_num = int(existing_live // 3) + 1
    suffix = f"{batch_num:02d}"
    tag = f"dirty_feed_{suffix}"

    ord_a = f"ORD-LIVE-{suffix}1"
    ord_b = f"ORD-LIVE-{suffix}2"
    ord_bad = f"ORD-LIVE-{suffix}3"
    orphan_ord = f"ORD-ORPH-L{suffix}"

    # Intentionally uses RENAMED columns: shipping_partner -> carrier, delivery_window_end -> promised_date, quoted_freight_rate -> contracted_rate!
    erp_batch = [
        {
            "order_number": ord_a,
            "client_name": "Helios Solar Systems",
            "sla_tier": "Enterprise",
            "shipping_partner": "vortex_freight",
            "declared_value": "€8,500.00",
            "quoted_freight_rate": "440.00",
            "order_date": "19/12/2026",
            "delivery_window_end": "2026-12-27",
            "status": "Active",
        },
        {
            "order_number": ord_b,
            "client_name": "Summit Auto Parts",
            "sla_tier": "Standard",
            "shipping_partner": "ATL",
            "declared_value": "$4,100.00",
            "quoted_freight_rate": "230.00",
            "order_date": "2026-12-22",
            "delivery_window_end": "2026-12-29",
            "status": "Delivered",
        },
        {
            "order_number": ord_bad,
            "client_name": "Apex Industrial Supply",
            "sla_tier": "Enterprise",
            "shipping_partner": "",  # Missing carrier -> quarantined!
            "declared_value": "$5,400.00",
            "quoted_freight_rate": "310.00",
            "order_date": "2026-12-23",
            "delivery_window_end": "2026-12-31",
            "status": "Active",
        },
    ]

    tracking_batch = [
        {
            "event_id": f"EVT-L{suffix}-1",
            "order_id": ord_a,
            "carrier": "VTX",
            "status": "PickedUp",
            "event_timestamp": (AS_OF_TIME - timedelta(days=9)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "webhook_received_at": (AS_OF_TIME - timedelta(days=9)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "location": "Chicago Hub",
            "notes": "Live feed pickup",
        },
        {
            "event_id": f"EVT-L{suffix}-2",
            "order_id": ord_a,
            "carrier": "VTX",
            "status": "Delayed",
            "event_timestamp": (AS_OF_TIME - timedelta(hours=62)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "webhook_received_at": (AS_OF_TIME - timedelta(hours=62)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "location": "Memphis Air",
            "notes": "Simulated stall >48h & overdue",
        },
        # Duplicate webhook inside the SAME batch!
        {
            "event_id": f"EVT-L{suffix}-2",
            "order_id": ord_a,
            "carrier": "VTX",
            "status": "Delayed",
            "event_timestamp": (AS_OF_TIME - timedelta(hours=62)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "webhook_received_at": (AS_OF_TIME - timedelta(hours=61)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "location": "Memphis Air",
            "notes": "Duplicate retry webhook",
        },
        {
            "event_id": f"EVT-L{suffix}-3",
            "order_id": ord_b,
            "carrier": "Atlas",
            "status": "Delivered",
            "event_timestamp": (AS_OF_TIME - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "webhook_received_at": (AS_OF_TIME - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "location": "Newark Gateway",
            "notes": "Delivered on time",
        },
    ]

    invoice_batch = [
        {
            "invoice_id": f"INV-L{suffix}-1",
            "order_id": ord_b,
            "carrier": "Atlas Parcel",
            "invoice_date": "28/12/2026",
            "amount": "£295.00",  # ~$374.65 vs $230 contracted -> overcharge!
            "currency": "GBP",
            "invoice_type": "CarrierCharge",
        },
        {
            "invoice_id": f"INV-L{suffix}-2",
            "order_id": orphan_ord,
            "carrier": "VORTEX",
            "invoice_date": "2026-12-28",
            "amount": "$520.00",  # Orphan invoice -> ORPHAN_CONFLICT!
            "currency": "USD",
            "invoice_type": "CarrierCharge",
        },
        {
            "invoice_id": f"INV-L{suffix}-BAD",
            "order_id": ord_a,
            "carrier": "VORTEX",
            "invoice_date": "2026-12-28",
            "amount": "440.00",
            "currency": "ZZZ",  # Unsupported currency -> quarantined!
            "invoice_type": "CarrierCharge",
        },
    ]

    return [
        ingest_erp_rows(erp_batch, batch_name=f"{tag}_erp_renamed_cols", db_path=db_path),
        ingest_tracking_rows(tracking_batch, batch_name=f"{tag}_tracking", db_path=db_path),
        ingest_invoice_rows(invoice_batch, batch_name=f"{tag}_invoices", db_path=db_path),
    ]
