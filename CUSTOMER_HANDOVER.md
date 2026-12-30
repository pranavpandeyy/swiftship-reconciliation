# SwiftShip Logistics – Operations Handover Brief

**Prepared for:** VP of Operations, SwiftShip Logistics  
**Prepared by:** Forward Deployed Engineer  
**Snapshot Date:** 30 December 2026 (`2026-12-30T08:00:00Z`)

## 1. Understanding Where the Money Is Being Lost

At the moment, SwiftShip's ERP, carrier tracking systems, and billing records do not automatically sync with one another. This makes it difficult to identify delivery delays, billing errors, and mismatched shipment records before they turn into bigger problems.

These figures come from a sample dataset built for this assignment, not from live SwiftShip data.

To understand the extent of the issue, we analysed 62 orders, 222 tracking updates, and 56 invoices. The analysis identified **40 exceptions, representing a total financial exposure of $21,720.00**. Overlapping issues have been removed to ensure that the same amount is not counted twice.

| Problem Area | Count | Dollars at Risk | What We Found |
|---|---:|---:|---|
| **SLA Breaches** | 14 orders | **$13,480.00** | 8 Enterprise and 6 Standard orders missed their promised delivery windows, resulting in a 23.7% breach rate. |
| **Billing Overcharges** | 15 items | **$4,212.50** | Includes incorrect rates, duplicate shipment charges, and invoices raised against cancelled orders. |
| **Stalled Shipments** | 6 alerts | **$2,930.00** | Shipments with no tracking updates for more than 48 hours. Orders already counted under SLA breaches are excluded from this amount. |
| **Orphan or Conflict Records** | 5 items | **$1,097.50** | Includes invoices or tracking updates without a matching ERP order, as well as cancelled orders that still show movement. |
| **Total** | **40** | **$21,720.00** | Calculated using SQL and Python. |

### Which Carrier Needs the Most Attention?

Vortex Freight accounts for the largest share of the identified exposure, with **$13,727.50, or 63.2% of the total**.

The remaining exposure is distributed across the other carriers:

- Atlas Parcel: $5,370.50
- Crest Logistics: $1,930.00
- Meridian Express: $692.00

Based on these findings, Vortex Freight should be our first priority for discussions around delivery performance and billing discrepancies.

### Three Actions to Prioritise

| Priority | Recommended Action | Dollars at Risk | Estimated Recovery* |
|---|---|---:|---:|
| **1** | Improve Enterprise delivery routing and escalation, starting with Vortex Freight. | $13,480.00 | **$9,436.00** |
| **2** | Review and hold invoices with incorrect rates, duplicate charges, or cancelled orders before payment. | $4,212.50 | **$3,791.25** |
| **3** | Follow up on shipments that have not received a tracking update in the last 48 hours. | $2,930.00 | **$1,904.50** |

Together, these three actions could result in **$15,131.75 in estimated recovery from this sample**.

*The estimates assume recovery rates of 70%, 90%, and 65%, respectively. These are projected figures, not guaranteed savings. The additional $1,097.50 linked to unmatched records can also be protected by holding invoices until they have been verified.*

## 2. What Can Be Done Immediately vs. Over the Next 30 Days

### Day 1: Ready to Use, No IT Access Required

- **File Ingestion:** Reads ERP CSV files, carrier tracking updates, and billing records, including different date formats, currencies (USD, EUR, GBP, INR), and carrier codes.
- **Duplicate Prevention:** Reloading the same file will not create duplicate records. Invalid or unreadable entries are moved to a Quarantine Queue with the reason they failed.
- **Centralised Dashboard:** Brings financial exposure, SLA breaches, billing issues, and quarantined records together. The team can compare records for each order.
- **Carrier Notices and Action Tracking:** Provides draft emails for carrier disputes and customer updates. Team members can approve disputes, mark issues as resolved, or escalate them from the dashboard.

### Weeks 2–4: Improvements Requiring SwiftShip IT and ERP Access

**Week 2: Connect ERP and Accounts Payable**

Set up read-only access to the ERP and Accounts Payable systems, so data is pulled automatically every day, replacing manual file loads.

**Week 2–3: Receive Live Carrier Updates**

Set up a webhook endpoint to receive tracking updates directly from carriers, so shipment issues are seen sooner.

**Week 3: Introduce Automatic Payment Holds**

Add a rule in Accounts Payable to hold invoices flagged for incorrect rates, duplicate charges, cancelled orders, or missing ERP matches until Operations has reviewed them.

**Week 4: Alerts and Carrier Performance Reports**

Introduce automatic alerts for shipments with no tracking update in 48 hours. Share weekly SLA performance reports with the account managers at Vortex Freight and Atlas Parcel.

## 3. Operations Runbook: Handling Common Issues

### When Carrier Tracking Updates Stop Coming In

1. Open **Audit Log & Ingestion History** on the dashboard and check the last load from the carrier.
2. If updates are missing, contact the IT/integration team and ask the carrier's operations team for a backfill export.
3. Send the file to whoever maintains the pipeline so it can be loaded. Previously processed events are skipped.

### When Records Start Appearing in Quarantine

1. Open the **Quarantine & Replay** tab at the beginning of each shift and review the failed records.
2. Check the reason for each failure. Common examples include `MISSING_CARRIER`, `INVALID_DATE`, and `UNSUPPORTED_CURRENCY`.
3. Correct the problem field, then select **Validate & Replay into Pipeline**. The dashboard will show the updated record, and the correction will be logged.
4. If the same error appears more than five times from one source, report it to IT or the carrier.

## 4. KPIs to Track Over the Next 30 Days

| KPI | Current Baseline | 30-Day Target |
|---|---|---|
| **Total Dollars at Risk** | $21,720.00 | **Below $7,500.00** |
| **SLA Breach Rate** | 23.7% overall (8 Enterprise breaches) | **Below 10% overall (fewer than 3 Enterprise breaches)** |
| **Overcharges / Duplicate Bills Paid** | $4,212.50 flagged | **$0 paid without approval** |
| **Unresolved Quarantined Records (>24h)** | 9 open | **0 older than 24 hours** |
| **Dispute Recovery Rate** | Manual / untracked | **More than 85% of flagged billing disputes credited** |

## 5. Final Handover and Next Steps

The immediate priority is to improve Enterprise delivery performance, particularly with Vortex Freight, and to catch incorrect carrier invoices before payment.

The Operations team does not need to wait for IT integration to begin. The dashboard can already support daily work: reviewing exceptions, following up with carriers, and flagging invoices.

Over the next 30 days, the focus should shift to connecting the ERP, carrier tracking systems, and Accounts Payable, so that many manual checks can happen automatically.

**The aim is simple:** fewer delivery delays, no unnecessary payments, better shipment visibility, and a more manageable day for the Operations team.