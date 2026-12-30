"""Automated test suite covering Part A, B, C, and Stretch workflows."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.actions import get_audit_log, log_exception_action
from src.db import get_connection, reset_db
from src.diagnosis import generate_ready_to_send_emails, get_top_3_diagnoses, verify_grounding
from src.ingest import load_seed_dataset, replay_quarantined_record, simulate_dirty_feed
from src.parsers import parse_iso_datetime, parse_money, resolve_erp_columns
from src.reconcile import get_order_bundle, run_reconciliation
from src.seed_data import generate_seed_files


@pytest.fixture()
def temp_env(tmp_path: Path):
    seed_dir = tmp_path / "seed"
    db_path = tmp_path / "test_swiftship.db"
    generate_seed_files(seed_dir)
    reset_db(db_path)
    return seed_dir, db_path


def test_seed_minimums_and_idempotent_double_load(temp_env):
    seed_dir, db_path = temp_env

    first = load_seed_dataset(seed_dir, db_path)
    by_sys_1 = {r["source_system"]: r for r in first}
    assert by_sys_1["erp_orders"]["inserted"] >= 50
    assert by_sys_1["tracking_events"]["inserted"] >= 150
    assert by_sys_1["invoices"]["inserted"] >= 50
    assert all(r["quarantined"] >= 1 for r in first)

    # Loading the exact same batch a second time must insert ZERO rows and quarantine ZERO new rows.
    second = load_seed_dataset(seed_dir, db_path)
    assert all(r["inserted"] == 0 for r in second)
    assert all(r["quarantined"] == 0 for r in second)


def test_parsers_mixed_dates_currencies_and_renamed_columns():
    assert parse_iso_datetime("2026-12-28", "d") == "2026-12-28T00:00:00Z"
    assert parse_iso_datetime("28/12/2026", "d") == "2026-12-28T00:00:00Z"
    assert parse_iso_datetime("12-28-2026", "d") == "2026-12-28T00:00:00Z"
    assert parse_iso_datetime("Dec 28, 2026", "d") == "2026-12-28T00:00:00Z"

    _, curr_eur, fx_eur, usd_eur = parse_money("€1,000.00")
    assert curr_eur == "EUR" and fx_eur == 1.08 and usd_eur == 1080.0

    _, curr_inr, _, usd_inr = parse_money("₹10,000")
    assert curr_inr == "INR" and usd_inr == 120.0

    col_map, notes = resolve_erp_columns(["order_number", "shipping_partner", "delivery_window_end"])
    assert col_map["order_number"] == "order_id"
    assert col_map["shipping_partner"] == "carrier"
    assert col_map["delivery_window_end"] == "promised_date"
    assert len(notes) == 3


def test_reconciliation_all_4_types_exact_sums_and_no_double_counting(temp_env):
    seed_dir, db_path = temp_env
    load_seed_dataset(seed_dir, db_path)
    summary = run_reconciliation(db_path)

    types_found = {r["exception_type"] for r in summary["by_type"]}
    assert types_found == {"SLA_BREACH", "BILLING_OVERCHARGE", "STALLED_SHIPMENT", "ORPHAN_CONFLICT"}

    sum_by_type = round(sum(float(r["total_usd"]) for r in summary["by_type"]), 2)
    sum_by_carrier = round(sum(float(r["total_usd"]) for r in summary["by_carrier"]), 2)
    assert sum_by_type == summary["total_at_risk_usd"]
    assert sum_by_carrier == summary["total_at_risk_usd"]
    assert len(summary["top_3_fixes"]) == 3

    # ORD-1011 is both SLA-breached and stalled -> STALLED_SHIPMENT must be $0.00 (no double-counting).
    bundle_1011 = get_order_bundle("ORD-1011", db_path)
    stall_1011 = [e for e in bundle_1011["exceptions"] if e["exception_type"] == "STALLED_SHIPMENT"]
    assert len(stall_1011) == 1
    assert stall_1011[0]["dollar_impact_usd"] == 0.0

    # ORD-1032..ORD-1036 have harmless rounding variance ($2.15) -> must NOT raise billing overcharge.
    for oid in ("ORD-1032", "ORD-1033", "ORD-1034", "ORD-1035", "ORD-1036"):
        b = get_order_bundle(oid, db_path)
        assert not any(e["exception_type"] == "BILLING_OVERCHARGE" for e in b["exceptions"])


def test_out_of_order_webhooks_sorted_by_event_time(temp_env):
    seed_dir, db_path = temp_env
    load_seed_dataset(seed_dir, db_path)
    bundle = get_order_bundle("ORD-1001", db_path)
    timestamps = [e["event_timestamp"] for e in bundle["tracking_events"]]
    assert timestamps == sorted(timestamps)
    assert bundle["tracking_events"][0]["status"] == "PickedUp"
    assert bundle["tracking_events"][-1]["status"] == "Delivered"


def test_diagnoses_emails_and_grounding_verifier(temp_env):
    seed_dir, db_path = temp_env
    load_seed_dataset(seed_dir, db_path)
    run_reconciliation(db_path)

    diagnoses = get_top_3_diagnoses(db_path, use_llm=False)
    assert len(diagnoses) == 3
    assert all(d["grounding"]["passed"] for d in diagnoses)

    emails = generate_ready_to_send_emails(db_path)
    assert "carrier_dispute" in emails and "customer_update" in emails
    assert emails["carrier_dispute"]["grounding"]["passed"]
    assert emails["customer_update"]["grounding"]["passed"]

    # Confirm the grounding check catches hallucinated IDs or dollar amounts!
    bad = verify_grounding("Order ORD-7777 was billed $999.99.", {"ORD-1001"}, {500.00})
    assert not bad["passed"]
    assert bad["mismatched_ids"] == ["ORD-7777"]
    assert bad["mismatched_dollars"] == [999.99]


def test_quarantine_replay_dirty_feed_and_audit_log(temp_env):
    seed_dir, db_path = temp_env
    load_seed_dataset(seed_dir, db_path)
    run_reconciliation(db_path)

    with get_connection(db_path) as conn:
        qrow = conn.execute(
            "SELECT * FROM quarantine_records WHERE source_system='erp_orders' AND reason_code='MISSING_CARRIER'"
        ).fetchone()
    assert qrow is not None

    # Replaying without fixing carrier must fail cleanly and remain OPEN.
    raw = json.loads(qrow["raw_record_json"])
    ok_bad, _ = replay_quarantined_record(int(qrow["quarantine_id"]), raw, db_path=db_path)
    assert not ok_bad

    # Fixing carrier and replaying must succeed and insert ORD-1063 into erp_orders.
    raw["carrier"] = "VORTEX"
    ok_good, _ = replay_quarantined_record(int(qrow["quarantine_id"]), raw, db_path=db_path)
    assert ok_good

    with get_connection(db_path) as conn:
        inserted = conn.execute("SELECT order_id, carrier FROM erp_orders WHERE order_id='ORD-1063'").fetchone()
    assert inserted is not None and inserted["carrier"] == "VORTEX"

    # Simulate dirty feed with renamed ERP column headers.
    feed_res = simulate_dirty_feed(db_path)
    assert "shipping_partner" in feed_res[0]["schema_notes"]
    assert feed_res[1]["duplicates"] >= 1
    assert feed_res[0]["quarantined"] >= 1
    assert feed_res[2]["quarantined"] >= 1

    # Log workflow action and verify audit trail.
    log_exception_action("EXC-SLA-ORD-1001", "ORD-1001", "ESCALATE", "Ops Lead", "Called Vortex hub", db_path)
    log_rows = get_audit_log(db_path=db_path)
    assert any(r["action_type"] == "ESCALATE" and r["order_id"] == "ORD-1001" for r in log_rows)
    assert any(r["action_type"] == "REPLAY_QUARANTINE" for r in log_rows)


def test_regressions_grounding_all_exceptions_and_non_finite_money(temp_env):
    from src.diagnosis import diagnose_exception
    from src.ingest import ingest_erp_rows, ingest_invoice_rows
    from src.parsers import ParseError

    seed_dir, db_path = temp_env
    load_seed_dataset(seed_dir, db_path)
    run_reconciliation(db_path)

    # Every single seed exception (including all 9 rate overcharges) must pass grounding.
    with get_connection(db_path) as conn:
        all_excs = [dict(r) for r in conn.execute("SELECT * FROM exceptions").fetchall()]
    assert len(all_excs) == 40
    for exc in all_excs:
        bundle = get_order_bundle(exc["order_id"], db_path)
        diag = diagnose_exception(exc, bundle, use_llm=False)
        assert diag["grounding"]["passed"], f"{exc['exception_id']} failed grounding: {diag['grounding']}"

    # Grounding verifier catches whole-dollar amounts and lowercase IDs.
    bad = verify_grounding("Order inv-9999 was billed $1,000.", {"ORD-1001"}, {500.00})
    assert not bad["passed"]
    assert bad["mismatched_ids"] == ["INV-9999"]
    assert bad["mismatched_dollars"] == [1000.0]

    # Non-finite money values raise ParseError instead of crashing or inserting inf.
    for raw in ("NaN", "Infinity", "-Infinity", "nan", "inf"):
        with pytest.raises(ParseError):
            parse_money(raw)

    # Duplicate invoice where primary invoice is ALSO overcharged must not claim primary matched rate.
    ingest_erp_rows(
        [
            {
                "order_id": "ORD-DUP-OVR",
                "customer_name": "Acme Corp",
                "customer_tier": "Standard",
                "carrier": "VORTEX",
                "order_value": "1000",
                "contracted_rate": "100",
                "currency": "USD",
                "order_date": "2026-12-20",
                "promised_date": "2026-12-28",
                "order_status": "Delivered",
            }
        ],
        "dup_ovr",
        db_path=db_path,
    )
    ingest_invoice_rows(
        [
            {"invoice_id": "INV-DO-1", "order_id": "ORD-DUP-OVR", "carrier": "VORTEX", "invoice_date": "2026-12-27", "amount": "150", "currency": "USD"},
            {"invoice_id": "INV-DO-2", "order_id": "ORD-DUP-OVR", "carrier": "VORTEX", "invoice_date": "2026-12-28", "amount": "150", "currency": "USD"},
        ],
        "dup_ovr",
        db_path=db_path,
    )
    run_reconciliation(db_path)
    bundle = get_order_bundle("ORD-DUP-OVR", db_path)
    for exc in bundle["exceptions"]:
        diag = diagnose_exception(exc, bundle, use_llm=False)
        assert diag["grounding"]["passed"], f"{exc['exception_id']} failed: {diag['grounding']}"
        if exc["exception_id"] == "EXC-DUP-INV-DO-2":
            assert "matching the" not in diag["text"]

