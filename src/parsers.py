"""Safe parsers for mixed dates, currencies, carriers, tiers, and drifted ERP columns."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Dict, Iterable, Optional, Tuple

from dateutil import parser as date_parser

from src.config import (
    CARRIER_ALIASES,
    CURRENCY_SYMBOLS,
    ERP_COLUMN_ALIASES,
    FX_TO_USD,
    VALID_ORDER_STATUSES,
    VALID_TIERS,
    VALID_TRACKING_STATUSES,
)


class ParseError(ValueError):
    """Structured parse error carrying a machine-readable reason code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def resolve_erp_columns(headers: Iterable[str]) -> Tuple[Dict[str, str], list[str]]:
    """Map raw ERP CSV/JSON column headers to canonical names.

    Returns (raw_to_canonical_map, notes_about_renames).
    """
    alias_lookup: Dict[str, str] = {}
    for canonical, aliases in ERP_COLUMN_ALIASES.items():
        for alias in aliases:
            alias_lookup[alias.strip().lower()] = canonical

    mapping: Dict[str, str] = {}
    rename_notes: list[str] = []
    for raw_header in headers:
        if raw_header is None:
            continue
        cleaned = str(raw_header).strip().lower().replace(" ", "_")
        canonical = alias_lookup.get(cleaned)
        if canonical:
            mapping[raw_header] = canonical
            if cleaned != canonical:
                rename_notes.append(f"{raw_header!r} -> {canonical!r}")
    return mapping, rename_notes


def canonicalize_row(raw_row: Dict, col_map: Dict[str, str]) -> Dict:
    """Apply resolved column mapping while leaving unmapped keys untouched."""
    normalized: Dict = {}
    for key, val in raw_row.items():
        target_key = col_map.get(key, key.strip().lower().replace(" ", "_"))
        normalized[target_key] = val
    return normalized


def parse_carrier(raw_value: object, allow_empty: bool = False) -> str:
    text = "" if raw_value is None else str(raw_value).strip()
    if not text:
        if allow_empty:
            return "UNKNOWN"
        raise ParseError("MISSING_CARRIER", "Carrier code is missing or blank.")
    key = text.lower().replace("  ", " ")
    if key in CARRIER_ALIASES:
        return CARRIER_ALIASES[key]
    raise ParseError(
        "UNKNOWN_CARRIER",
        f"Unrecognized carrier value '{text}'. Expected one of Vortex, Atlas, Meridian, or Crest.",
    )


def parse_tier(raw_value: object) -> str:
    text = "" if raw_value is None else str(raw_value).strip().lower()
    if not text:
        raise ParseError("MISSING_TIER", "Customer tier is missing.")
    if text in VALID_TIERS:
        return VALID_TIERS[text]
    raise ParseError(
        "INVALID_TIER",
        f"Invalid customer tier '{raw_value}'. Expected Enterprise or Standard.",
    )


def parse_order_status(raw_value: object) -> str:
    text = "" if raw_value is None else str(raw_value).strip().lower().replace(" ", "_")
    if not text:
        return "Active"
    if text in VALID_ORDER_STATUSES:
        return VALID_ORDER_STATUSES[text]
    raise ParseError(
        "INVALID_ORDER_STATUS",
        f"Unrecognized ERP order status '{raw_value}'.",
    )


def parse_tracking_status(raw_value: object) -> str:
    text = "" if raw_value is None else str(raw_value).strip().lower()
    if not text:
        raise ParseError("MISSING_STATUS", "Tracking event status is missing.")
    compact = text.replace("-", "_").replace("  ", " ")
    if compact in VALID_TRACKING_STATUSES:
        return VALID_TRACKING_STATUSES[compact]
    raise ParseError(
        "INVALID_TRACKING_STATUS",
        f"Unsupported tracking status '{raw_value}'.",
    )


def parse_iso_datetime(raw_value: object, field_name: str, end_of_day_if_date_only: bool = False) -> str:
    """Parse messy date/timestamp strings into canonical UTC ISO-8601 format."""
    if raw_value is None:
        raise ParseError("MISSING_DATE", f"Field '{field_name}' is missing.")
    text = str(raw_value).strip()
    if not text or text.upper() in {"TBD", "N/A", "NULL", "NONE", "TBD-Q1"}:
        raise ParseError("INVALID_DATE", f"Field '{field_name}' has unparseable date '{raw_value}'.")

    # Handle explicit DD/MM/YYYY format unambiguously (day-first) vs YYYY-MM-DD / MM-DD-YYYY.
    dt: Optional[datetime] = None
    explicit_formats = (
        ("%Y-%m-%d", True),
        ("%Y/%m/%d", True),
        ("%d/%m/%Y", True),
        ("%m-%d-%Y", True),
        ("%d-%b-%Y", True),
        ("%b %d, %Y", True),
        ("%B %d, %Y", True),
        ("%Y-%m-%d %H:%M:%S", False),
        ("%Y-%m-%d %H:%M", False),
        ("%d/%m/%Y %H:%M", False),
        ("%m-%d-%Y %H:%M", False),
    )

    for fmt, is_date_only in explicit_formats:
        try:
            parsed = datetime.strptime(text, fmt)
            if is_date_only and end_of_day_if_date_only:
                parsed = parsed.replace(hour=23, minute=59, second=59)
            dt = parsed.replace(tzinfo=timezone.utc)
            break
        except ValueError:
            continue

    if dt is None:
        # Reject purely numeric garbage or short nonsense before falling back to dateutil.
        if re.fullmatch(r"[\d.\-]+", text):
            raise ParseError("INVALID_DATE", f"Field '{field_name}' has invalid date format '{raw_value}'.")
        try:
            parsed = date_parser.parse(text, fuzzy=False)
        except (ValueError, OverflowError) as exc:
            raise ParseError("INVALID_DATE", f"Field '{field_name}' could not be parsed: '{raw_value}'.") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            parsed = parsed.astimezone(timezone.utc)
        dt = parsed

    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_money(
    raw_value: object,
    explicit_currency: Optional[object] = None,
    field_name: str = "amount",
    allow_zero: bool = False,
) -> Tuple[float, str, float, float]:
    """Parse messy currency strings into (original_amount, currency_code, fx_rate, amount_usd)."""
    if raw_value is None or str(raw_value).strip() == "":
        raise ParseError("MISSING_AMOUNT", f"Field '{field_name}' is missing or blank.")

    text = str(raw_value).strip()
    detected_currency: Optional[str] = None

    for symbol, code in CURRENCY_SYMBOLS.items():
        if symbol in text:
            detected_currency = code
            text = text.replace(symbol, "")

    code_match = re.match(r"^\s*([A-Za-z]{3})\s+(.+)$", text)
    if code_match:
        detected_currency = code_match.group(1).upper()
        text = code_match.group(2)
    else:
        trailing_match = re.match(r"^(.+?)\s+([A-Za-z]{3})\s*$", text)
        if trailing_match:
            text = trailing_match.group(1)
            detected_currency = trailing_match.group(2).upper()

    cleaned_num = text.replace(",", "").replace(" ", "").strip()
    try:
        dec_val = Decimal(cleaned_num)
    except InvalidOperation as exc:
        raise ParseError("INVALID_AMOUNT", f"Field '{field_name}' is not a valid number: '{raw_value}'.") from exc

    if not dec_val.is_finite():
        raise ParseError(
            "INVALID_AMOUNT",
            f"Field '{field_name}' must be a finite number, got '{raw_value}'.",
        )

    if dec_val < 0 or (dec_val == 0 and not allow_zero):
        raise ParseError(
            "NON_POSITIVE_AMOUNT",
            f"Field '{field_name}' must be positive, got '{raw_value}'.",
        )

    currency = detected_currency
    if explicit_currency is not None and str(explicit_currency).strip() != "":
        explicit_code = str(explicit_currency).strip().upper()
        if explicit_code in CURRENCY_SYMBOLS:
            explicit_code = CURRENCY_SYMBOLS[explicit_code]
        currency = currency or explicit_code
        if detected_currency and detected_currency != explicit_code:
            # Explicit currency conflicts with symbol inside string — prefer explicit check?
            # Raise so ops notices instead of silently picking the wrong FX rate.
            raise ParseError(
                "CURRENCY_MISMATCH",
                f"Currency mismatch in '{field_name}': value implies {detected_currency}, currency column says {explicit_code}.",
            )
    currency = (currency or "USD").upper()

    if currency not in FX_TO_USD:
        raise ParseError(
            "UNSUPPORTED_CURRENCY",
            f"Unsupported currency '{currency}' in '{field_name}'. Supported: {', '.join(sorted(FX_TO_USD))}.",
        )

    fx_rate = FX_TO_USD[currency]
    original_amount = round(float(dec_val), 2)
    amount_usd = round(original_amount * fx_rate, 2)
    return original_amount, currency, fx_rate, amount_usd
