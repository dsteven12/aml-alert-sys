"""Normalize raw transaction payloads into canonical UTC records before storage or rule evaluation.

Validates required fields, rejects timezone-naive timestamps and invalid amounts, and standardizes text casing.
"""

from datetime import datetime, timezone
import json
import math
from typing import Any

FIELD_NORMALIZERS = {
    "tx_type": str.lower,
    "direction": str.lower,
    "channel": str.lower,
    "country": str.upper,
}

REQUIRED_TEXT_FIELDS = ("tx_id", "customer_id", "tx_type", "direction", "channel")


def _require_text(raw: dict[str, Any], field: str) -> str:
    """Extract a required non-empty text field and strip surrounding whitespace.

    Raises ValueError if the field is missing, not a string, or blank after stripping.
    """
    value = raw.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or blank required field: {field}")
    return value.strip()


def normalize_timestamp(raw_ts: Any) -> str:
    """Align an explicit-timezone timestamp to UTC (+00:00) for cross-region window queries.

    Parses ISO-8601 strings, rejects timezone-naive values so ambiguous clocks go to quarantine, and returns UTC text.
    """
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise ValueError("Missing or blank required field: timestamp")
    ts = raw_ts.strip()
    if ts.endswith(("Z", "z")):
        ts = f"{ts[:-1]}+00:00"
    dt = datetime.fromisoformat(ts)
    # Quarantine naive timestamps because assuming local or UTC silently shifts rolling window cutoffs.
    if dt.tzinfo is None:
        raise ValueError("Timestamp must include an explicit timezone offset")
    return dt.astimezone(timezone.utc).isoformat()


def _parse_positive_amount(raw_amount: Any) -> float:
    """Parse and validate a finite positive transaction amount.

    Rejects booleans, non-numeric strings, NaN or infinity, and amounts less than or equal to zero.
    """
    # Reject bool explicitly first because bool subclasses int in Python (isinstance(True, (int, float)) is True).
    if isinstance(raw_amount, bool) or raw_amount is None:
        raise ValueError("Amount must be a positive number")
    try:
        amount = float(raw_amount)
    except (TypeError, ValueError) as exc:
        raise ValueError("Amount must be a positive number") from exc
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("Amount must be finite and positive")
    return amount


def normalize_transaction(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize one raw transaction dictionary into the SQLite storage shape.

    Checks required IDs, aligns timestamps to UTC, validates positive amounts, and applies FIELD_NORMALIZERS.
    """
    if not isinstance(raw, dict):
        raise ValueError("Transaction payload must be a JSON object")

    # 1. Validate required identifiers and categorical text fields.
    cleaned: dict[str, Any] = {
        field: _require_text(raw, field) for field in REQUIRED_TEXT_FIELDS
    }

    # 2. Align timestamp to UTC and validate positive finite amount.
    cleaned["timestamp"] = normalize_timestamp(raw.get("timestamp"))
    cleaned["amount"] = _parse_positive_amount(raw.get("amount"))

    # 3. Canonicalize optional country and categorical fields so rule comparisons stay case-consistent.
    raw_country = raw.get("country")
    cleaned["country"] = (
        raw_country.strip() if isinstance(raw_country, str) and raw_country.strip() else None
    )
    for field, normalizer in FIELD_NORMALIZERS.items():
        if cleaned.get(field) is not None:
            cleaned[field] = normalizer(cleaned[field])

    raw_counterparty = raw.get("counterparty_id")
    cleaned["counterparty_id"] = (
        raw_counterparty.strip()
        if isinstance(raw_counterparty, str) and raw_counterparty.strip()
        else None
    )
    cleaned["raw_json"] = raw.get("raw_json") or json.dumps(raw, sort_keys=True, default=str)
    return cleaned
