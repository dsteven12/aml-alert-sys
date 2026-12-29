"""Generate deterministic synthetic AML transaction batches for testing and demos.

Produces realistic retail/SMB noise, planted bad actors, near-miss boundaries, duplicates, and malformed rows.
"""

from datetime import datetime, timedelta, timezone
import random
from typing import Any

from aml.ruleset import evaluate_rule

SAFE_COUNTRIES = ("US", "CA", "GB", "DE", "SG", "FR", "JP")
HIGH_RISK_COUNTRIES = ("IR", "KP", "SY", "MM")
DORMANT_CORRIDOR_COUNTRIES = ("RU", "BY")
NORMAL_CHANNELS = ("online", "branch", "mobile", "atm")
BASELINE_RULE_IDS = {"RULE_STRUCTURING_5D", "RULE_HIGH_RISK_JURISDICTION"}
ENUM_FALLBACKS = {
    "tx_type": ("wire", "ach", "card", "cash_deposit"),
    "direction": ("outbound", "inbound"),
    "channel": ("online", "branch", "mobile", "atm"),
    "country": ("US", "CA", "GB", "DE", "SG", "FR", "JP"),
}


def _iso_utc(dt: datetime) -> str:
    """Format a UTC datetime into ISO-8601 text (+00:00)."""
    return dt.astimezone(timezone.utc).isoformat()


def _build_planted_bad_actors(
    rng: random.Random,
    base_dt: datetime,
    scale: float,
) -> list[dict[str, Any]]:
    """Create planted structuring, high-risk jurisdiction, and multi-typology bad-actor rows."""
    rows: list[dict[str, Any]] = []
    tx_counter = 1

    # 1. Create structuring actors with 5 cash deposits ($8,150-$9,990) inside a 4-day window.
    struct_count = max(1, round(5 * scale)) if scale < 1 else 5
    for idx in range(1, struct_count + 1):
        cust_id = f"CUST_STR_{idx:02d}"
        for step in range(5):
            rows.append(
                {
                    "tx_id": f"TX_STR_{tx_counter:05d}",
                    "customer_id": cust_id,
                    "timestamp": _iso_utc(base_dt + timedelta(days=idx, hours=step * 18)),
                    "tx_type": "cash_deposit",
                    "direction": "inbound",
                    "channel": "branch",
                    "country": "US",
                    "amount": round(rng.uniform(8150.0, 9990.0), 2),
                }
            )
            tx_counter += 1

    # 2. Create high-risk jurisdiction actors with 2 outbound wires each to sanctioned/high-risk corridors.
    hrj_count = max(1, round(6 * scale)) if scale < 1 else 6
    for idx in range(1, hrj_count + 1):
        cust_id = f"CUST_HRJ_{idx:02d}"
        for step in range(2):
            rows.append(
                {
                    "tx_id": f"TX_HRJ_{tx_counter:05d}",
                    "customer_id": cust_id,
                    "timestamp": _iso_utc(base_dt + timedelta(days=10 + idx, hours=step * 6)),
                    "tx_type": "wire",
                    "direction": "outbound",
                    "channel": "online",
                    "country": HIGH_RISK_COUNTRIES[(idx + step) % len(HIGH_RISK_COUNTRIES)],
                    "amount": round(rng.uniform(1200.0, 7500.0), 2),
                }
            )
            tx_counter += 1

    # 3. Create multi-typology actors combining structuring deposits and high-risk wires in one customer.
    multi_count = max(1, round(3 * scale)) if scale < 1 else 3
    for idx in range(1, multi_count + 1):
        cust_id = f"CUST_MULTI_{idx:02d}"
        for step in range(4):
            rows.append(
                {
                    "tx_id": f"TX_MUL_{tx_counter:05d}",
                    "customer_id": cust_id,
                    "timestamp": _iso_utc(base_dt + timedelta(days=20 + idx, hours=step * 12)),
                    "tx_type": "cash_deposit",
                    "direction": "inbound",
                    "channel": "branch",
                    "country": "US",
                    "amount": round(rng.uniform(8200.0, 9850.0), 2),
                }
            )
            tx_counter += 1
        for step in range(2):
            rows.append(
                {
                    "tx_id": f"TX_MUL_{tx_counter:05d}",
                    "customer_id": cust_id,
                    "timestamp": _iso_utc(base_dt + timedelta(days=20 + idx, hours=48 + step * 6)),
                    "tx_type": "wire",
                    "direction": "outbound",
                    "channel": "online",
                    "country": HIGH_RISK_COUNTRIES[(idx + step) % len(HIGH_RISK_COUNTRIES)],
                    "amount": round(rng.uniform(1500.0, 5000.0), 2),
                }
            )
            tx_counter += 1

    return rows


def _build_dormant_corridor_rows(
    rng: random.Random,
    base_dt: datetime,
    scale: float,
) -> list[dict[str, Any]]:
    """Create dormant RU/BY outbound wires that do not fire baseline rules but populate backtests."""
    rows: list[dict[str, Any]] = []
    dor_count = max(1, round(3 * scale)) if scale < 1 else 3
    tx_counter = 1
    for idx in range(1, dor_count + 1):
        cust_id = f"CUST_DOR_{idx:02d}"
        for step in range(2):
            rows.append(
                {
                    "tx_id": f"TX_DOR_{tx_counter:05d}",
                    "customer_id": cust_id,
                    "timestamp": _iso_utc(base_dt + timedelta(days=15 + idx, hours=step * 8)),
                    "tx_type": "wire",
                    "direction": "outbound",
                    "channel": "online",
                    "country": DORMANT_CORRIDOR_COUNTRIES[(idx + step) % len(DORMANT_CORRIDOR_COUNTRIES)],
                    "amount": round(rng.uniform(5200.0, 9400.0), 2),
                }
            )
            tx_counter += 1
    return rows


def _build_near_miss_rows(
    rng: random.Random,
    base_dt: datetime,
    target_count: int,
) -> list[dict[str, Any]]:
    """Create boundary near-miss rows (exact $10k CTR, 2-deposit, outside-window, and SMB)."""
    rows: list[dict[str, Any]] = []
    for idx in range(target_count):
        bucket = idx % 4
        if bucket == 0:
            # Exact $10,000 cash deposit is CTR-reported and excluded by amount < 10000.
            rows.append(
                {
                    "tx_id": f"TX_NM_{idx:05d}",
                    "customer_id": f"CUST_CTR_{idx:03d}",
                    "timestamp": _iso_utc(base_dt + timedelta(days=idx % 25, hours=9)),
                    "tx_type": "cash_deposit",
                    "direction": "inbound",
                    "channel": "branch",
                    "country": "US",
                    "amount": 10000.0,
                }
            )
        elif bucket == 1:
            # Two deposits within 5 days stay below the >= 3 structuring count threshold.
            cust_id = f"CUST_TWO_{idx // 2:03d}"
            rows.append(
                {
                    "tx_id": f"TX_NM_{idx:05d}",
                    "customer_id": cust_id,
                    "timestamp": _iso_utc(base_dt + timedelta(days=idx % 20, hours=(idx % 2) * 12)),
                    "tx_type": "cash_deposit",
                    "direction": "inbound",
                    "channel": "branch",
                    "country": "US",
                    "amount": round(rng.uniform(8200.0, 9600.0), 2),
                }
            )
        elif bucket == 2:
            # Outside-window deposits spaced 7 days apart never reach count >= 3 in 5 days.
            cust_id = f"CUST_GAP_{idx % 10:03d}"
            rows.append(
                {
                    "tx_id": f"TX_NM_{idx:05d}",
                    "customer_id": cust_id,
                    "timestamp": _iso_utc(base_dt + timedelta(days=(idx // 10) * 7)),
                    "tx_type": "cash_deposit",
                    "direction": "inbound",
                    "channel": "branch",
                    "country": "US",
                    "amount": round(rng.uniform(8300.0, 9500.0), 2),
                }
            )
        else:
            # Steady SMB deposits stay below the $8,000 minimum structuring threshold.
            rows.append(
                {
                    "tx_id": f"TX_NM_{idx:05d}",
                    "customer_id": f"CUST_SMB_{idx % 15:03d}",
                    "timestamp": _iso_utc(base_dt + timedelta(days=idx % 28)),
                    "tx_type": "cash_deposit",
                    "direction": "inbound",
                    "channel": "branch",
                    "country": "US",
                    "amount": round(rng.uniform(3800.0, 6200.0), 2),
                }
            )
    return rows


def _build_malformed_rows(target_count: int) -> list[dict[str, Any]]:
    """Create malformed transaction rows that exercise every quarantine validation rule."""
    templates = [
        {"tx_id": "TX_BAD_DATE", "customer_id": "CUST_BAD_1", "timestamp": "not-a-date", "tx_type": "wire", "direction": "outbound", "channel": "online", "country": "US", "amount": 500.0},
        {"tx_id": "TX_BAD_NAIVE", "customer_id": "CUST_BAD_2", "timestamp": "2026-12-10T10:00:00", "tx_type": "cash_deposit", "direction": "inbound", "channel": "branch", "country": "US", "amount": 1200.0},
        {"tx_id": "TX_BAD_NEG", "customer_id": "CUST_BAD_3", "timestamp": "2026-12-10T10:00:00Z", "tx_type": "ach", "direction": "inbound", "channel": "online", "country": "US", "amount": -250.0},
        {"tx_id": "TX_BAD_NONE", "customer_id": "CUST_BAD_4", "timestamp": "2026-12-10T10:00:00Z", "tx_type": "card", "direction": "outbound", "channel": "online", "country": "US", "amount": None},
        {"tx_id": "TX_BAD_STR", "customer_id": "CUST_BAD_5", "timestamp": "2026-12-10T10:00:00Z", "tx_type": "wire", "direction": "outbound", "channel": "online", "country": "US", "amount": "N/A"},
        {"tx_id": "TX_BAD_CUST", "customer_id": "   ", "timestamp": "2026-12-10T10:00:00Z", "tx_type": "wire", "direction": "outbound", "channel": "online", "country": "US", "amount": 750.0},
    ]
    rows: list[dict[str, Any]] = []
    for idx in range(target_count):
        item = dict(templates[idx % len(templates)])
        item["tx_id"] = f"{item['tx_id']}_{idx:03d}"
        rows.append(item)
    return rows


def _apply_condition_to_template(
    template: dict[str, Any],
    cond: dict[str, Any],
    aggregates: dict[str, Any],
) -> int:
    """Mutate a transaction template to satisfy one rule condition and return required repeat count."""
    field = cond["field"]
    op = cond["op"]
    val = cond["value"]

    if field in aggregates:
        agg_def = aggregates[field]
        for key in ("tx_type", "direction", "channel", "country"):
            if agg_def.get(key) is not None:
                template[key] = str(agg_def[key]).upper() if key == "country" else str(agg_def[key]).lower()
        if agg_def.get("min_amount") is not None:
            template["amount"] = float(agg_def["min_amount"]) + 250.0
        return max(2, int(float(val)))

    if field == "amount":
        num = float(val)
        if op == "==":
            template["amount"] = num
        elif op in (">=", ">"):
            template["amount"] = num + 250.0
        elif op in ("<=", "<"):
            template["amount"] = max(10.0, num - 100.0)
        elif op == "!=":
            template["amount"] = num + 250.0
        return 1

    if field in ENUM_FALLBACKS:
        normalize = str.upper if field == "country" else str.lower
        if op == "==":
            template[field] = normalize(str(val))
        elif op == "in" and isinstance(val, list) and val:
            template[field] = normalize(str(val[0]))
        elif op in ("!=", "not_in"):
            excluded = {normalize(str(x)) for x in (val if isinstance(val, list) else [val])}
            for candidate in ENUM_FALLBACKS[field]:
                if candidate not in excluded:
                    template[field] = candidate
                    break
    return 1


def _build_custom_rule_rows(
    ruleset: dict[str, Any] | None,
    base_dt: datetime,
    dormant_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Synthesize matching transactions for enabled custom rules not already covered by dormant rows."""
    if not ruleset:
        return []
    aggregates = ruleset.get("aggregates", {})
    rows: list[dict[str, Any]] = []
    tx_counter = 1

    for rule_idx, rule in enumerate(ruleset.get("rules", []), start=1):
        if rule.get("id") in BASELINE_RULE_IDS or not rule.get("enabled", True):
            continue
        if dormant_rows and any(evaluate_rule(rule, row)[0] for row in dormant_rows):
            continue
        template: dict[str, Any] = {
            "customer_id": f"CUST_CUSTOM_{rule_idx:02d}",
            "tx_type": "wire",
            "direction": "outbound",
            "channel": "online",
            "country": "US",
            "amount": 2500.0,
        }
        conditions = rule.get("conditions", [])
        active_conds = conditions if rule.get("logic", "ALL") == "ALL" else conditions[:1]
        repeat_count = 2
        for cond in active_conds:
            repeat_count = max(repeat_count, _apply_condition_to_template(template, cond, aggregates))

        for step in range(repeat_count):
            row = {
                **template,
                "tx_id": f"TX_CUST_{tx_counter:05d}",
                "timestamp": _iso_utc(base_dt + timedelta(days=25 + rule_idx, hours=step * 12)),
            }
            rows.append(row)
            tx_counter += 1
    return rows


def generate_dataset(
    total_rows: int = 5000,
    seed: int = 42,
    ruleset: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Generate a deterministic synthetic transaction batch scaled to total_rows.

    Includes planted bad actors, dynamic custom-rule matches, near-miss boundaries, duplicates, and malformed rows.
    """
    rng = random.Random(seed)
    base_dt = datetime(2026, 11, 15, 8, 0, 0, tzinfo=timezone.utc)
    scale = total_rows / 5000.0

    # 1. Build planted bad actors, dormant corridor rows, fallback custom-rule rows, near-misses, and malformed rows.
    planted = _build_planted_bad_actors(rng, base_dt, scale)
    dormant = _build_dormant_corridor_rows(rng, base_dt, scale)
    custom_rows = _build_custom_rule_rows(ruleset, base_dt, dormant_rows=dormant)
    near_miss_count = max(4, round(125 * scale))
    near_miss = _build_near_miss_rows(rng, base_dt, near_miss_count)
    malformed_count = max(2, round(28 * scale))
    malformed = _build_malformed_rows(malformed_count)
    duplicate_count = max(1, round(10 * scale))

    # 2. Fill remaining capacity with normal retail/SMB noise across 200 safe customers.
    noise_count = max(
        0,
        total_rows - len(planted) - len(dormant) - len(custom_rows) - len(near_miss) - len(malformed) - duplicate_count,
    )
    noise: list[dict[str, Any]] = []
    tx_types = ("ach", "card", "wire", "cash_deposit")
    for idx in range(noise_count):
        tx_type = tx_types[idx % len(tx_types)]
        noise.append(
            {
                "tx_id": f"TX_NORM_{idx:05d}",
                "customer_id": f"CUST_NORM_{(idx % 200) + 1:03d}",
                "timestamp": _iso_utc(base_dt + timedelta(minutes=idx * 8)),
                "tx_type": tx_type,
                "direction": "inbound" if tx_type == "cash_deposit" else ("inbound" if idx % 2 == 0 else "outbound"),
                "channel": NORMAL_CHANNELS[idx % len(NORMAL_CHANNELS)],
                "country": SAFE_COUNTRIES[idx % len(SAFE_COUNTRIES)],
                "amount": round(rng.uniform(25.0, 4500.0), 2),
            }
        )

    # 3. Copy exact duplicate rows from normal noise so replay/deduplication counts stay deterministic.
    duplicates = [dict(noise[idx % len(noise)]) for idx in range(duplicate_count)] if noise else []

    # 4. Combine all segments and trim to exact total_rows.
    combined = planted + dormant + custom_rows + near_miss + noise + duplicates + malformed
    return combined[:total_rows]
