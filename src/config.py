"""Central business rules, reference clock, and normalization maps for SwiftShip."""

from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
SEED_DIR = DATA_DIR / "seed"
DB_PATH = DATA_DIR / "swiftship.db"

# Deterministic snapshot clock so reconciliation totals never drift unexpectedly.
AS_OF_TIME = datetime(2026, 12, 30, 8, 0, 0, tzinfo=timezone.utc)
AS_OF_ISO = AS_OF_TIME.strftime("%Y-%m-%dT%H:%M:%SZ")

# Canonical carriers and messy aliases seen in ERP / webhooks / billing exports.
CANONICAL_CARRIERS = ("VORTEX", "ATLAS", "MERIDIAN", "CREST")

CARRIER_DISPLAY_NAMES = {
    "VORTEX": "Vortex Freight",
    "ATLAS": "Atlas Parcel",
    "MERIDIAN": "Meridian Express",
    "CREST": "Crest Logistics",
}

CARRIER_ALIASES = {
    "vortex": "VORTEX",
    "vtx": "VORTEX",
    "vortex freight": "VORTEX",
    "vortex_freight": "VORTEX",
    "vortex-freight": "VORTEX",
    "atlas": "ATLAS",
    "atl": "ATLAS",
    "atlas parcel": "ATLAS",
    "atlas_parcel": "ATLAS",
    "atlas-parcel": "ATLAS",
    "meridian": "MERIDIAN",
    "mrd": "MERIDIAN",
    "meridian express": "MERIDIAN",
    "meridian_exp": "MERIDIAN",
    "meridian-exp": "MERIDIAN",
    "crest": "CREST",
    "crs": "CREST",
    "crest logistics": "CREST",
    "crest_log": "CREST",
    "crest-log": "CREST",
}

CARRIER_SUPPORT_EMAILS = {
    "VORTEX": "disputes@vortexfreight.example.com",
    "ATLAS": "billing@atlasparcel.example.com",
    "MERIDIAN": "ar@meridianexpress.example.com",
    "CREST": "claims@crestlogistics.example.com",
}

# Fixed FX conversion table to USD (explicitly auditable, no network calls).
FX_TO_USD = {
    "USD": 1.00,
    "EUR": 1.08,
    "GBP": 1.27,
    "INR": 0.012,
}

CURRENCY_SYMBOLS = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "₹": "INR",
}

# ERP column aliases to support schema drift (e.g. "Simulate dirty feed" renamed column).
ERP_COLUMN_ALIASES = {
    "order_id": ("order_id", "ord_id", "order_number", "shipment_ref"),
    "customer_name": ("customer_name", "client_name", "customer", "account_name"),
    "customer_tier": ("customer_tier", "tier", "sla_tier", "service_tier"),
    "carrier": ("carrier", "carrier_code", "carrier_name", "shipping_partner", "logistics_partner"),
    "order_value": ("order_value", "order_value_usd", "declared_value", "shipment_value"),
    "contracted_rate": ("contracted_rate", "contracted_rate_usd", "quoted_freight_rate", "rate_card_amount", "agreed_rate"),
    "order_date": ("order_date", "created_date", "ship_date", "placed_at"),
    "promised_date": ("promised_date", "delivery_window_end", "sla_due_date", "promised_delivery", "target_delivery_date"),
    "order_status": ("order_status", "status", "erp_status"),
    "currency": ("currency", "curr", "order_currency"),
}

VALID_TIERS = {
    "enterprise": "Enterprise",
    "ent": "Enterprise",
    "standard": "Standard",
    "std": "Standard",
}

VALID_ORDER_STATUSES = {
    "active": "Active",
    "open": "Active",
    "shipped": "Active",
    "in_transit": "Active",
    "delivered": "Delivered",
    "completed": "Delivered",
    "cancelled": "Cancelled",
    "canceled": "Cancelled",
}

VALID_TRACKING_STATUSES = {
    "pickedup": "PickedUp",
    "picked_up": "PickedUp",
    "picked up": "PickedUp",
    "intransit": "InTransit",
    "in_transit": "InTransit",
    "in transit": "InTransit",
    "delayed": "Delayed",
    "outfordelivery": "OutForDelivery",
    "out_for_delivery": "OutForDelivery",
    "out for delivery": "OutForDelivery",
    "delivered": "Delivered",
}

# Fixed reconciliation rules
BILLING_TOLERANCE_USD = 5.00
BILLING_TOLERANCE_PCT = 0.02  # 2%
STALLED_HOURS_THRESHOLD = 48.0

# SLA breach penalty formula: fixed % of order value, capped by tier.
SLA_PENALTY_RULES = {
    "Enterprise": {"rate": 0.15, "cap_usd": 2500.0},
    "Standard": {"rate": 0.05, "cap_usd": 500.0},
}

EXCEPTION_TYPES = (
    "SLA_BREACH",
    "BILLING_OVERCHARGE",
    "STALLED_SHIPMENT",
    "ORPHAN_CONFLICT",
)

EXCEPTION_LABELS = {
    "SLA_BREACH": "SLA Breach",
    "BILLING_OVERCHARGE": "Billing Overcharge",
    "STALLED_SHIPMENT": "Stalled Shipment",
    "ORPHAN_CONFLICT": "Orphan or Conflict",
}

# Typical monthly operational recovery assumptions used for Top-3 fix ranking.
RECOVERABILITY_BY_TYPE = {
    "BILLING_OVERCHARGE": 0.90,  # Direct carrier credit recovery via contract disputes
    "SLA_BREACH": 0.70,          # Rerouting / lane penalties / proactive alerts
    "ORPHAN_CONFLICT": 0.85,     # Hold unverified payouts + clean ERP sync
    "STALLED_SHIPMENT": 0.65,    # Preventative escalation before SLA window expires
}
