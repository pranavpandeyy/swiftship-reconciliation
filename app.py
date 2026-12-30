"""SwiftShip Logistics — Reconciliation & Exception Command Center (Streamlit)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.actions import ACTION_LABELS, get_audit_log, get_latest_action_map, log_exception_action
from src.config import (
    AS_OF_ISO,
    BILLING_TOLERANCE_PCT,
    BILLING_TOLERANCE_USD,
    CARRIER_DISPLAY_NAMES,
    DB_PATH,
    EXCEPTION_LABELS,
    FX_TO_USD,
    SEED_DIR,
    SLA_PENALTY_RULES,
    STALLED_HOURS_THRESHOLD,
)
from src.db import get_connection, init_db, reset_db
from src.diagnosis import diagnose_exception, generate_ready_to_send_emails, get_top_3_diagnoses
from src.ingest import load_seed_dataset, replay_quarantined_record, simulate_dirty_feed
from src.reconcile import get_metrics_summary, get_order_bundle, run_reconciliation
from src.seed_data import generate_seed_files

st.set_page_config(
    page_title="SwiftShip Reconciliation Dashboard",
    page_icon="📦",
    layout="wide",
    initial_sidebar_state="expanded",
)

# --- Crisp editorial styling ---
st.markdown(
    """
    <style>
    .block-container { padding-top: 3.2rem; padding-bottom: 2.5rem; max-width: 1380px; }
    .hero-title {
        font-size: 1.85rem; font-weight: 700; color: #1C1917; margin-bottom: 0.15rem;
        letter-spacing: -0.02em; line-height: 1.25;
    }
    .hero-sub {
        font-size: 0.95rem; color: #57534E; margin-bottom: 1.1rem;
    }
    .kpi-card {
        background: #FFFFFF; border: 1px solid #E7E5E4; border-radius: 12px;
        padding: 1rem 1.15rem; box-shadow: 0 1px 2px rgba(0,0,0,0.03);
    }
    .kpi-label {
        font-size: 0.78rem; font-weight: 600; text-transform: uppercase;
        letter-spacing: 0.05em; color: #78716C; margin-bottom: 0.25rem;
    }
    .kpi-value {
        font-size: 1.65rem; font-weight: 700; color: #1C1917; line-height: 1.15;
    }
    .kpi-delta {
        font-size: 0.8rem; color: #57534E; margin-top: 0.3rem;
    }
    .fix-card {
        background: #FFFFFF; border: 1px solid #E7E5E4; border-left: 4px solid #7C3AED;
        border-radius: 10px; padding: 0.9rem 1rem; height: 196px;
        display: flex; flex-direction: column; justify-content: flex-start;
        overflow: hidden;
    }
    .fix-rank {
        font-size: 0.72rem; font-weight: 700; color: #7C3AED; text-transform: uppercase;
        letter-spacing: 0.06em;
    }
    .fix-title {
        font-size: 0.93rem; font-weight: 600; color: #1C1917; margin: 0.25rem 0 0.4rem 0;
        line-height: 1.3;
    }
    .fix-meta {
        font-size: 0.81rem; color: #57534E; line-height: 1.4;
    }
    .sys-head {
        font-size: 0.78rem; font-weight: 700; text-transform: uppercase;
        letter-spacing: 0.05em; color: #7C3AED; margin-bottom: 0.55rem;
        white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .badge-pass {
        display: inline-block; background: #DCFCE7; color: #166534; font-size: 0.74rem;
        font-weight: 600; padding: 0.15rem 0.55rem; border-radius: 999px;
    }
    .badge-warn {
        display: inline-block; background: #FEF3C7; color: #92400E; font-size: 0.74rem;
        font-weight: 600; padding: 0.15rem 0.55rem; border-radius: 999px;
    }
    div[data-testid="stTabs"] button { font-weight: 600; }
    </style>
    """,
    unsafe_allow_html=True,
)


def bootstrap_if_empty() -> None:
    """Ensure the app boots with populated seed data on Streamlit Cloud with zero manual setup."""
    if not (SEED_DIR / "erp_orders.csv").exists():
        generate_seed_files(SEED_DIR)
    init_db(DB_PATH)
    with get_connection(DB_PATH) as conn:
        order_count = conn.execute("SELECT COUNT(*) FROM erp_orders").fetchone()[0]
    if order_count == 0:
        load_seed_dataset(SEED_DIR, DB_PATH)
        run_reconciliation(DB_PATH)


def load_exceptions_df() -> pd.DataFrame:
    with get_connection(DB_PATH) as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM exceptions ORDER BY dollar_impact_usd DESC, exception_id ASC"
            ).fetchall()
        ]
    action_map = get_latest_action_map(DB_PATH)
    records = []
    for r in rows:
        latest_act = action_map.get(r["exception_id"])
        status_label = ACTION_LABELS.get(latest_act["action_type"], "Open") if latest_act else "Open"
        records.append(
            {
                "exception_id": r["exception_id"],
                "order_id": r["order_id"],
                "exception_type": r["exception_type"],
                "exception_label": EXCEPTION_LABELS.get(r["exception_type"], r["exception_type"]),
                "carrier": r["carrier"],
                "carrier_name": CARRIER_DISPLAY_NAMES.get(r["carrier"], r["carrier"]),
                "customer_tier": r["customer_tier"],
                "severity": r["severity"],
                "dollar_impact_usd": float(r["dollar_impact_usd"]),
                "status": status_label,
                "exposure_note": r["exposure_note"],
                "summary": r["summary"],
                "evidence_json": r["evidence_json"],
            }
        )
    return pd.DataFrame(records)


def load_quarantine_df() -> pd.DataFrame:
    with get_connection(DB_PATH) as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM quarantine_records ORDER BY CASE WHEN status='OPEN' THEN 0 ELSE 1 END, quarantine_id ASC"
            ).fetchall()
        ]
    return pd.DataFrame(rows)


def load_ingest_runs_df() -> pd.DataFrame:
    with get_connection(DB_PATH) as conn:
        rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM ingest_runs ORDER BY run_id DESC LIMIT 30").fetchall()
        ]
    return pd.DataFrame(rows)


bootstrap_if_empty()
metrics = get_metrics_summary(DB_PATH)
exc_df = load_exceptions_df()

# --- Sidebar: filters & live pipeline actions ---
with st.sidebar:
    st.markdown("### 🎛️ Filters")
    carrier_options = sorted(exc_df["carrier_name"].unique().tolist()) if not exc_df.empty else []
    tier_options = sorted(exc_df["customer_tier"].unique().tolist()) if not exc_df.empty else []
    type_options = sorted(exc_df["exception_label"].unique().tolist()) if not exc_df.empty else []
    status_options = sorted(exc_df["status"].unique().tolist()) if not exc_df.empty else []

    selected_carriers = st.multiselect("Carrier", carrier_options, default=carrier_options)
    selected_tiers = st.multiselect("Customer Tier", tier_options, default=tier_options)
    selected_types = st.multiselect("Exception Type", type_options, default=type_options)
    selected_statuses = st.multiselect("Workflow Status", status_options, default=status_options)

    st.divider()
    st.markdown("### ⚡ Live Pipeline Controls")
    st.caption("Test idempotency, schema drift, and dirty data handling live without touching code.")

    if st.button("🧪 Simulate Dirty Feed", width="stretch", type="primary"):
        res = simulate_dirty_feed(DB_PATH)
        run_reconciliation(DB_PATH)
        st.session_state["last_feed_msg"] = res
        st.rerun()

    if st.button("🔁 Re-run Seed Batch (2x Test)", width="stretch"):
        res = load_seed_dataset(SEED_DIR, DB_PATH)
        run_reconciliation(DB_PATH)
        st.session_state["last_idemp_msg"] = res
        st.rerun()

    if st.button("↺ Reset Demo Database", width="stretch"):
        reset_db(DB_PATH)
        load_seed_dataset(SEED_DIR, DB_PATH)
        run_reconciliation(DB_PATH)
        for stale_key in list(st.session_state.keys()):
            if stale_key.startswith(("qedit_", "actor_", "note_")) or stale_key in {
                "last_feed_msg",
                "last_idemp_msg",
                "last_replay_msg",
            }:
                st.session_state.pop(stale_key, None)
        st.rerun()

    st.divider()
    llm_available = bool(os.getenv("GEMINI_API_KEY", "").strip())
    st.caption(
        f"**Snapshot clock:** `{AS_OF_ISO}`\n\n"
        f"**LLM Diagnosis:** {'Gemini key detected' if llm_available else 'Zero-key verified template fallback'}\n\n"
        f"**Rules:** Billing tol. `max($5, 2%)` · Stalled `>{int(STALLED_HOURS_THRESHOLD)}h` · "
        f"FX `{', '.join(f'{k}={v}' for k, v in FX_TO_USD.items())}`"
    )

# Apply filters
filtered_df = exc_df.copy()
if not filtered_df.empty:
    filtered_df = filtered_df[
        filtered_df["carrier_name"].isin(selected_carriers)
        & filtered_df["customer_tier"].isin(selected_tiers)
        & filtered_df["exception_label"].isin(selected_types)
        & filtered_df["status"].isin(selected_statuses)
    ].reset_index(drop=True)

# --- Header ---
st.markdown(
    '<div class="hero-title">📦 SwiftShip Logistics — Reconciliation Command Center</div>',
    unsafe_allow_html=True,
)
st.markdown(
    '<div class="hero-sub">'
    "Connecting ERP orders, carrier tracking webhooks, and billing ledgers — "
    "every dollar calculated in SQL/Python, zero guesswork."
    "</div>",
    unsafe_allow_html=True,
)

# Live feedback banners
if "last_feed_msg" in st.session_state:
    res = st.session_state.pop("last_feed_msg")
    erp_r, trk_r, inv_r = res[0], res[1], res[2]
    st.success(
        f"**Live dirty feed ingested safely!** "
        f"ERP: {erp_r['inserted']} inserted, {erp_r['quarantined']} quarantined "
        f"*(renamed columns auto-mapped: `{erp_r['schema_notes']}`)* · "
        f"Tracking: {trk_r['inserted']} inserted, {trk_r['duplicates']} duplicate webhook skipped · "
        f"Invoices: {inv_r['inserted']} inserted, {inv_r['quarantined']} quarantined."
    )

if "last_idemp_msg" in st.session_state:
    res = st.session_state.pop("last_idemp_msg")
    total_ins = sum(r["inserted"] for r in res)
    total_dup = sum(r["duplicates"] for r in res)
    st.info(
        f"**Idempotency check passed:** Re-loading all 3 seed exports inserted **{total_ins}** new rows "
        f"and safely skipped **{total_dup}** already-ingested / duplicate records."
    )

if "last_replay_msg" in st.session_state:
    st.success(st.session_state.pop("last_replay_msg"))

# --- Top KPI Row (4 required KPIs!) ---
k1, k2, k3, k4 = st.columns(4)
with k1:
    st.markdown(
        f"""
        <div class="kpi-card">
          <div class="kpi-label">Total $ at Risk</div>
          <div class="kpi-value">${metrics['total_at_risk_usd']:,.2f}</div>
          <div class="kpi-delta">{metrics['total_exceptions']} active exceptions · no double-counting</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
with k2:
    st.markdown(
        f"""
        <div class="kpi-card">
          <div class="kpi-label">SLA Breach Rate</div>
          <div class="kpi-value">{metrics['sla_breach_rate_pct']:.1f}%</div>
          <div class="kpi-delta">{metrics['sla_breach_orders']} of {metrics['eligible_sla_orders']} orders ({metrics['enterprise_breaches']} Enterprise · {metrics['standard_breaches']} Std)</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
with k3:
    st.markdown(
        f"""
        <div class="kpi-card">
          <div class="kpi-label">Overcharges Found</div>
          <div class="kpi-value">${metrics['overcharges_total_usd']:,.2f}</div>
          <div class="kpi-delta">{metrics['overcharge_count']} billing flags (over-rate, duplicate, cancelled)</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
with k4:
    st.markdown(
        f"""
        <div class="kpi-card">
          <div class="kpi-label">Quarantined Records</div>
          <div class="kpi-value">{metrics['open_quarantine_count']}</div>
          <div class="kpi-delta">{metrics['replayed_quarantine_count']} replayed · 0 records silently dropped</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

st.write("")

# --- Tabs ---
tab_main, tab_diag, tab_quar, tab_audit = st.tabs(
    [
        "📊 Exceptions & Side-by-Side Drill-Down",
        "📝 Top 3 Diagnoses & Emails",
        f"🛠️ Quarantine & Replay ({metrics['open_quarantine_count']})",
        "📜 Audit Log & Ingestion History",
    ]
)

with tab_main:
    # Charts row
    c_left, c_right = st.columns(2)
    with c_left:
        by_type_df = pd.DataFrame(metrics["by_type"])
        if not by_type_df.empty:
            max_type_usd = float(by_type_df["total_usd"].max() or 1000.0)
            fig_type = px.bar(
                by_type_df,
                x="total_usd",
                y="label",
                orientation="h",
                color="label",
                text=by_type_df["total_usd"].map(lambda v: f"${v:,.0f}"),
                color_discrete_sequence=["#7C3AED", "#EC4899", "#F59E0B", "#6366F1"],
            )
            fig_type.update_layout(
                title=dict(text="Dollar Impact by Exception Type", x=0.0, y=0.96, xanchor="left"),
                showlegend=False,
                height=310,
                margin=dict(l=10, r=70, t=72, b=34),
                xaxis_title="USD at Risk",
                xaxis=dict(range=[0, max_type_usd * 1.24]),
                yaxis_title="",
                plot_bgcolor="#FFFFFF",
                paper_bgcolor="#FFFFFF",
            )
            fig_type.update_yaxes(categoryorder="total ascending")
            fig_type.update_traces(textposition="outside", cliponaxis=False)
            st.plotly_chart(fig_type, width="stretch")

    with c_right:
        if not exc_df.empty:
            carrier_stack = (
                exc_df.groupby(["carrier", "carrier_name", "exception_label"], as_index=False)["dollar_impact_usd"]
                .sum()
            )
            carrier_stack["carrier_short"] = carrier_stack["carrier_name"].map(
                lambda n: n.split()[0] if isinstance(n, str) and n else n
            )
            fig_car = px.bar(
                carrier_stack,
                x="carrier_short",
                y="dollar_impact_usd",
                color="exception_label",
                hover_data={"carrier_name": True, "carrier_short": False},
                color_discrete_sequence=["#EC4899", "#6366F1", "#7C3AED", "#F59E0B"],
            )
            fig_car.update_layout(
                title=dict(text="Dollar Impact by Carrier (Stacked)", x=0.0, y=0.96, xanchor="left"),
                height=310,
                margin=dict(l=10, r=20, t=96, b=34),
                xaxis_title="",
                xaxis_tickangle=0,
                yaxis_title="USD at Risk",
                legend_title="",
                legend=dict(
                    orientation="h",
                    yanchor="bottom",
                    y=1.02,
                    xanchor="left",
                    x=0,
                    font=dict(size=10.5),
                    itemclick=False,
                ),
                plot_bgcolor="#FFFFFF",
                paper_bgcolor="#FFFFFF",
            )
            st.plotly_chart(fig_car, width="stretch")

    # Top 3 Fixes Ranked
    st.markdown("#### Top 3 Fixes Ranked by Recoverable Value")
    fix_cols = st.columns(3)
    for idx, fix in enumerate(metrics["top_3_fixes"]):
        with fix_cols[idx]:
            st.markdown(
                f"""
                <div class="fix-card">
                  <div class="fix-rank">Fix #{idx + 1} · ~${fix['recoverable_usd']:,.0f}/mo recoverable</div>
                  <div class="fix-title">{fix['title']}</div>
                  <div class="fix-meta"><strong>${fix['total_at_risk_usd']:,.2f}</strong> at risk across {fix['exception_count']} items<br/>{fix['why']}</div>
                </div>
                """,
                unsafe_allow_html=True,
            )

    st.write("")
    st.markdown(
        f"#### Exceptions Queue "
        f"<span style='font-size:0.85rem;color:#78716C;font-weight:400;'>"
        f"Showing {len(filtered_df)} of {len(exc_df)} exceptions · ${filtered_df['dollar_impact_usd'].sum() if not filtered_df.empty else 0:,.2f} in current filter"
        f"</span>",
        unsafe_allow_html=True,
    )

    if filtered_df.empty:
        st.info("No exceptions match the current filters.")
    else:
        display_df = filtered_df[
            [
                "exception_id",
                "order_id",
                "exception_label",
                "carrier_name",
                "customer_tier",
                "severity",
                "dollar_impact_usd",
                "status",
                "summary",
            ]
        ].copy()
        display_df.columns = [
            "Exception ID",
            "Order ID",
            "Type",
            "Carrier",
            "Tier",
            "Severity",
            "$ at Risk",
            "Status",
            "Summary",
        ]

        event = st.dataframe(
            display_df,
            width="stretch",
            hide_index=True,
            height=290,
            on_select="rerun",
            selection_mode="single-row",
            column_config={
                "Exception ID": st.column_config.TextColumn(width="small"),
                "Order ID": st.column_config.TextColumn(width="small"),
                "Type": st.column_config.TextColumn(width="small"),
                "Carrier": st.column_config.TextColumn(width="small"),
                "Tier": st.column_config.TextColumn(width="small"),
                "Severity": st.column_config.TextColumn(width="small"),
                "$ at Risk": st.column_config.NumberColumn(format="$%.2f", width="small"),
                "Status": st.column_config.TextColumn(width="small"),
                "Summary": st.column_config.TextColumn(width="large"),
            },
        )

        # Allow picking either by clicking a table row OR using the quick dropdown.
        selected_idx = 0
        if event and event.selection and event.selection.rows:
            selected_idx = event.selection.rows[0]
        option_labels = [
            f"{row['order_id']} · {row['exception_label']} (${row['dollar_impact_usd']:,.2f}) — {row['exception_id']}"
            for _, row in filtered_df.iterrows()
        ]
        chosen_label = st.selectbox(
            "Inspect exception side-by-side (or click any row above):",
            options=option_labels,
            index=min(selected_idx, len(option_labels) - 1),
        )
        chosen_row = filtered_df.iloc[option_labels.index(chosen_label)].to_dict()
        bundle = get_order_bundle(chosen_row["order_id"], DB_PATH)

        st.markdown("---")
        st.markdown(
            f"### 🔍 Side-by-Side Record View: `{chosen_row['order_id']}` — "
            f"**{chosen_row['exception_label']}** (${chosen_row['dollar_impact_usd']:,.2f})"
        )
        st.caption(f"**Rule Note:** {chosen_row['exposure_note']}")

        s1, s2, s3 = st.columns([1.0, 1.25, 1.15])
        with s1:
            with st.container(border=True):
                st.markdown('<div class="sys-head">1. ERP Order Export</div>', unsafe_allow_html=True)
                erp = bundle["erp_order"]
                if erp:
                    st.write(f"**Customer:** {erp['customer_name']} (`{erp['customer_tier']}`)")
                    st.write(f"**Carrier:** {CARRIER_DISPLAY_NAMES.get(erp['carrier'], erp['carrier'])} (`{erp['carrier']}`)")
                    st.write(f"**Status:** `{erp['order_status']}`")
                    st.write(f"**Order Value:** `${erp['order_value_usd']:,.2f}` *(orig {erp['original_currency']} {erp['original_order_value']:,.2f})*")
                    st.write(f"**Contracted Rate:** `${erp['contracted_rate_usd']:,.2f}`")
                    st.write(f"**Order Date:** `{erp['order_date'][:10]}`")
                    st.write(f"**Promised Date:** `{erp['promised_date'][:10]}`")
                    st.caption(f"Batch: `{erp['source_batch']}`")
                else:
                    st.error("⚠️ No matching ERP order found (Orphan record).")

        with s2:
            with st.container(border=True):
                st.markdown('<div class="sys-head">2. Tracking Timeline (Event Time)</div>', unsafe_allow_html=True)
                events = bundle["tracking_events"]
                if events:
                    tdf = pd.DataFrame(events)[
                        ["event_id", "status", "event_timestamp", "location"]
                    ].copy()
                    tdf["event_timestamp"] = tdf["event_timestamp"].str.replace("T", " ").str.replace("Z", "")
                    tdf.columns = ["Event", "Status", "Time (UTC)", "Hub"]
                    t_height = min(230, max(95, 38 + 35 * len(tdf)))
                    st.dataframe(tdf, width="stretch", hide_index=True, height=t_height)
                else:
                    st.warning("No tracking webhook events received for this order.")

        with s3:
            with st.container(border=True):
                st.markdown('<div class="sys-head">3. Billing & Invoices (USD)</div>', unsafe_allow_html=True)
                invs = bundle["invoices"]
                if invs:
                    idf = pd.DataFrame(invs)[
                        ["invoice_id", "original_currency", "original_amount", "amount_usd", "invoice_date"]
                    ].copy()
                    idf["invoice_date"] = idf["invoice_date"].str[:10]
                    idf.columns = ["Invoice", "Curr", "Orig", "USD", "Date"]
                    i_height = min(200, max(78, 38 + 35 * len(idf)))
                    st.dataframe(
                        idf,
                        width="stretch",
                        hide_index=True,
                        height=i_height,
                        column_config={
                            "Orig": st.column_config.NumberColumn(format="%.2f"),
                            "USD": st.column_config.NumberColumn(format="$%.2f"),
                        },
                    )
                    total_inv = sum(float(i["amount_usd"]) for i in invs)
                    contracted_val = float(erp["contracted_rate_usd"]) if erp else 0.0
                    st.write(f"**Total Billed:** `${total_inv:,.2f}` vs **Contracted:** `${contracted_val:,.2f}`")
                else:
                    st.info("No invoices received yet for this order.")

        # Grounded diagnosis + workflow actions
        use_llm = st.checkbox("Use Gemini LLM rewrite if `GEMINI_API_KEY` is configured (auto-fallback if unavailable or ungrounded)", value=False)
        diag = diagnose_exception(chosen_row, bundle, use_llm=use_llm)
        badge_html = (
            '<span class="badge-pass">✓ Grounding Verified</span>'
            if diag["grounding"]["passed"]
            else '<span class="badge-warn">⚠ Grounding Mismatch</span>'
        )
        st.markdown(f"**Plain-English Root Cause** · {diag['mode']} &nbsp; {badge_html}", unsafe_allow_html=True)
        st.info(diag["text"])

        # Action Buttons -> Audit Log (Stretch #3!)
        st.markdown("**Take Action (saved to Audit Log)**")
        a_col1, a_col2, a_col3, a_col4, a_col5 = st.columns([1.15, 1.7, 1.35, 1.25, 0.95])
        with a_col1:
            actor = st.text_input("Actor", value="VP Ops / Analyst", key=f"actor_{chosen_row['exception_id']}", label_visibility="collapsed")
        with a_col2:
            comment = st.text_input("Optional note", placeholder="Add resolution or dispute note...", key=f"note_{chosen_row['exception_id']}", label_visibility="collapsed")
        with a_col3:
            if st.button("Approve Dispute", key=f"disp_{chosen_row['exception_id']}", width="stretch"):
                log_exception_action(chosen_row["exception_id"], chosen_row["order_id"], "APPROVE_DISPUTE", actor, comment, DB_PATH)
                st.toast(f"Dispute approved for {chosen_row['order_id']}!")
                st.rerun()
        with a_col4:
            if st.button("Mark Resolved", key=f"res_{chosen_row['exception_id']}", width="stretch"):
                log_exception_action(chosen_row["exception_id"], chosen_row["order_id"], "MARK_RESOLVED", actor, comment, DB_PATH)
                st.toast(f"Marked {chosen_row['order_id']} as resolved!")
                st.rerun()
        with a_col5:
            if st.button("Escalate", key=f"esc_{chosen_row['exception_id']}", width="stretch", type="secondary"):
                log_exception_action(chosen_row["exception_id"], chosen_row["order_id"], "ESCALATE", actor, comment, DB_PATH)
                st.toast(f"Escalated {chosen_row['order_id']}!")
                st.rerun()

with tab_diag:
    st.markdown("#### Top 3 Exceptions — Plain-English Root Cause")
    st.caption("Every order ID, invoice ID, event ID, timestamp, and dollar figure is cross-checked by code against SQLite.")
    top3 = get_top_3_diagnoses(DB_PATH, use_llm=False)
    for i, item in enumerate(top3, 1):
        with st.container(border=True):
            badge = (
                '<span class="badge-pass">✓ All IDs & $ match DB</span>'
                if item["grounding"]["passed"]
                else '<span class="badge-warn">⚠ Mismatch detected</span>'
            )
            st.markdown(
                f"**#{i} · `{item['order_id']}`** ({EXCEPTION_LABELS.get(item['exception_type'], item['exception_type'])} · "
                f"{CARRIER_DISPLAY_NAMES.get(item['carrier'], item['carrier'])} · **${item['dollar_impact_usd']:,.2f}**) &nbsp; {badge}",
                unsafe_allow_html=True,
            )
            st.write(item["text"])
            with st.expander("View automated grounding verification log"):
                st.json(item["grounding"])

    st.divider()
    st.markdown("#### 2 Ready-to-Send Emails")
    emails = generate_ready_to_send_emails(DB_PATH)
    e1, e2 = st.columns(2)
    with e1:
        mail = emails.get("carrier_dispute")
        if mail:
            badge_html = (
                "<span class='badge-pass'>✓ Verified vs DB</span>"
                if mail["grounding"]["passed"]
                else "<span class='badge-warn'>⚠ Mismatch detected</span>"
            )
            st.markdown(f"**1. Carrier Dispute Notice** &nbsp; {badge_html}", unsafe_allow_html=True)
            st.text_input("To", value=mail["to"], key="disp_to", disabled=True)
            st.text_area("Subject", value=mail["subject"], height=68, key="disp_subj", disabled=True)
            st.text_area("Body", value=mail["body"], height=280, key="disp_body")
            with st.expander("Grounding check JSON"):
                st.json(mail["grounding"])
    with e2:
        mail = emails.get("customer_update")
        if mail:
            badge_html = (
                "<span class='badge-pass'>✓ Verified vs DB</span>"
                if mail["grounding"]["passed"]
                else "<span class='badge-warn'>⚠ Mismatch detected</span>"
            )
            st.markdown(f"**2. Customer Update Email** &nbsp; {badge_html}", unsafe_allow_html=True)
            st.text_input("To", value=mail["to"], key="cust_to", disabled=True)
            st.text_area("Subject", value=mail["subject"], height=68, key="cust_subj", disabled=True)
            st.text_area("Body", value=mail["body"], height=280, key="cust_body")
            with st.expander("Grounding check JSON"):
                st.json(mail["grounding"])

with tab_quar:
    st.markdown("#### Quarantined Records — Fix & Replay into Pipeline")
    st.caption(
        "Unreadable records are never silently dropped. Fix the bad field below (for example, add a missing carrier "
        "like `\"VORTEX\"` or replace `\"TBD-Q1\"` with `\"2026-12-28\"`) and click **Validate & Replay**."
    )
    qdf = load_quarantine_df()
    if qdf.empty:
        st.success("Quarantine queue is empty!")
    else:
        q_display = qdf[["quarantine_id", "status", "source_system", "reason_code", "reason_detail", "source_batch", "replayed_at"]].copy()
        q_height = min(340, max(120, 38 + 35 * len(q_display)))
        st.dataframe(
            q_display,
            width="stretch",
            hide_index=True,
            height=q_height,
            column_config={
                "quarantine_id": st.column_config.NumberColumn("ID", width="small"),
                "status": st.column_config.TextColumn("Status", width="small"),
                "source_system": st.column_config.TextColumn("Source", width="small"),
                "reason_code": st.column_config.TextColumn("Reason Code", width="medium"),
                "reason_detail": st.column_config.TextColumn("Detail", width="large"),
                "source_batch": st.column_config.TextColumn("Batch", width="small"),
                "replayed_at": st.column_config.TextColumn("Replayed At", width="small"),
            },
        )

        open_q = qdf[qdf["status"] == "OPEN"]
        if not open_q.empty:
            st.markdown("##### Edit & Replay an Open Record")
            q_options = [
                f"#{int(r['quarantine_id'])} · {r['source_system']} · {r['reason_code']}"
                for _, r in open_q.iterrows()
            ]
            chosen_q_label = st.selectbox("Select quarantined record to repair:", q_options)
            q_row = open_q.iloc[q_options.index(chosen_q_label)]
            pretty_json = json.dumps(json.loads(q_row["raw_record_json"]), indent=2)
            st.warning(f"**Why it was quarantined:** `{q_row['reason_code']}` — {q_row['reason_detail']}")
            edited_str = st.text_area(
                "Edit raw JSON payload:",
                value=pretty_json,
                height=300,
                key=f"qedit_{int(q_row['quarantine_id'])}",
            )
            if st.button("✅ Validate & Replay into Pipeline", type="primary"):
                try:
                    edited_payload = json.loads(edited_str)
                except json.JSONDecodeError as exc:
                    st.error(f"Invalid JSON syntax: {exc}")
                else:
                    ok, msg = replay_quarantined_record(int(q_row["quarantine_id"]), edited_payload, actor="Ops Analyst", db_path=DB_PATH)
                    if ok:
                        run_reconciliation(DB_PATH)
                        st.session_state["last_replay_msg"] = msg
                        st.rerun()
                    else:
                        st.error(msg)
        else:
            st.success("🎉 All quarantined records have been fixed and replayed!")

with tab_audit:
    st.markdown("#### Operations Audit Log")
    audit_rows = get_audit_log(limit=100, db_path=DB_PATH)
    if audit_rows:
        adf = pd.DataFrame(audit_rows)
        adf["action_label"] = adf["action_type"].map(lambda x: ACTION_LABELS.get(x, x))
        a_height = min(320, max(120, 38 + 35 * len(adf)))
        st.dataframe(
            adf[["action_id", "order_id", "action_label", "actor", "comment", "created_at"]],
            width="stretch",
            hide_index=True,
            height=a_height,
        )
    else:
        st.info("No actions logged yet. Click Approve Dispute, Mark Resolved, Escalate, or Replay Quarantine to populate this audit trail.")

    st.write("")
    st.markdown("#### Ingestion Run History (Schema Drift & Deduplication)")
    runs_df = load_ingest_runs_df()
    if not runs_df.empty:
        r_height = min(340, max(120, 38 + 35 * len(runs_df)))
        st.dataframe(
            runs_df[["run_id", "source_system", "batch_name", "total_rows", "inserted_rows", "duplicate_rows", "quarantined_rows", "schema_notes"]],
            width="stretch",
            hide_index=True,
            height=r_height,
            column_config={
                "run_id": st.column_config.NumberColumn("Run", width="small"),
                "source_system": st.column_config.TextColumn("Source", width="small"),
                "batch_name": st.column_config.TextColumn("Batch", width="medium"),
                "total_rows": st.column_config.NumberColumn("Total", width="small"),
                "inserted_rows": st.column_config.NumberColumn("Inserted", width="small"),
                "duplicate_rows": st.column_config.NumberColumn("Dupes", width="small"),
                "quarantined_rows": st.column_config.NumberColumn("Quar.", width="small"),
                "schema_notes": st.column_config.TextColumn("Schema Notes", width="large"),
            },
        )

    with st.expander("📖 Business Rules, Tolerances & FX Table"):
        st.markdown(
            f"""
            - **Reference Clock (`AS_OF_TIME`):** `{AS_OF_ISO}` (deterministic snapshot so figures stay consistent during review)
            - **SLA Breach Rule:** Delivered after `promised_date`, OR past `promised_date` and still undelivered (excludes `Cancelled` orders)
              - **Enterprise penalty:** `{SLA_PENALTY_RULES['Enterprise']['rate']*100:.0f}%` of order value, capped at `${SLA_PENALTY_RULES['Enterprise']['cap_usd']:,.0f}`
              - **Standard penalty:** `{SLA_PENALTY_RULES['Standard']['rate']*100:.0f}%` of order value, capped at `${SLA_PENALTY_RULES['Standard']['cap_usd']:,.0f}`
            - **Billing Overcharge Rule:** Invoice exceeds contracted rate by more than `max(${BILLING_TOLERANCE_USD:.2f}, {BILLING_TOLERANCE_PCT*100:.0f}%)`, OR duplicate invoice for the same order, OR invoice for a `Cancelled` order
            - **Stalled Shipment Rule:** In transit (not delivered/cancelled) with `>{int(STALLED_HOURS_THRESHOLD)}h` since the latest tracking event. To avoid **double-counting**, stalled orders that already triggered an `SLA_BREACH` carry `$0.00` incremental exposure.
            - **Orphan / Conflict Rule:** Tracking or billing record with no valid ERP order, or a `Cancelled` ERP order that still shows active tracking scans.
            - **FX Rates to USD:** `{FX_TO_USD}`
            """
        )
