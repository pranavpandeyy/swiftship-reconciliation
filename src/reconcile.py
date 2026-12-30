"""Deterministic reconciliation engine and dollar-impact analytics.

All dollar totals are computed strictly in Python/SQL from normalized SQLite tables.
No LLM is ever involved in financial calculations.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from src.config import (
    AS_OF_ISO,
    AS_OF_TIME,
    BILLING_TOLERANCE_PCT,
    BILLING_TOLERANCE_USD,
    CARRIER_DISPLAY_NAMES,
    EXCEPTION_LABELS,
    RECOVERABILITY_BY_TYPE,
    SLA_PENALTY_RULES,
    STALLED_HOURS_THRESHOLD,
)
from src.db import get_connection, init_db


def _parse_utc(ts_str: str) -> datetime:
    return datetime.strptime(ts_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _sla_penalty(order_value_usd: float, tier: str) -> float:
    rule = SLA_PENALTY_RULES.get(tier, SLA_PENALTY_RULES["Standard"])
    return round(min(order_value_usd * rule["rate"], rule["cap_usd"]), 2)


def _severity_for(exception_type: str, tier: str, dollar_impact: float) -> str:
    if dollar_impact >= 1000 or (exception_type == "SLA_BREACH" and tier == "Enterprise"):
        return "CRITICAL"
    if dollar_impact >= 300 or exception_type in {"ORPHAN_CONFLICT", "BILLING_OVERCHARGE"}:
        return "HIGH"
    return "MEDIUM"


def run_reconciliation(db_path: Optional[Path] = None) -> Dict[str, object]:
    """Match ERP orders, tracking webhooks, and invoices; rebuild exceptions table deterministically."""
    init_db(db_path)

    with get_connection(db_path) as conn:
        erp_rows = [dict(r) for r in conn.execute("SELECT * FROM erp_orders ORDER BY order_id").fetchall()]
        track_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM tracking_events ORDER BY order_id, event_timestamp ASC, webhook_received_at ASC"
            ).fetchall()
        ]
        inv_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM invoices ORDER BY order_id, invoice_date ASC, invoice_id ASC"
            ).fetchall()
        ]

        erp_by_order = {r["order_id"]: r for r in erp_rows}
        track_by_order: Dict[str, List[Dict]] = defaultdict(list)
        for tr in track_rows:
            track_by_order[tr["order_id"]].append(tr)
        inv_by_order: Dict[str, List[Dict]] = defaultdict(list)
        for inv in inv_rows:
            inv_by_order[inv["order_id"]].append(inv)

        exceptions: List[Dict] = []
        all_orders_seen = sorted(set(erp_by_order) | set(track_by_order) | set(inv_by_order))

        for order_id in all_orders_seen:
            order = erp_by_order.get(order_id)
            events = track_by_order.get(order_id, [])
            invoices = inv_by_order.get(order_id, [])

            # --- Case 1: Orphan tracking or billing records with no matching ERP order ---
            if order is None:
                carrier = (
                    (invoices[0]["carrier"] if invoices else None)
                    or (events[0]["carrier"] if events else "UNKNOWN")
                )
                orphan_invoice_total = round(sum(float(inv["amount_usd"]) for inv in invoices), 2)
                if invoices and events:
                    summary = (
                        f"Orphan shipment {order_id}: {len(events)} tracking event(s) and "
                        f"{len(invoices)} invoice(s) totaling ${orphan_invoice_total:,.2f} with no ERP order."
                    )
                elif invoices:
                    summary = (
                        f"Orphan invoice for {order_id}: {len(invoices)} invoice(s) totaling "
                        f"${orphan_invoice_total:,.2f} with no matching ERP order."
                    )
                else:
                    summary = (
                        f"Orphan tracking for {order_id}: {len(events)} webhook event(s) "
                        f"with no matching ERP order."
                    )
                exceptions.append(
                    {
                        "exception_id": f"EXC-ORPH-{order_id}",
                        "order_id": order_id,
                        "exception_type": "ORPHAN_CONFLICT",
                        "carrier": carrier,
                        "customer_tier": "Unknown",
                        "severity": _severity_for("ORPHAN_CONFLICT", "Unknown", orphan_invoice_total),
                        "dollar_impact_usd": orphan_invoice_total,
                        "exposure_note": (
                            "Unverified billed amount held pending ERP lookup"
                            if orphan_invoice_total > 0
                            else "Operational data conflict; no invoice attached"
                        ),
                        "summary": summary,
                        "evidence": {
                            "conflict_kind": "orphan_no_erp",
                            "tracking_event_ids": [e["event_id"] for e in events],
                            "invoice_ids": [i["invoice_id"] for i in invoices],
                            "total_invoiced_usd": orphan_invoice_total,
                        },
                    }
                )
                continue

            carrier = order["carrier"]
            tier = order["customer_tier"]
            order_status = order["order_status"]
            order_val = float(order["order_value_usd"])
            contracted = float(order["contracted_rate_usd"])
            promised_dt = _parse_utc(order["promised_date"])

            delivered_events = [e for e in events if e["status"] == "Delivered"]
            latest_event = events[-1] if events else None
            delivered_dt = _parse_utc(delivered_events[-1]["event_timestamp"]) if delivered_events else None

            # --- Case 2: Cancelled ERP order conflicts & billing ---
            if order_status == "Cancelled":
                if events:
                    exceptions.append(
                        {
                            "exception_id": f"EXC-CONF-{order_id}",
                            "order_id": order_id,
                            "exception_type": "ORPHAN_CONFLICT",
                            "carrier": carrier,
                            "customer_tier": tier,
                            "severity": "HIGH",
                            "dollar_impact_usd": 0.0,
                            "exposure_note": "Status contradiction only; any billed amount is counted under Billing Overcharge",
                            "summary": (
                                f"Cancelled order {order_id} has {len(events)} active tracking event(s); "
                                f"latest status is {latest_event['status']} at {latest_event['event_timestamp']}."
                            ),
                            "evidence": {
                                "conflict_kind": "cancelled_with_tracking",
                                "erp_status": order_status,
                                "latest_tracking_status": latest_event["status"],
                                "latest_tracking_ts": latest_event["event_timestamp"],
                                "tracking_event_ids": [e["event_id"] for e in events],
                            },
                        }
                    )
                if invoices:
                    total_cancelled_billed = round(sum(float(i["amount_usd"]) for i in invoices), 2)
                    exceptions.append(
                        {
                            "exception_id": f"EXC-BILL-CANC-{order_id}",
                            "order_id": order_id,
                            "exception_type": "BILLING_OVERCHARGE",
                            "carrier": carrier,
                            "customer_tier": tier,
                            "severity": _severity_for("BILLING_OVERCHARGE", tier, total_cancelled_billed),
                            "dollar_impact_usd": total_cancelled_billed,
                            "exposure_note": "Full charge disputed because order was cancelled in ERP",
                            "summary": (
                                f"Cancelled order {order_id} billed ${total_cancelled_billed:,.2f} across "
                                f"{len(invoices)} invoice(s) ({', '.join(i['invoice_id'] for i in invoices)})."
                            ),
                            "evidence": {
                                "billing_kind": "cancelled_order_billed",
                                "contracted_rate_usd": 0.0,
                                "invoiced_usd": total_cancelled_billed,
                                "invoice_ids": [i["invoice_id"] for i in invoices],
                            },
                        }
                    )
                continue

            # --- Case 3: SLA Breach (Delivered late OR past promised window and not delivered) ---
            is_sla_breached = False
            if delivered_dt is not None and delivered_dt > promised_dt:
                hours_late = round((delivered_dt - promised_dt).total_seconds() / 3600.0, 1)
                penalty = _sla_penalty(order_val, tier)
                is_sla_breached = True
                exceptions.append(
                    {
                        "exception_id": f"EXC-SLA-{order_id}",
                        "order_id": order_id,
                        "exception_type": "SLA_BREACH",
                        "carrier": carrier,
                        "customer_tier": tier,
                        "severity": _severity_for("SLA_BREACH", tier, penalty),
                        "dollar_impact_usd": penalty,
                        "exposure_note": f"{tier} SLA credit rule applied to ${order_val:,.2f} order value",
                        "summary": (
                            f"{tier} SLA breach on {order_id}: delivered {hours_late:.1f}h after promised window "
                            f"(due {order['promised_date']}, delivered {delivered_events[-1]['event_timestamp']})."
                        ),
                        "evidence": {
                            "sla_kind": "delivered_late",
                            "promised_date": order["promised_date"],
                            "delivered_at": delivered_events[-1]["event_timestamp"],
                            "hours_late": hours_late,
                            "order_value_usd": order_val,
                            "contracted_rate_usd": contracted,
                            "penalty_usd": penalty,
                        },
                    }
                )
            elif delivered_dt is None and AS_OF_TIME > promised_dt:
                hours_overdue = round((AS_OF_TIME - promised_dt).total_seconds() / 3600.0, 1)
                penalty = _sla_penalty(order_val, tier)
                is_sla_breached = True
                last_status = latest_event["status"] if latest_event else "NoEvents"
                last_ts = latest_event["event_timestamp"] if latest_event else "None"
                exceptions.append(
                    {
                        "exception_id": f"EXC-SLA-{order_id}",
                        "order_id": order_id,
                        "exception_type": "SLA_BREACH",
                        "carrier": carrier,
                        "customer_tier": tier,
                        "severity": _severity_for("SLA_BREACH", tier, penalty),
                        "dollar_impact_usd": penalty,
                        "exposure_note": f"{tier} SLA credit rule (open/undelivered past promised window)",
                        "summary": (
                            f"{tier} SLA breach on {order_id}: still undelivered {hours_overdue:.1f}h past "
                            f"promised window ({order['promised_date']}); last scan {last_status} at {last_ts}."
                        ),
                        "evidence": {
                            "sla_kind": "overdue_undelivered",
                            "promised_date": order["promised_date"],
                            "as_of_time": AS_OF_ISO,
                            "hours_late": hours_overdue,
                            "latest_status": last_status,
                            "latest_event_ts": last_ts,
                            "order_value_usd": order_val,
                            "contracted_rate_usd": contracted,
                            "penalty_usd": penalty,
                        },
                    }
                )

            # --- Case 4: Stalled Shipment (>48h without update while still in transit) ---
            if delivered_dt is None and latest_event is not None:
                last_dt = _parse_utc(latest_event["event_timestamp"])
                hours_since_update = round((AS_OF_TIME - last_dt).total_seconds() / 3600.0, 1)
                if hours_since_update > STALLED_HOURS_THRESHOLD:
                    # Avoid double-counting dollars if already counted under SLA_BREACH!
                    stall_impact = 0.0 if is_sla_breached else _sla_penalty(order_val, tier)
                    stall_note = (
                        "Already counted under SLA_BREACH to avoid double-counting"
                        if is_sla_breached
                        else f"Preventable {tier} SLA credit exposure if shipment misses {order['promised_date']}"
                    )
                    exceptions.append(
                        {
                            "exception_id": f"EXC-STAL-{order_id}",
                            "order_id": order_id,
                            "exception_type": "STALLED_SHIPMENT",
                            "carrier": carrier,
                            "customer_tier": tier,
                            "severity": "CRITICAL" if hours_since_update >= 72 or tier == "Enterprise" else "HIGH",
                            "dollar_impact_usd": stall_impact,
                            "exposure_note": stall_note,
                            "summary": (
                                f"Stalled shipment {order_id}: no scan for {hours_since_update:.1f}h "
                                f"(last event {latest_event['status']} at {latest_event['event_timestamp']})."
                            ),
                            "evidence": {
                                "hours_since_update": hours_since_update,
                                "latest_status": latest_event["status"],
                                "latest_event_ts": latest_event["event_timestamp"],
                                "location": latest_event["location"],
                                "promised_date": order["promised_date"],
                                "already_sla_breached": is_sla_breached,
                            },
                        }
                    )

            # --- Case 5: Billing Overcharges & Duplicate Invoices ---
            tolerance = max(BILLING_TOLERANCE_USD, round(contracted * BILLING_TOLERANCE_PCT, 2))
            if len(invoices) == 1:
                inv = invoices[0]
                invoiced = float(inv["amount_usd"])
                diff = round(invoiced - contracted, 2)
                if diff > tolerance:
                    exceptions.append(
                        {
                            "exception_id": f"EXC-BILL-{inv['invoice_id']}",
                            "order_id": order_id,
                            "exception_type": "BILLING_OVERCHARGE",
                            "carrier": carrier,
                            "customer_tier": tier,
                            "severity": _severity_for("BILLING_OVERCHARGE", tier, diff),
                            "dollar_impact_usd": diff,
                            "exposure_note": (
                                f"Billed ${invoiced:,.2f} vs contracted ${contracted:,.2f} "
                                f"(tolerance ${tolerance:,.2f})"
                            ),
                            "summary": (
                                f"Overcharge of ${diff:,.2f} on {order_id} ({inv['invoice_id']}): billed "
                                f"${invoiced:,.2f} ({inv['original_currency']} {inv['original_amount']:,.2f}) "
                                f"vs contracted ${contracted:,.2f}."
                            ),
                            "evidence": {
                                "billing_kind": "rate_overcharge",
                                "invoice_id": inv["invoice_id"],
                                "invoice_date": inv["invoice_date"],
                                "original_currency": inv["original_currency"],
                                "original_amount": float(inv["original_amount"]),
                                "fx_rate_to_usd": float(inv["fx_rate_to_usd"]),
                                "invoiced_usd": invoiced,
                                "contracted_rate_usd": contracted,
                                "tolerance_usd": tolerance,
                                "overcharge_usd": diff,
                            },
                        }
                    )
            elif len(invoices) > 1:
                primary = invoices[0]
                primary_amt = float(primary["amount_usd"])
                primary_diff = round(primary_amt - contracted, 2)
                if primary_diff > tolerance:
                    exceptions.append(
                        {
                            "exception_id": f"EXC-BILL-{primary['invoice_id']}",
                            "order_id": order_id,
                            "exception_type": "BILLING_OVERCHARGE",
                            "carrier": carrier,
                            "customer_tier": tier,
                            "severity": _severity_for("BILLING_OVERCHARGE", tier, primary_diff),
                            "dollar_impact_usd": primary_diff,
                            "exposure_note": f"Primary invoice exceeds contracted rate by ${primary_diff:,.2f}",
                            "summary": (
                                f"Overcharge of ${primary_diff:,.2f} on {order_id} ({primary['invoice_id']}): "
                                f"billed ${primary_amt:,.2f} vs contracted ${contracted:,.2f}."
                            ),
                            "evidence": {
                                "billing_kind": "rate_overcharge",
                                "invoice_id": primary["invoice_id"],
                                "invoiced_usd": primary_amt,
                                "contracted_rate_usd": contracted,
                                "tolerance_usd": tolerance,
                                "overcharge_usd": primary_diff,
                            },
                        }
                    )
                for dup in invoices[1:]:
                    dup_amt = float(dup["amount_usd"])
                    exceptions.append(
                        {
                            "exception_id": f"EXC-DUP-{dup['invoice_id']}",
                            "order_id": order_id,
                            "exception_type": "BILLING_OVERCHARGE",
                            "carrier": carrier,
                            "customer_tier": tier,
                            "severity": _severity_for("BILLING_OVERCHARGE", tier, dup_amt),
                            "dollar_impact_usd": dup_amt,
                            "exposure_note": f"Duplicate invoice of {primary['invoice_id']} for the same order",
                            "summary": (
                                f"Duplicate invoice {dup['invoice_id']} on {order_id}: billed ${dup_amt:,.2f} "
                                f"in addition to primary invoice {primary['invoice_id']} (${primary_amt:,.2f})."
                            ),
                            "evidence": {
                                "billing_kind": "duplicate_invoice",
                                "primary_invoice_id": primary["invoice_id"],
                                "primary_amount_usd": primary_amt,
                                "duplicate_invoice_id": dup["invoice_id"],
                                "duplicate_amount_usd": dup_amt,
                                "contracted_rate_usd": contracted,
                                "invoiced_usd": round(primary_amt + dup_amt, 2),
                            },
                        }
                    )

        # Persist deterministically: clear & rebuild exceptions table inside one transaction.
        conn.execute("DELETE FROM exceptions")
        conn.executemany(
            """
            INSERT INTO exceptions (
                exception_id, order_id, exception_type, carrier, customer_tier,
                severity, dollar_impact_usd, exposure_note, summary, evidence_json, detected_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    e["exception_id"],
                    e["order_id"],
                    e["exception_type"],
                    e["carrier"],
                    e["customer_tier"],
                    e["severity"],
                    e["dollar_impact_usd"],
                    e["exposure_note"],
                    e["summary"],
                    json.dumps(e["evidence"], ensure_ascii=False),
                    AS_OF_ISO,
                )
                for e in exceptions
            ],
        )
        conn.commit()

    return get_metrics_summary(db_path=db_path)


def get_metrics_summary(db_path: Optional[Path] = None) -> Dict[str, object]:
    """Compute headline KPIs, breakdowns by type and carrier, and top-3 ranked fixes from SQLite."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        total_orders = conn.execute("SELECT COUNT(*) FROM erp_orders").fetchone()[0]
        eligible_sla_orders = conn.execute(
            "SELECT COUNT(*) FROM erp_orders WHERE order_status != 'Cancelled'"
        ).fetchone()[0]
        total_tracking = conn.execute("SELECT COUNT(*) FROM tracking_events").fetchone()[0]
        total_invoices = conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0]
        open_quarantine = conn.execute(
            "SELECT COUNT(*) FROM quarantine_records WHERE status = 'OPEN'"
        ).fetchone()[0]
        replayed_quarantine = conn.execute(
            "SELECT COUNT(*) FROM quarantine_records WHERE status = 'REPLAYED'"
        ).fetchone()[0]

        exc_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM exceptions ORDER BY dollar_impact_usd DESC, exception_id ASC"
            ).fetchall()
        ]

        by_type_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT exception_type,
                       COUNT(*) AS count,
                       ROUND(SUM(dollar_impact_usd), 2) AS total_usd
                FROM exceptions
                GROUP BY exception_type
                ORDER BY total_usd DESC
                """
            ).fetchall()
        ]

        by_carrier_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT carrier,
                       COUNT(*) AS count,
                       ROUND(SUM(dollar_impact_usd), 2) AS total_usd,
                       SUM(CASE WHEN exception_type = 'SLA_BREACH' THEN 1 ELSE 0 END) AS sla_breaches,
                       SUM(CASE WHEN exception_type = 'BILLING_OVERCHARGE' THEN 1 ELSE 0 END) AS overcharges,
                       SUM(CASE WHEN exception_type = 'STALLED_SHIPMENT' THEN 1 ELSE 0 END) AS stalled,
                       SUM(CASE WHEN exception_type = 'ORPHAN_CONFLICT' THEN 1 ELSE 0 END) AS orphans
                FROM exceptions
                GROUP BY carrier
                ORDER BY total_usd DESC
                """
            ).fetchall()
        ]

        by_tier_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT customer_tier,
                       COUNT(*) AS count,
                       ROUND(SUM(dollar_impact_usd), 2) AS total_usd
                FROM exceptions
                GROUP BY customer_tier
                ORDER BY total_usd DESC
                """
            ).fetchall()
        ]

        # Build carrier-by-exception breakdown for accurate heatmap / stacked bars.
        sla_breach_orders = conn.execute(
            "SELECT COUNT(DISTINCT order_id) FROM exceptions WHERE exception_type = 'SLA_BREACH'"
        ).fetchone()[0]
        ent_breaches = conn.execute(
            "SELECT COUNT(DISTINCT order_id) FROM exceptions WHERE exception_type = 'SLA_BREACH' AND customer_tier = 'Enterprise'"
        ).fetchone()[0]
        std_breaches = conn.execute(
            "SELECT COUNT(DISTINCT order_id) FROM exceptions WHERE exception_type = 'SLA_BREACH' AND customer_tier = 'Standard'"
        ).fetchone()[0]
        overcharges_total = conn.execute(
            "SELECT ROUND(COALESCE(SUM(dollar_impact_usd), 0), 2) FROM exceptions WHERE exception_type = 'BILLING_OVERCHARGE'"
        ).fetchone()[0]
        overcharge_count = conn.execute(
            "SELECT COUNT(*) FROM exceptions WHERE exception_type = 'BILLING_OVERCHARGE'"
        ).fetchone()[0]
        total_at_risk = conn.execute(
            "SELECT ROUND(COALESCE(SUM(dollar_impact_usd), 0), 2) FROM exceptions"
        ).fetchone()[0]

    sla_breach_rate = round((sla_breach_orders / eligible_sla_orders) * 100.0, 1) if eligible_sla_orders else 0.0

    # Rank Top 3 Fixes by conservative recoverable monthly dollars.
    type_lookup = {r["exception_type"]: float(r["total_usd"] or 0.0) for r in by_type_rows}
    type_counts = {r["exception_type"]: int(r["count"]) for r in by_type_rows}
    top_carrier = by_carrier_rows[0] if by_carrier_rows else {"carrier": "VORTEX", "total_usd": 0.0, "count": 0}
    top_carrier_name = CARRIER_DISPLAY_NAMES.get(top_carrier["carrier"], top_carrier["carrier"])

    fix_candidates = [
        {
            "fix_key": "SLA_BREACH",
            "title": f"Enforce Enterprise SLA routing & escalation rules (starting with {top_carrier_name})",
            "total_at_risk_usd": round(type_lookup.get("SLA_BREACH", 0.0), 2),
            "recoverable_usd": round(type_lookup.get("SLA_BREACH", 0.0) * RECOVERABILITY_BY_TYPE["SLA_BREACH"], 2),
            "exception_count": type_counts.get("SLA_BREACH", 0),
            "why": f"{sla_breach_orders} breached orders ({ent_breaches} Enterprise, {std_breaches} Standard); {sla_breach_rate:.1f}% breach rate.",
        },
        {
            "fix_key": "BILLING_OVERCHARGE",
            "title": "Block over-rate, duplicate, and cancelled-order invoices before AP payout",
            "total_at_risk_usd": round(type_lookup.get("BILLING_OVERCHARGE", 0.0), 2),
            "recoverable_usd": round(
                type_lookup.get("BILLING_OVERCHARGE", 0.0) * RECOVERABILITY_BY_TYPE["BILLING_OVERCHARGE"], 2
            ),
            "exception_count": type_counts.get("BILLING_OVERCHARGE", 0),
            "why": f"{overcharge_count} billing errors (rate overcharges, duplicates, cancelled-order bills) totaling ${overcharges_total:,.2f}.",
        },
        {
            "fix_key": "STALLED_SHIPMENT",
            "title": "Trigger 48-hour stalled-shipment alerts before promised windows expire",
            "total_at_risk_usd": round(type_lookup.get("STALLED_SHIPMENT", 0.0), 2),
            "recoverable_usd": round(
                type_lookup.get("STALLED_SHIPMENT", 0.0) * RECOVERABILITY_BY_TYPE["STALLED_SHIPMENT"], 2
            ),
            "exception_count": type_counts.get("STALLED_SHIPMENT", 0),
            "why": "Intervening at 48h without a scan prevents in-window orders from turning into Enterprise SLA credits.",
        },
        {
            "fix_key": "ORPHAN_CONFLICT",
            "title": "Hold orphan invoices & block cancelled shipments from carrier dispatch",
            "total_at_risk_usd": round(type_lookup.get("ORPHAN_CONFLICT", 0.0), 2),
            "recoverable_usd": round(
                type_lookup.get("ORPHAN_CONFLICT", 0.0) * RECOVERABILITY_BY_TYPE["ORPHAN_CONFLICT"], 2
            ),
            "exception_count": type_counts.get("ORPHAN_CONFLICT", 0),
            "why": "Unmatched carrier invoices and cancelled-yet-shipped orders create silent payout leakage.",
        },
    ]
    top_3_fixes = sorted(fix_candidates, key=lambda x: x["recoverable_usd"], reverse=True)[:3]

    # Attach human labels to breakdown rows.
    for row in by_type_rows:
        row["label"] = EXCEPTION_LABELS.get(row["exception_type"], row["exception_type"])
    for row in by_carrier_rows:
        row["carrier_name"] = CARRIER_DISPLAY_NAMES.get(row["carrier"], row["carrier"])

    return {
        "as_of_time": AS_OF_ISO,
        "total_orders": total_orders,
        "eligible_sla_orders": eligible_sla_orders,
        "total_tracking_events": total_tracking,
        "total_invoices": total_invoices,
        "total_exceptions": len(exc_rows),
        "total_at_risk_usd": round(float(total_at_risk), 2),
        "sla_breach_orders": sla_breach_orders,
        "enterprise_breaches": ent_breaches,
        "standard_breaches": std_breaches,
        "sla_breach_rate_pct": sla_breach_rate,
        "overcharges_total_usd": round(float(overcharges_total), 2),
        "overcharge_count": overcharge_count,
        "open_quarantine_count": open_quarantine,
        "replayed_quarantine_count": replayed_quarantine,
        "by_type": by_type_rows,
        "by_carrier": by_carrier_rows,
        "by_tier": by_tier_rows,
        "top_3_fixes": top_3_fixes,
        "top_3_exceptions": exc_rows[:3],
    }


def get_order_bundle(order_id: str, db_path: Optional[Path] = None) -> Dict[str, object]:
    """Fetch side-by-side ERP order, chronologically ordered tracking events, invoices, and exceptions."""
    with get_connection(db_path) as conn:
        erp = conn.execute("SELECT * FROM erp_orders WHERE order_id = ?", (order_id,)).fetchone()
        tracking = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM tracking_events WHERE order_id = ? ORDER BY event_timestamp ASC, webhook_received_at ASC",
                (order_id,),
            ).fetchall()
        ]
        invoices = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM invoices WHERE order_id = ? ORDER BY invoice_date ASC, invoice_id ASC",
                (order_id,),
            ).fetchall()
        ]
        exceptions = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM exceptions WHERE order_id = ? ORDER BY dollar_impact_usd DESC",
                (order_id,),
            ).fetchall()
        ]
    return {
        "order_id": order_id,
        "erp_order": dict(erp) if erp else None,
        "tracking_events": tracking,
        "invoices": invoices,
        "exceptions": exceptions,
    }
