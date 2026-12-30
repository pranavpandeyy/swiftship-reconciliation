"""Deterministic messy seed data generator for SwiftShip Logistics.

Generates realistic B2B exports across 3 disconnected systems:
  - data/seed/erp_orders.csv      (68 rows: 62 unique orders, 3 dupes, 3 bad rows)
  - data/seed/tracking_events.json (220+ events: out-of-order, dupes, orphans, conflicts, bad rows)
  - data/seed/invoices.json       (62 rows: mixed currencies, rounding, overcharges, dupes, orphans, bad rows)
"""

from __future__ import annotations

import csv
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Tuple

from src.config import AS_OF_TIME, FX_TO_USD, SEED_DIR

CUSTOMERS = [
    ("Meridian MedTech", "Enterprise"),
    ("Apex Industrial Supply", "Enterprise"),
    ("Northstar Retail Group", "Enterprise"),
    ("Helios Solar Systems", "Enterprise"),
    ("Cobalt Robotics", "Enterprise"),
    ("Redwood Pharma", "Enterprise"),
    ("Kestrel Aerospace", "Enterprise"),
    ("Harborline Foods", "Standard"),
    ("Summit Auto Parts", "Standard"),
    ("Vanguard Textiles", "Standard"),
    ("Pinecrest Furniture", "Standard"),
    ("Riverbend Packaging", "Standard"),
    ("Brightleaf Organics", "Standard"),
    ("Clearview Optics", "Standard"),
    ("Ironworks Hardware", "Standard"),
    ("Oakridge Coffee Roasters", "Standard"),
]

MESSY_CARRIER_LABELS = {
    "VORTEX": ["VORTEX", "VTX", "vortex_freight", "Vortex Freight"],
    "ATLAS": ["ATLAS", "ATL", "atlas", "Atlas Parcel"],
    "MERIDIAN": ["MERIDIAN", "MRD", "meridian_exp", "Meridian Express"],
    "CREST": ["CREST", "CRS", "crest_log", "Crest Logistics"],
}

LOCATIONS = {
    "VORTEX": ["Chicago Hub", "Columbus Sort", "Memphis Air", "Dallas Dock", "Austin Depot"],
    "ATLAS": ["Newark Gateway", "Allentown Hub", "Baltimore Sort", "Richmond Depot", "Charlotte Hub"],
    "MERIDIAN": ["Seattle Port", "Portland Yard", "Oakland Hub", "Fresno Sort", "Los Angeles DC"],
    "CREST": ["Atlanta Hub", "Jacksonville Port", "Nashville Sort", "Louisville Dock", "Indianapolis DC"],
}


def _fmt_date_messy(dt: datetime, idx: int) -> str:
    mode = idx % 4
    if mode == 0:
        return dt.strftime("%Y-%m-%d")
    if mode == 1:
        return dt.strftime("%d/%m/%Y")
    if mode == 2:
        return dt.strftime("%m-%d-%Y")
    return dt.strftime("%b %d, %Y")


def _fmt_money_messy(amount_usd: float, idx: int, forced_currency: str | None = None) -> Tuple[str, str]:
    currency = forced_currency or ["USD", "USD", "USD", "EUR", "GBP", "INR"][idx % 6]
    orig = round(amount_usd / FX_TO_USD[currency], 2)
    if currency == "USD":
        return (f"${orig:,.2f}" if idx % 2 == 0 else f"{orig:.2f}"), "USD"
    if currency == "EUR":
        return (f"€{orig:,.2f}" if idx % 2 == 0 else f"EUR {orig:,.2f}"), "EUR"
    if currency == "GBP":
        return (f"£{orig:,.2f}" if idx % 2 == 0 else f"{orig:,.2f} GBP"), "GBP"
    return (f"₹{orig:,.0f}" if idx % 2 == 0 else f"INR {orig:,.2f}"), "INR"


def _fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_seed_files(seed_dir: Path | None = None) -> Dict[str, int]:
    """Write deterministic messy seed datasets and return raw row counts."""
    target_dir = Path(seed_dir) if seed_dir is not None else SEED_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(20261230)

    erp_rows: List[Dict[str, str]] = []
    tracking_events: List[Dict[str, object]] = []
    invoices: List[Dict[str, object]] = []
    event_seq = 1
    inv_seq = 1

    # Scenario blueprint for 62 valid/recoverable orders (ORD-1001 .. ORD-1062).
    # Carefully weighted so Vortex Freight is the biggest dollar leak and total lands ~17k-21k USD.
    #   1..10  : Delivered late (SLA breach) — heavy on VORTEX Enterprise
    #  11..14  : Not delivered & past promised window (SLA breach, 2 also stalled)
    #  15..18  : Stalled >48h while still inside promised window (preventable exposure!)
    #  19..24  : Delivered on time BUT billed over contracted rate beyond tolerance
    #  25..28  : Delivered on time BUT duplicate invoice billed
    #  29..31  : Cancelled orders (2 erroneously billed, 1 has contradictory tracking events)
    #  32..36  : Harmless rounding / FX differences within tolerance (MUST NOT be flagged!)
    #  37..62  : Healthy on-time delivered or active in-transit orders
    order_profiles: Dict[int, Dict[str, object]] = {
        # Delivered late — SLA breaches (Enterprise + Standard)
        1: {"carrier": "VORTEX", "tier": "Enterprise", "val": 14800, "rate": 640, "scenario": "late_delivered", "late_hrs": 38, "overcharge": 315.0},
        2: {"carrier": "VORTEX", "tier": "Enterprise", "val": 12200, "rate": 580, "scenario": "late_delivered", "late_hrs": 26, "overcharge": 240.0},
        3: {"carrier": "VORTEX", "tier": "Enterprise", "val": 9600, "rate": 490, "scenario": "late_delivered", "late_hrs": 19, "overcharge": 0.0},
        4: {"carrier": "VORTEX", "tier": "Enterprise", "val": 10500, "rate": 520, "scenario": "late_delivered", "late_hrs": 52, "overcharge": 195.0},
        5: {"carrier": "VORTEX", "tier": "Standard", "val": 5400, "rate": 295, "scenario": "late_delivered", "late_hrs": 31, "overcharge": 0.0},
        6: {"carrier": "ATLAS", "tier": "Enterprise", "val": 8800, "rate": 430, "scenario": "late_delivered", "late_hrs": 17, "overcharge": 0.0},
        7: {"carrier": "ATLAS", "tier": "Standard", "val": 4200, "rate": 235, "scenario": "late_delivered", "late_hrs": 22, "overcharge": 0.0},
        8: {"carrier": "CREST", "tier": "Enterprise", "val": 6400, "rate": 360, "scenario": "late_delivered", "late_hrs": 14, "overcharge": 0.0},
        9: {"carrier": "CREST", "tier": "Standard", "val": 3600, "rate": 210, "scenario": "late_delivered", "late_hrs": 29, "overcharge": 0.0},
        10: {"carrier": "MERIDIAN", "tier": "Standard", "val": 3100, "rate": 190, "scenario": "late_delivered", "late_hrs": 11, "overcharge": 0.0},
        # Past promised window & NOT delivered yet
        11: {"carrier": "VORTEX", "tier": "Enterprise", "val": 11400, "rate": 550, "scenario": "overdue_stalled", "stalled_hrs": 74},
        12: {"carrier": "ATLAS", "tier": "Enterprise", "val": 7800, "rate": 395, "scenario": "overdue_stalled", "stalled_hrs": 63},
        13: {"carrier": "VORTEX", "tier": "Standard", "val": 4900, "rate": 260, "scenario": "overdue_active", "stalled_hrs": 18},
        14: {"carrier": "CREST", "tier": "Standard", "val": 3900, "rate": 215, "scenario": "overdue_active", "stalled_hrs": 24},
        # Stalled >48h while still INSIDE promised window (preventable SLA exposure!)
        15: {"carrier": "ATLAS", "tier": "Enterprise", "val": 9200, "rate": 465, "scenario": "stalled_in_window", "stalled_hrs": 68},
        16: {"carrier": "VORTEX", "tier": "Enterprise", "val": 7600, "rate": 385, "scenario": "stalled_in_window", "stalled_hrs": 56},
        17: {"carrier": "ATLAS", "tier": "Standard", "val": 4400, "rate": 245, "scenario": "stalled_in_window", "stalled_hrs": 82},
        18: {"carrier": "CREST", "tier": "Standard", "val": 3800, "rate": 220, "scenario": "stalled_in_window", "stalled_hrs": 53},
        # Billing overcharges on otherwise clean on-time orders
        19: {"carrier": "VORTEX", "tier": "Enterprise", "val": 8200, "rate": 420, "scenario": "overcharge", "overcharge": 410.0, "curr": "USD"},
        20: {"carrier": "VORTEX", "tier": "Enterprise", "val": 6900, "rate": 380, "scenario": "overcharge", "overcharge": 285.0, "curr": "EUR"},
        21: {"carrier": "ATLAS", "tier": "Standard", "val": 3500, "rate": 240, "scenario": "overcharge", "overcharge": 148.0, "curr": "GBP"},
        22: {"carrier": "CREST", "tier": "Enterprise", "val": 7100, "rate": 390, "scenario": "overcharge", "overcharge": 175.0, "curr": "INR"},
        23: {"carrier": "MERIDIAN", "tier": "Standard", "val": 3300, "rate": 205, "scenario": "overcharge", "overcharge": 92.0, "curr": "USD"},
        24: {"carrier": "VORTEX", "tier": "Standard", "val": 4100, "rate": 255, "scenario": "overcharge", "overcharge": 162.5, "curr": "EUR"},
        # Duplicate invoices for the same shipment
        25: {"carrier": "VORTEX", "tier": "Enterprise", "val": 9400, "rate": 495, "scenario": "dup_invoice"},
        26: {"carrier": "MERIDIAN", "tier": "Enterprise", "val": 8500, "rate": 445, "scenario": "dup_invoice"},
        27: {"carrier": "ATLAS", "tier": "Standard", "val": 4600, "rate": 270, "scenario": "dup_invoice"},
        28: {"carrier": "CREST", "tier": "Standard", "val": 3700, "rate": 230, "scenario": "dup_invoice"},
        # Cancelled orders with billing or tracking contradictions
        29: {"carrier": "VORTEX", "tier": "Enterprise", "val": 10200, "rate": 510, "scenario": "cancelled_billed"},
        30: {"carrier": "ATLAS", "tier": "Standard", "val": 3900, "rate": 240, "scenario": "cancelled_billed_and_tracked"},
        31: {"carrier": "MERIDIAN", "tier": "Standard", "val": 2800, "rate": 175, "scenario": "cancelled_clean"},
    }

    carriers_cycle = ["VORTEX", "ATLAS", "MERIDIAN", "CREST"]

    def add_event(
        order_id: str,
        carrier: str,
        status: str,
        event_dt: datetime,
        received_offset_mins: int = 2,
        notes: str = "",
    ) -> str:
        nonlocal event_seq
        eid = f"EVT-{event_seq:04d}"
        event_seq += 1
        hub = rng.choice(LOCATIONS[carrier])
        tracking_events.append(
            {
                "event_id": eid,
                "order_id": order_id,
                "carrier": rng.choice(MESSY_CARRIER_LABELS[carrier]),
                "status": status,
                "event_timestamp": _fmt_iso(event_dt),
                "webhook_received_at": _fmt_iso(event_dt + timedelta(minutes=received_offset_mins)),
                "location": hub,
                "notes": notes,
            }
        )
        return eid

    def add_invoice(
        order_id: str,
        carrier: str,
        amount_usd: float,
        inv_dt: datetime,
        idx: int,
        forced_currency: str | None = None,
        invoice_type: str = "CarrierCharge",
    ) -> str:
        nonlocal inv_seq
        inv_id = f"INV-{inv_seq:04d}"
        inv_seq += 1
        raw_amount, curr = _fmt_money_messy(amount_usd, idx, forced_currency=forced_currency)
        invoices.append(
            {
                "invoice_id": inv_id,
                "order_id": order_id,
                "carrier": rng.choice(MESSY_CARRIER_LABELS[carrier]),
                "invoice_date": _fmt_date_messy(inv_dt, idx),
                "amount": raw_amount,
                "currency": curr if idx % 3 != 0 else "",  # Some rows omit currency col, relying on symbol
                "invoice_type": invoice_type,
            }
        )
        return inv_id

    for i in range(1, 63):
        order_id = f"ORD-{1000 + i}"
        prof = order_profiles.get(i)
        if prof:
            carrier = str(prof["carrier"])
            tier = str(prof["tier"])
            val_usd = float(prof["val"])
            rate_usd = float(prof["rate"])
            scenario = str(prof["scenario"])
        else:
            carrier = carriers_cycle[(i + rng.randint(0, 1)) % 4]
            tier = "Enterprise" if i % 4 == 0 else "Standard"
            val_usd = float(rng.randint(2400, 7800) if tier == "Standard" else rng.randint(6000, 11800))
            rate_usd = round(val_usd * rng.uniform(0.045, 0.068), 2)
            scenario = "rounding_ok" if 32 <= i <= 36 else ("healthy_in_transit" if i >= 56 else "healthy_delivered")

        cust_pool = [c[0] for c in CUSTOMERS if c[1] == tier]
        customer_name = cust_pool[i % len(cust_pool)]

        # Default timeline relative to AS_OF_TIME (2026-12-30T08:00:00Z).
        if scenario in {"overdue_stalled", "overdue_active"}:
            order_dt = AS_OF_TIME - timedelta(days=9)
            promised_dt = (AS_OF_TIME - timedelta(days=1)).replace(hour=23, minute=59, second=59)
            erp_status = "Active"
        elif scenario in {"stalled_in_window", "healthy_in_transit"}:
            order_dt = AS_OF_TIME - timedelta(days=4)
            promised_dt = (AS_OF_TIME + timedelta(days=2)).replace(hour=23, minute=59, second=59)
            erp_status = "Active"
        elif scenario.startswith("cancelled"):
            order_dt = AS_OF_TIME - timedelta(days=8)
            promised_dt = (AS_OF_TIME - timedelta(days=2)).replace(hour=23, minute=59, second=59)
            erp_status = "Cancelled"
        else:
            order_dt = AS_OF_TIME - timedelta(days=10 + (i % 5))
            promised_dt = (AS_OF_TIME - timedelta(days=3 + (i % 3))).replace(hour=23, minute=59, second=59)
            erp_status = "Delivered"

        val_str, val_curr = _fmt_money_messy(val_usd, i, forced_currency="USD" if i % 3 != 0 else "EUR")
        erp_rows.append(
            {
                "order_id": order_id,
                "customer_name": customer_name,
                "customer_tier": tier,
                "carrier": rng.choice(MESSY_CARRIER_LABELS[carrier]),
                "order_value": val_str,
                "contracted_rate": f"{rate_usd:.2f}",
                "currency": val_curr,
                "order_date": _fmt_date_messy(order_dt, i),
                "promised_date": _fmt_date_messy(promised_dt, i + 1),
                "order_status": erp_status,
            }
        )

        # Build tracking timeline + intentional out-of-order webhook arrivals!
        if scenario == "late_delivered":
            late_hrs = int(prof["late_hrs"])  # type: ignore[index]
            delivered_dt = promised_dt + timedelta(hours=late_hrs)
            pickup_dt = order_dt + timedelta(hours=8)
            transit_dt = pickup_dt + timedelta(hours=24)
            delayed_dt = promised_dt - timedelta(hours=6)
            ofd_dt = delivered_dt - timedelta(hours=4)

            add_event(order_id, carrier, "PickedUp", pickup_dt)
            add_event(order_id, carrier, "InTransit", transit_dt)
            add_event(order_id, carrier, "Delayed", delayed_dt, notes="Weather / hub backlog delay")
            # Intentionally deliver webhook OUT OF ORDER on odd rows!
            if i % 2 == 1:
                add_event(order_id, carrier, "Delivered", delivered_dt, received_offset_mins=3, notes="Signed at dock")
                add_event(order_id, carrier, "OutForDelivery", ofd_dt, received_offset_mins=310, notes="Delayed webhook arrival")
            else:
                add_event(order_id, carrier, "OutForDelivery", ofd_dt)
                add_event(order_id, carrier, "Delivered", delivered_dt, notes="Signed at dock")

            extra = float(prof.get("overcharge", 0.0))  # type: ignore[union-attr]
            add_invoice(order_id, carrier, rate_usd + extra, delivered_dt + timedelta(days=1), i, forced_currency="USD")

        elif scenario == "overdue_stalled":
            stalled_hrs = int(prof["stalled_hrs"])  # type: ignore[index]
            last_dt = AS_OF_TIME - timedelta(hours=stalled_hrs)
            add_event(order_id, carrier, "PickedUp", last_dt - timedelta(hours=72))
            add_event(order_id, carrier, "InTransit", last_dt - timedelta(hours=36))
            add_event(order_id, carrier, "Delayed", last_dt, notes="Awaiting carrier scan")
            add_invoice(order_id, carrier, rate_usd, order_dt + timedelta(days=1), i, forced_currency="USD")

        elif scenario == "overdue_active":
            stalled_hrs = int(prof["stalled_hrs"])  # type: ignore[index]
            last_dt = AS_OF_TIME - timedelta(hours=stalled_hrs)
            add_event(order_id, carrier, "PickedUp", last_dt - timedelta(hours=80))
            add_event(order_id, carrier, "InTransit", last_dt - timedelta(hours=30))
            add_event(order_id, carrier, "OutForDelivery", last_dt, notes="Missed delivery window")
            add_invoice(order_id, carrier, rate_usd, order_dt + timedelta(days=1), i, forced_currency="USD")

        elif scenario == "stalled_in_window":
            stalled_hrs = int(prof["stalled_hrs"])  # type: ignore[index]
            last_dt = AS_OF_TIME - timedelta(hours=stalled_hrs)
            add_event(order_id, carrier, "PickedUp", last_dt - timedelta(hours=24))
            add_event(order_id, carrier, "InTransit", last_dt, notes="No scan after sort departure")

        elif scenario == "overcharge":
            delivered_dt = promised_dt - timedelta(hours=10)
            add_event(order_id, carrier, "PickedUp", order_dt + timedelta(hours=6))
            add_event(order_id, carrier, "InTransit", order_dt + timedelta(hours=30))
            add_event(order_id, carrier, "OutForDelivery", delivered_dt - timedelta(hours=5))
            add_event(order_id, carrier, "Delivered", delivered_dt)
            extra = float(prof["overcharge"])  # type: ignore[index]
            forced_curr = str(prof["curr"])    # type: ignore[index]
            add_invoice(order_id, carrier, rate_usd + extra, delivered_dt + timedelta(days=1), i, forced_currency=forced_curr)

        elif scenario == "dup_invoice":
            delivered_dt = promised_dt - timedelta(hours=12)
            add_event(order_id, carrier, "PickedUp", order_dt + timedelta(hours=5))
            add_event(order_id, carrier, "InTransit", order_dt + timedelta(hours=28))
            add_event(order_id, carrier, "Delivered", delivered_dt)
            add_invoice(order_id, carrier, rate_usd, delivered_dt + timedelta(days=1), i, forced_currency="USD")
            # Separate invoice_id billing the exact same order a second time!
            add_invoice(order_id, carrier, rate_usd, delivered_dt + timedelta(days=2), i + 1, forced_currency="USD")

        elif scenario == "cancelled_billed":
            # Cancelled in ERP, no tracking movement, yet carrier still invoiced it.
            add_invoice(order_id, carrier, rate_usd, order_dt + timedelta(days=2), i, forced_currency="USD")

        elif scenario == "cancelled_billed_and_tracked":
            # Contradictory status: cancelled in ERP, yet picked up & delivered AND billed!
            add_event(order_id, carrier, "PickedUp", order_dt + timedelta(hours=6))
            add_event(order_id, carrier, "InTransit", order_dt + timedelta(hours=26))
            add_event(order_id, carrier, "Delivered", promised_dt - timedelta(hours=4), notes="Delivered despite ERP cancel")
            add_invoice(order_id, carrier, rate_usd, promised_dt, i, forced_currency="USD")

        elif scenario == "cancelled_clean":
            # Clean cancellation — no tracking, no invoice.
            pass

        elif scenario == "rounding_ok":
            delivered_dt = promised_dt - timedelta(hours=15)
            add_event(order_id, carrier, "PickedUp", order_dt + timedelta(hours=5))
            add_event(order_id, carrier, "InTransit", order_dt + timedelta(hours=22))
            add_event(order_id, carrier, "OutForDelivery", delivered_dt - timedelta(hours=4))
            add_event(order_id, carrier, "Delivered", delivered_dt)
            # Small FX/rounding variance (+$2.15 or +1.1%), deliberately WITHIN tolerance.
            add_invoice(order_id, carrier, round(rate_usd + 2.15, 2), delivered_dt + timedelta(days=1), i, forced_currency="EUR")

        elif scenario == "healthy_in_transit":
            last_dt = AS_OF_TIME - timedelta(hours=6 + (i % 10))
            add_event(order_id, carrier, "PickedUp", last_dt - timedelta(hours=22))
            add_event(order_id, carrier, "InTransit", last_dt, notes="On schedule")

        else:  # healthy_delivered
            delivered_dt = promised_dt - timedelta(hours=8 + (i % 18))
            add_event(order_id, carrier, "PickedUp", order_dt + timedelta(hours=6))
            add_event(order_id, carrier, "InTransit", order_dt + timedelta(hours=28))
            add_event(order_id, carrier, "OutForDelivery", delivered_dt - timedelta(hours=3))
            add_event(order_id, carrier, "Delivered", delivered_dt)
            add_invoice(order_id, carrier, rate_usd, delivered_dt + timedelta(days=1), i)

    # --- Add exact duplicate ERP rows (must deduplicate safely) ---
    erp_rows.append(dict(erp_rows[0]))
    erp_rows.append(dict(erp_rows[4]))
    erp_rows.append(dict(erp_rows[18]))

    # --- Add unreadable ERP rows (must go to quarantine, never silently dropped!) ---
    erp_rows.extend(
        [
            {
                "order_id": "ORD-1063",
                "customer_name": "Beacon Medical",
                "customer_tier": "Enterprise",
                "carrier": "",  # Missing carrier code! Easy to fix & replay in UI.
                "order_value": "$6,200.00",
                "contracted_rate": "345.00",
                "currency": "USD",
                "order_date": "2026-12-21",
                "promised_date": "2026-12-28",
                "order_status": "Active",
            },
            {
                "order_id": "ORD-1064",
                "customer_name": "Cascade Tools",
                "customer_tier": "Standard",
                "carrier": "ATLAS",
                "order_value": "$3,850.00",
                "contracted_rate": "215.00",
                "currency": "USD",
                "order_date": "2026-12-20",
                "promised_date": "TBD-Q1",  # Unparseable promised date!
                "order_status": "Active",
            },
            {
                "order_id": "ORD-1065",
                "customer_name": "Stratos Energy",
                "customer_tier": "Enterprise",
                "carrier": "VTX",
                "order_value": "-450.00",  # Invalid negative order value!
                "contracted_rate": "290.00",
                "currency": "USD",
                "order_date": "2026-12-19",
                "promised_date": "2026-12-27",
                "order_status": "Active",
            },
        ]
    )

    # --- Add orphan tracking events (unknown ERP order IDs -> ORPHAN_CONFLICT) ---
    add_event("ORD-9901", "VORTEX", "PickedUp", AS_OF_TIME - timedelta(hours=70), notes="Unknown ERP reference")
    add_event("ORD-9901", "VORTEX", "InTransit", AS_OF_TIME - timedelta(hours=40), notes="Unknown ERP reference")
    add_event("ORD-9902", "ATLAS", "Delivered", AS_OF_TIME - timedelta(hours=20), notes="Delivered without ERP record")

    # --- Add duplicate tracking webhooks (exact same event_id -> idempotent skip) ---
    duplicate_indices = [0, 2, 5, 8, 12, 17, 21, 26, 30, 35, 41, 48, 55, 62, 70, 78, 84, 92]
    for dup_i in duplicate_indices:
        if dup_i < len(tracking_events):
            dup_copy = dict(tracking_events[dup_i])
            dup_copy["webhook_received_at"] = _fmt_iso(AS_OF_TIME - timedelta(minutes=dup_i % 30))
            tracking_events.append(dup_copy)

    # --- Add unreadable tracking events (must go to quarantine) ---
    tracking_events.extend(
        [
            {
                "event_id": "",
                "order_id": "ORD-1005",
                "carrier": "VORTEX",
                "status": "InTransit",
                "event_timestamp": "2026-12-28T10:00:00Z",
                "webhook_received_at": "2026-12-28T10:01:00Z",
                "location": "Chicago Hub",
                "notes": "Missing event_id from carrier gateway",
            },
            {
                "event_id": "EVT-BAD-01",
                "order_id": "ORD-1008",
                "carrier": "CREST",
                "status": "Delayed",
                "event_timestamp": "not-a-valid-date",
                "webhook_received_at": "2026-12-28T12:00:00Z",
                "location": "Atlanta Hub",
                "notes": "Corrupted timestamp string",
            },
            {
                "event_id": "EVT-BAD-02",
                "order_id": "ORD-1010",
                "carrier": "MERIDIAN",
                "status": "Teleported",
                "event_timestamp": "2026-12-27T09:15:00Z",
                "webhook_received_at": "2026-12-27T09:16:00Z",
                "location": "Seattle Port",
                "notes": "Unsupported carrier status enum",
            },
        ]
    )

    # --- Add orphan invoices (no matching ERP order -> ORPHAN_CONFLICT with real $ at risk) ---
    add_invoice("ORD-9881", "VORTEX", 685.00, AS_OF_TIME - timedelta(days=3), 99, forced_currency="USD")
    add_invoice("ORD-9882", "ATLAS", 412.50, AS_OF_TIME - timedelta(days=4), 100, forced_currency="EUR")

    # --- Add duplicate invoice webhook rows (exact same invoice_id -> idempotent skip) ---
    invoices.append(dict(invoices[0]))
    invoices.append(dict(invoices[5]))
    invoices.append(dict(invoices[10]))

    # --- Add unreadable invoices (must go to quarantine) ---
    invoices.extend(
        [
            {
                "invoice_id": "INV-BAD-01",
                "order_id": "ORD-1019",
                "carrier": "VORTEX",
                "invoice_date": "2026-12-27",
                "amount": "450.00",
                "currency": "XYZ",  # Unsupported currency
                "invoice_type": "CarrierCharge",
            },
            {
                "invoice_id": "INV-BAD-02",
                "order_id": "ORD-1020",
                "carrier": "VORTEX",
                "invoice_date": "2026-12-26",
                "amount": "",  # Missing amount
                "currency": "USD",
                "invoice_type": "CarrierCharge",
            },
            {
                "invoice_id": "INV-BAD-03",
                "order_id": "ORD-1022",
                "carrier": "CREST",
                "invoice_date": "invalid-date",
                "amount": "$390.00",
                "currency": "USD",
                "invoice_type": "CarrierCharge",
            },
        ]
    )

    # Shuffle tracking webhooks to mimic real out-of-order network delivery.
    rng.shuffle(tracking_events)

    erp_path = target_dir / "erp_orders.csv"
    with erp_path.open("w", newline="", encoding="utf-8") as fh:
        fieldnames = [
            "order_id",
            "customer_name",
            "customer_tier",
            "carrier",
            "order_value",
            "contracted_rate",
            "currency",
            "order_date",
            "promised_date",
            "order_status",
        ]
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(erp_rows)

    tracking_path = target_dir / "tracking_events.json"
    with tracking_path.open("w", encoding="utf-8") as fh:
        json.dump(tracking_events, fh, indent=2)

    invoices_path = target_dir / "invoices.json"
    with invoices_path.open("w", encoding="utf-8") as fh:
        json.dump(invoices, fh, indent=2)

    return {
        "erp_orders_rows": len(erp_rows),
        "tracking_events_rows": len(tracking_events),
        "invoices_rows": len(invoices),
    }


if __name__ == "__main__":
    counts = generate_seed_files()
    print("Generated messy seed data:", json.dumps(counts, indent=2))
