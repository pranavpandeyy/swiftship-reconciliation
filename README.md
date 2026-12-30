# SwiftShip Logistics — Reconciliation & Exception Command Center

A Python + SQLite + Streamlit pipeline that connects three messy, disconnected logistics systems (**ERP orders**, **carrier tracking webhooks**, and **billing/invoice ledgers**), calculates every dollar at risk deterministically in code, diagnoses top exceptions with verified emails, and gives operations teams a live dashboard they can act on.

> **Live Dashboard:** Deploy via [Streamlit Community Cloud](https://share.streamlit.io/) (`app.py`) — add your deployed URL here after publishing  
> **Handover Doc for VP of Operations:** [CUSTOMER_HANDOVER.md](CUSTOMER_HANDOVER.md)

---

## What's Inside

### Must-Haves
- **Part A — Safe, Messy Data Ingestion (`src/parsers.py`, `src/ingest.py`):**
  - Deterministic messy seed dataset (`src/seed_data.py` → `data/seed/`): **68 ERP rows** (62 valid, 3 duplicates, 3 bad), **243 tracking webhooks** (222 valid, 18 duplicate `event_id`s, 3 bad), **62 invoices** (56 valid, 3 duplicates, 3 bad).
  - Handles mixed date formats (`YYYY-MM-DD`, `DD/MM/YYYY`, `MM-DD-YYYY`, `Dec 28, 2026`), mixed currencies (`USD`, `EUR`, `GBP`, `INR`), carrier aliases (`VTX`, `vortex_freight`, `Atlas Parcel`, etc.), and out-of-order webhooks.
  - **Idempotent (`INSERT OR IGNORE`):** Loading the same batch twice inserts **0** new records.
  - **Quarantine, don't drop:** Unreadable records land in `quarantine_records` with exact `reason_code` and `reason_detail`.
- **Part B — Reconciliation & Dollar Impact (`src/reconcile.py`):**
  - Fixed-rule SQL/Python matching across all 4 exception types: `SLA_BREACH`, `BILLING_OVERCHARGE`, `STALLED_SHIPMENT`, `ORPHAN_CONFLICT`.
  - **No double-counting:** Stalled shipments that already triggered an `SLA_BREACH` carry `$0.00` incremental exposure (noted transparently).
  - Exact breakdowns by exception type, carrier, and tier, plus **Top 3 Fixes ranked by recoverable dollars**.
- **Part C — Diagnosis & Ready-to-Send Emails (`src/diagnosis.py`):**
  - Plain-English root causes for the top 3 exceptions citing exact order IDs, event IDs, timestamps, and invoiced vs contracted amounts.
  - 2 ready-to-send emails (Carrier Dispute Notice + Customer Update).
  - Automated **grounding verifier** (`verify_grounding`) checks every ID and `$` figure against SQLite.
- **Part D — Customer Handover Pack (`CUSTOMER_HANDOVER.md`):**
  - Plain-English 1.5-page brief for SwiftShip's VP of Operations covering diagnosis, Day 1 vs Weeks 2–4, ops runbook, and 30-day KPIs.

### Stretch Features Included (Zero API Key Required)
1. **Edit & Replay Quarantine Records in the UI** (`Quarantine & Replay` tab) — fix a bad record (e.g., blank carrier on `ORD-1063`), validate, insert into SQLite, re-run reconciliation, and audit-log the replay.
2. **"Simulate Dirty Feed" Button** (sidebar) — pushes a live dirty batch across all 3 systems including **renamed ERP columns** (`shipping_partner`, `delivery_window_end`, `quoted_freight_rate`), duplicate webhooks, an orphan invoice, and bad rows to quarantine.
3. **Approve Dispute / Mark Resolved / Escalate Audit Log** (`src/actions.py`) — persists every action with actor, comment, and UTC timestamp in `exception_actions`.
4. **Optional LLM Diagnosis with Grounding Check & Template Fallback** — set `GEMINI_API_KEY` if you want Gemini rewrites; otherwise it runs cleanly with verified zero-key templates and falls back automatically if an API call fails or mismatches any ID/dollar amount.

---

## Snapshot Metrics (Seed Dataset, As of `2026-12-30T08:00:00Z`)

- **Total $ at Risk:** `$21,720.00` across **40 exceptions**
  - `SLA Breach`: `$13,480.00` (14 orders: 8 Enterprise, 6 Standard — **23.7%** breach rate)
  - `Billing Overcharge`: `$4,212.50` (15 items: rate overcharges, duplicate bills, cancelled-order bills)
  - `Stalled Shipment`: `$2,930.00` (6 alerts, zero double-counting with overdue SLA breaches)
  - `Orphan or Conflict`: `$1,097.50` (5 items)
- **Top Offender Carrier:** Vortex Freight (`$13,727.50` — **63.2%** of dollars at risk)
- **Quarantined Records:** `9` open (3 ERP, 3 tracking, 3 invoices)

---

## Quick Start (Local)

```bash
pip install -r requirements.txt
python3 scripts/generate_report.py   # generates seed data, proves 2x idempotency, prints full report
pytest -v                            # runs all unit & integration tests
streamlit run app.py                 # launches the interactive dashboard
```

---

## Deploy to Streamlit Community Cloud (Free, No Login for Reviewers)

1. Push this repository to a **public** GitHub repo.
2. Go to [share.streamlit.io](https://share.streamlit.io/) and sign in with GitHub.
3. Click **New app** → choose your repo → branch `main` → main file path `app.py`.
4. Click **Deploy** (no secrets or API keys required — `app.py` auto-bootstraps the SQLite DB on first load).
5. Copy the public `https://*.streamlit.app` URL and verify it opens in an **Incognito** window without signing in.

---

## Architecture

```
ERP CSV Export ────────┐
Tracking Webhooks JSON ├──▶ src/parsers.py ──▶ src/ingest.py ──▶ SQLite (swiftship.db)
Billing Ledger JSON ───┘        (FX, dates,       (dedupe +          │
                                 aliases,          quarantine)       ├──▶ src/reconcile.py ──▶ Exceptions + KPIs
                                 col drift)                          ├──▶ src/diagnosis.py ──▶ Diagnoses + Emails + Verifier
                                                                     ├──▶ src/actions.py   ──▶ Audit Log
                                                                     └──▶ app.py           ──▶ Live Streamlit Dashboard
```

---

## Key Business Rules (Single Source of Truth: `src/config.py`)

| Rule | Formula / Threshold |
| --- | --- |
| Reference Clock | `2026-12-30T08:00:00Z` (deterministic snapshot) |
| Enterprise SLA Penalty | `15%` of order value, capped at `$2,500` |
| Standard SLA Penalty | `5%` of order value, capped at `$500` |
| Billing Tolerance | `max($5.00, 2% of contracted rate)` |
| Stalled Threshold | `>48 hours` since latest tracking event while undelivered |
| FX Rates to USD | `USD=1.00`, `EUR=1.08`, `GBP=1.27`, `INR=0.012` |

---

## Live Interview Debug Cheat Sheet

- **Where are duplicates prevented?** `PRIMARY KEY` constraints (`order_id`, `event_id`, `invoice_id`) + `INSERT OR IGNORE` in `src/ingest.py`.
- **Where does a bad record go?** Caught as `ParseError` in `src/ingest.py` → saved to `quarantine_records` with SHA-256 fingerprint so re-loading doesn't duplicate quarantine rows either.
- **How are renamed ERP columns handled?** `resolve_erp_columns()` in `src/parsers.py` maps aliases from `ERP_COLUMN_ALIASES` in `src/config.py` and logs every rename in `ingest_runs.schema_notes`.
- **How do you prevent double-counting?** In `src/reconcile.py`, if an order is already `SLA_BREACH`, its `STALLED_SHIPMENT` alert is raised with `dollar_impact_usd = 0.0` and an explicit note.
- **How do you inspect any single order?** Use `get_order_bundle("ORD-1001")` in Python or select it in the dashboard's side-by-side view.
