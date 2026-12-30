"""Grounded root-cause diagnosis, ready-to-send customer/carrier emails, and verifier.

Every order ID, invoice ID, event ID, and dollar amount is pulled directly from SQLite.
An automated grounding check verifies every ID and dollar token in generated text against
the database snapshot. Optional LLM rewriting is supported if GEMINI_API_KEY is set,
automatically falling back to the verified deterministic template if unavailable or ungrounded.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from src.config import CARRIER_DISPLAY_NAMES, CARRIER_SUPPORT_EMAILS
from src.db import get_connection
from src.reconcile import get_order_bundle


def _fmt_usd(val: float) -> str:
    return f"${val:,.2f}"


def _extract_tokens(text: str) -> Tuple[Set[str], Set[float]]:
    ids = {m.upper() for m in re.findall(r"\b(?:ORD|INV|EVT)-[A-Z0-9\-]+\b", text, flags=re.IGNORECASE)}
    dollar_strs = re.findall(r"\$([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?|[0-9]+(?:\.[0-9]{2})?)(?!\d)", text)
    dollars = {round(float(s.replace(",", "")), 2) for s in dollar_strs}
    return ids, dollars


def verify_grounding(text: str, allowed_ids: Set[str], allowed_dollars: Set[float]) -> Dict[str, object]:
    """Check that every cited order/invoice/event ID and dollar figure exists in the DB facts."""
    found_ids, found_dollars = _extract_tokens(text)
    bad_ids = sorted(found_ids - allowed_ids)
    bad_dollars = sorted(
        val for val in found_dollars if not any(abs(val - ref) < 0.01 for ref in allowed_dollars)
    )
    return {
        "passed": not bad_ids and not bad_dollars,
        "checked_ids": sorted(found_ids),
        "checked_dollars": sorted(found_dollars),
        "mismatched_ids": bad_ids,
        "mismatched_dollars": bad_dollars,
    }


def _collect_order_facts(bundle: Dict[str, object], exc: Dict) -> Tuple[Set[str], Set[float]]:
    ids: Set[str] = {str(exc["order_id"])}
    dollars: Set[float] = {round(float(exc["dollar_impact_usd"]), 2)}

    erp = bundle.get("erp_order")
    if isinstance(erp, dict):
        ids.add(str(erp["order_id"]))
        dollars.add(round(float(erp["order_value_usd"]), 2))
        dollars.add(round(float(erp["contracted_rate_usd"]), 2))

    invs = bundle.get("invoices", [])
    total_inv = 0.0
    if isinstance(invs, list):
        for inv in invs:
            ids.add(str(inv["invoice_id"]))
            amt = round(float(inv["amount_usd"]), 2)
            dollars.add(amt)
            dollars.add(round(float(inv["original_amount"]), 2))
            total_inv += amt
        dollars.add(round(total_inv, 2))

    evs = bundle.get("tracking_events", [])
    if isinstance(evs, list):
        for ev in evs:
            ids.add(str(ev["event_id"]))

    evidence = json.loads(exc["evidence_json"]) if isinstance(exc.get("evidence_json"), str) else exc.get("evidence", {})
    for key in (
        "overcharge_usd",
        "invoiced_usd",
        "contracted_rate_usd",
        "tolerance_usd",
        "penalty_usd",
        "duplicate_amount_usd",
        "primary_amount_usd",
        "total_invoiced_usd",
    ):
        if key in evidence and evidence[key] is not None:
            dollars.add(round(float(evidence[key]), 2))

    return ids, dollars


def _build_template_diagnosis(exc: Dict, bundle: Dict[str, object]) -> str:
    erp = bundle.get("erp_order")
    events = bundle.get("tracking_events", [])
    invoices = bundle.get("invoices", [])
    ev = json.loads(exc["evidence_json"]) if isinstance(exc.get("evidence_json"), str) else exc.get("evidence", {})
    carrier_name = CARRIER_DISPLAY_NAMES.get(exc["carrier"], exc["carrier"])
    order_id = exc["order_id"]

    inv_total = round(sum(float(i["amount_usd"]) for i in invoices), 2) if invoices else 0.0
    inv_ids = ", ".join(i["invoice_id"] for i in invoices) if invoices else "none"
    contracted = float(erp["contracted_rate_usd"]) if erp else 0.0
    first_ev = events[0] if events else None
    last_ev = events[-1] if events else None

    if exc["exception_type"] == "SLA_BREACH":
        promised = ev.get("promised_date", erp["promised_date"] if erp else "N/A")
        if ev.get("sla_kind") == "delivered_late":
            return (
                f"**{order_id}** ({exc['customer_tier']} order with {carrier_name}) missed its promised delivery window "
                f"by **{ev['hours_late']} hours**. ERP promised delivery by `{promised}`, "
                f"the first pickup scan ({first_ev['event_id'] if first_ev else 'N/A'}) occurred at "
                f"`{first_ev['event_timestamp'] if first_ev else 'N/A'}`, and final delivery "
                f"({last_ev['event_id'] if last_ev else 'N/A'}) happened late at `{ev['delivered_at']}`. "
                f"Carrier invoiced **{_fmt_usd(inv_total)}** ({inv_ids}) against a contracted rate of "
                f"**{_fmt_usd(contracted)}**. On an order value of **{_fmt_usd(float(erp['order_value_usd']))}**, "
                f"the {exc['customer_tier']} SLA penalty exposure is **{_fmt_usd(float(exc['dollar_impact_usd']))}**."
            )
        return (
            f"**{order_id}** ({exc['customer_tier']} order with {carrier_name}) is still **undelivered** "
            f"**{ev.get('hours_late', 0)} hours** past its promised window (`{promised}`). "
            f"The last tracking scan ({last_ev['event_id'] if last_ev else 'N/A'}) was `{ev.get('latest_status')}` "
            f"at `{ev.get('latest_event_ts')}`. Carrier has already invoiced **{_fmt_usd(inv_total)}** ({inv_ids}) "
            f"against a contracted rate of **{_fmt_usd(contracted)}**, putting "
            f"**{_fmt_usd(float(exc['dollar_impact_usd']))}** in {exc['customer_tier']} SLA penalties at risk."
        )

    if exc["exception_type"] == "BILLING_OVERCHARGE":
        if ev.get("billing_kind") == "duplicate_invoice":
            primary_amt = float(ev["primary_amount_usd"])
            rate_note = (
                f"matching the **{_fmt_usd(contracted)}** contracted rate"
                if abs(primary_amt - contracted) <= 0.01
                else f"vs. the **{_fmt_usd(contracted)}** contracted rate"
            )
            return (
                f"**{order_id}** ({carrier_name}) was **billed twice**. Primary invoice "
                f"`{ev['primary_invoice_id']}` charged **{_fmt_usd(primary_amt)}** "
                f"({rate_note}), and duplicate invoice "
                f"`{ev['duplicate_invoice_id']}` charged an extra **{_fmt_usd(float(ev['duplicate_amount_usd']))}**. "
                f"Total invoiced is **{_fmt_usd(inv_total)}** against contracted **{_fmt_usd(contracted)}**."
            )
        if ev.get("billing_kind") == "cancelled_order_billed":
            return (
                f"**{order_id}** ({carrier_name}) is marked **Cancelled** in ERP, yet invoice(s) `{inv_ids}` "
                f"billed **{_fmt_usd(inv_total)}** against an expected contracted charge of **$0.00**. "
                f"Full **{_fmt_usd(float(exc['dollar_impact_usd']))}** should be disputed."
            )
        return (
            f"**{order_id}** ({carrier_name}) was overbilled via invoice `{ev.get('invoice_id', inv_ids)}`: "
            f"invoiced **{_fmt_usd(float(ev.get('invoiced_usd', inv_total)))}** against a contracted rate of "
            f"**{_fmt_usd(contracted)}**, creating an overcharge of **{_fmt_usd(float(exc['dollar_impact_usd']))}** "
            f"(above the **{_fmt_usd(float(ev.get('tolerance_usd', 5.0)))}** tolerance)."
        )

    if exc["exception_type"] == "STALLED_SHIPMENT":
        return (
            f"**{order_id}** ({exc['customer_tier']} order with {carrier_name}) has had **no tracking scan for "
            f"{ev.get('hours_since_update')} hours** since `{ev.get('latest_status')}` at `{ev.get('latest_event_ts')}` "
            f"({ev.get('location', 'unknown hub')}). Promised delivery is `{ev.get('promised_date')}`. "
            f"Current dollar exposure attributed here is **{_fmt_usd(float(exc['dollar_impact_usd']))}** "
            f"({exc['exposure_note']})."
        )

    return (
        f"**{order_id}** ({carrier_name}) has a cross-system conflict: {exc['summary']} "
        f"Total billed across `{inv_ids}` is **{_fmt_usd(inv_total)}** with no valid ERP rate agreement on file "
        f"(disputed exposure: **{_fmt_usd(float(exc['dollar_impact_usd']))}**)."
    )


def _try_gemini_rewrite(prompt: str) -> Optional[str]:
    """Optional Gemini rewrite if GEMINI_API_KEY is configured in environment."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={api_key}"
    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 280},
        }
    ).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except (urllib.error.URLError, KeyError, IndexError, TimeoutError, ValueError):
        return None


def diagnose_exception(exc: Dict, bundle: Dict[str, object], use_llm: bool = False) -> Dict[str, object]:
    """Return plain-English root cause + strict grounding verification report."""
    allowed_ids, allowed_dollars = _collect_order_facts(bundle, exc)
    template_text = _build_template_diagnosis(exc, bundle)
    mode = "Verified Template (Zero-Key)"
    final_text = template_text

    if use_llm:
        prompt = (
            "Rewrite the following logistics exception diagnosis for a VP of Operations in plain English. "
            "Keep EVERY order ID, invoice ID, event ID, timestamp, and dollar figure EXACTLY identical:\n\n"
            f"{template_text}"
        )
        llm_text = _try_gemini_rewrite(prompt)
        if llm_text:
            check = verify_grounding(llm_text, allowed_ids, allowed_dollars)
            if check["passed"]:
                final_text = llm_text
                mode = "LLM (Gemini) — Grounding Passed"
            else:
                mode = "Template Fallback (LLM failed grounding check)"
        else:
            mode = "Template Fallback (No API key or LLM unavailable)"

    verification = verify_grounding(final_text, allowed_ids, allowed_dollars)
    return {
        "exception_id": exc["exception_id"],
        "order_id": exc["order_id"],
        "mode": mode,
        "text": final_text,
        "grounding": verification,
    }


def get_top_3_diagnoses(db_path: Optional[Path] = None, use_llm: bool = False) -> List[Dict[str, object]]:
    with get_connection(db_path) as conn:
        top_excs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM exceptions ORDER BY dollar_impact_usd DESC, exception_id ASC LIMIT 3"
            ).fetchall()
        ]
    results = []
    for exc in top_excs:
        bundle = get_order_bundle(exc["order_id"], db_path=db_path)
        diag = diagnose_exception(exc, bundle, use_llm=use_llm)
        diag["dollar_impact_usd"] = float(exc["dollar_impact_usd"])
        diag["exception_type"] = exc["exception_type"]
        diag["carrier"] = exc["carrier"]
        diag["customer_tier"] = exc["customer_tier"]
        results.append(diag)
    return results


def generate_ready_to_send_emails(db_path: Optional[Path] = None) -> Dict[str, Dict[str, object]]:
    """Build 2 grounded, ready-to-send emails directly from live SQLite records:
    1. Carrier Dispute Notice (top billing overcharge or duplicate invoice)
    2. Customer Update (top Enterprise SLA breach)
    """
    with get_connection(db_path) as conn:
        # Pick the highest-dollar billing overcharge / duplicate for carrier dispute email.
        bill_exc = conn.execute(
            """
            SELECT * FROM exceptions
            WHERE exception_type = 'BILLING_OVERCHARGE'
            ORDER BY dollar_impact_usd DESC, exception_id ASC
            LIMIT 1
            """
        ).fetchone()
        # Pick the highest-dollar SLA breach for customer update email.
        sla_exc = conn.execute(
            """
            SELECT * FROM exceptions
            WHERE exception_type = 'SLA_BREACH'
            ORDER BY dollar_impact_usd DESC, exception_id ASC
            LIMIT 1
            """
        ).fetchone()

    emails: Dict[str, Dict[str, object]] = {}

    if bill_exc:
        exc = dict(bill_exc)
        bundle = get_order_bundle(exc["order_id"], db_path=db_path)
        erp = bundle.get("erp_order")
        invoices = bundle.get("invoices", [])
        ev = json.loads(exc["evidence_json"])
        carrier_name = CARRIER_DISPLAY_NAMES.get(exc["carrier"], exc["carrier"])
        recipient = CARRIER_SUPPORT_EMAILS.get(exc["carrier"], "billing@carrier.example.com")
        inv_ids = ", ".join(i["invoice_id"] for i in invoices)
        inv_total = round(sum(float(i["amount_usd"]) for i in invoices), 2)
        contracted = float(erp["contracted_rate_usd"]) if erp else 0.0
        dispute_amt = float(exc["dollar_impact_usd"])

        if ev.get("billing_kind") == "duplicate_invoice":
            reason_line = (
                f"Invoice {ev['duplicate_invoice_id']} ({_fmt_usd(float(ev['duplicate_amount_usd']))}) "
                f"duplicates primary invoice {ev['primary_invoice_id']} ({_fmt_usd(float(ev['primary_amount_usd']))}) "
                f"for the same shipment {exc['order_id']}."
            )
        elif ev.get("billing_kind") == "cancelled_order_billed":
            reason_line = (
                f"Order {exc['order_id']} was cancelled in our ERP prior to dispatch, yet invoice(s) "
                f"{inv_ids} billed {_fmt_usd(inv_total)}."
            )
        else:
            reason_line = (
                f"Invoice {ev.get('invoice_id', inv_ids)} billed {_fmt_usd(inv_total)} against our "
                f"contracted rate of {_fmt_usd(contracted)} for {exc['order_id']}."
            )

        if ev.get("billing_kind") == "cancelled_order_billed":
            rate_line = f"Original quoted rate: {_fmt_usd(contracted)} (expected charge for cancelled order: $0.00)"
        else:
            rate_line = f"Contracted rate: {_fmt_usd(contracted)}"

        body = (
            f"Hello {carrier_name} Billing Team,\n\n"
            f"During our automated shipment and invoice reconciliation, SwiftShip Logistics flagged a billing "
            f"discrepancy on order {exc['order_id']} (invoice reference: {inv_ids}).\n\n"
            f"Issue: {reason_line}\n"
            f"{rate_line}\n"
            f"Total invoiced: {_fmt_usd(inv_total)}\n"
            f"Requested credit / dispute amount: {_fmt_usd(dispute_amt)}\n\n"
            f"Please issue a credit memo for {_fmt_usd(dispute_amt)} or send itemized rate backup within "
            f"5 business days so we can close this item before our next payment run.\n\n"
            f"Best regards,\n"
            f"Operations & Billing Reconciliation Team\n"
            f"SwiftShip Logistics"
        )
        allowed_ids, allowed_dollars = _collect_order_facts(bundle, exc)
        allowed_dollars.add(round(dispute_amt, 2))
        allowed_dollars.add(0.0)
        emails["carrier_dispute"] = {
            "to": recipient,
            "subject": f"Dispute Notice: {_fmt_usd(dispute_amt)} Billing Discrepancy on {exc['order_id']} ({inv_ids})",
            "body": body,
            "order_id": exc["order_id"],
            "exception_id": exc["exception_id"],
            "grounding": verify_grounding(body, allowed_ids, allowed_dollars),
        }

    if sla_exc:
        exc = dict(sla_exc)
        bundle = get_order_bundle(exc["order_id"], db_path=db_path)
        erp = bundle.get("erp_order") or {}
        events = bundle.get("tracking_events", [])
        ev = json.loads(exc["evidence_json"])
        carrier_name = CARRIER_DISPLAY_NAMES.get(exc["carrier"], exc["carrier"])
        customer_name = erp.get("customer_name", "Valued Customer")
        promised = ev.get("promised_date", erp.get("promised_date", "N/A"))
        last_ev = events[-1] if events else None
        sla_credit = float(exc["dollar_impact_usd"])

        if ev.get("sla_kind") == "delivered_late":
            status_line = (
                f"Order {exc['order_id']} was delivered at {ev['delivered_at']} "
                f"(scan {last_ev['event_id'] if last_ev else 'N/A'}), which was {ev['hours_late']} hours "
                f"after the promised delivery window of {promised}."
            )
            next_step = (
                f"We have logged a carrier performance review with {carrier_name} and initiated a "
                f"proactive SLA service credit review of {_fmt_usd(sla_credit)} on your account."
            )
        else:
            status_line = (
                f"Order {exc['order_id']} has passed its promised delivery window of {promised} by "
                f"{ev.get('hours_late', 0)} hours. The latest carrier scan "
                f"({last_ev['event_id'] if last_ev else 'N/A'}) shows {ev.get('latest_status')} at {ev.get('latest_event_ts')}."
            )
            next_step = (
                f"Our operations team has escalated {exc['order_id']} directly with {carrier_name} for priority "
                f"recovery and will send your next update within 4 hours. We have also reserved "
                f"{_fmt_usd(sla_credit)} in {exc['customer_tier']} SLA credit protection for your account."
            )

        body = (
            f"Hi {customer_name} Team,\n\n"
            f"We are writing to share a transparent update on your {exc['customer_tier']} shipment {exc['order_id']}.\n\n"
            f"What happened: {status_line}\n"
            f"What we are doing next: {next_step}\n\n"
            f"You do not need to file a separate ticket — your dedicated SwiftShip account contact is tracking "
            f"this directly and will confirm resolution as soon as the carrier closes the loop.\n\n"
            f"Thank you for your patience,\n"
            f"Customer Operations\n"
            f"SwiftShip Logistics"
        )
        allowed_ids, allowed_dollars = _collect_order_facts(bundle, exc)
        emails["customer_update"] = {
            "to": f"ops@{customer_name.lower().replace(' ', '')}.example.com",
            "subject": f"Shipment Update & SLA Action Plan: Order {exc['order_id']}",
            "body": body,
            "order_id": exc["order_id"],
            "exception_id": exc["exception_id"],
            "grounding": verify_grounding(body, allowed_ids, allowed_dollars),
        }

    return emails
