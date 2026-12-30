"""Load, validate, and hash declarative YAML compliance rules.

Provides gatekeeper validation for aggregates and rule conditions, plus canonical SHA-256 hashing.
"""

import hashlib
import json
import math
import operator
from pathlib import Path
import re
from typing import Any

import yaml

from aml.normalize import FIELD_NORMALIZERS

OPS = {
    ">=": operator.ge,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
    ">": operator.gt,
    "<": operator.lt,
    "in": lambda actual, target: actual in target,
    "not_in": lambda actual, target: actual not in target,
}

VALID_SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
VALID_METRICS = ("count", "sum", "ratio")


def _validate_aggregates(aggregates: Any) -> None:
    """Validate aggregate metric names and finite positive window_days bounds."""
    if not isinstance(aggregates, dict):
        raise ValueError("Ruleset 'aggregates' must be a mapping")
    for name, agg in aggregates.items():
        if not isinstance(agg, dict):
            raise ValueError(f"Aggregate {name!r} must be a mapping")
        metric = agg.get("metric")
        if metric not in VALID_METRICS:
            raise ValueError(f"Aggregate {name!r} has unsupported metric: {metric!r}")
        days = agg.get("window_days")
        # Reject bool explicitly first because bool subclasses int in Python (isinstance(True, int) is True).
        if isinstance(days, bool) or not isinstance(days, (int, float)) or not math.isfinite(days) or days <= 0:
            raise ValueError(f"Aggregate {name!r} requires a finite positive 'window_days'")


def _validate_rule(rule: Any) -> None:
    """Validate one rule entry's identifier, severity, version, logic mode, and conditions."""
    if not isinstance(rule, dict):
        raise ValueError("Each rule must be a mapping")
    rule_id = rule.get("id")
    if not isinstance(rule_id, str) or not rule_id.strip():
        raise ValueError("Each rule requires a non-empty 'id'")
    if rule.get("severity") not in VALID_SEVERITIES:
        raise ValueError(f"Rule {rule_id!r} requires severity in {VALID_SEVERITIES}")
    if rule.get("logic", "ALL") not in ("ALL", "ANY"):
        raise ValueError(f"Rule {rule_id!r} requires logic 'ALL' or 'ANY'")

    enabled = rule.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"Rule {rule_id!r} 'enabled' must be a boolean")

    rule_version = rule.get("rule_version", 1)
    if isinstance(rule_version, bool) or not isinstance(rule_version, int) or rule_version < 1:
        raise ValueError(f"Rule {rule_id!r} 'rule_version' must be an integer >= 1")

    conditions = rule.get("conditions")
    if not isinstance(conditions, list) or not conditions:
        raise ValueError(f"Rule {rule_id!r} requires a non-empty 'conditions' list")
    for cond in conditions:
        if not isinstance(cond, dict) or not isinstance(cond.get("field"), str) or not cond["field"].strip():
            raise ValueError(f"Rule {rule_id!r} has a condition without a valid 'field'")
        op = cond.get("op")
        if op not in OPS:
            raise ValueError(f"Unsupported operator: {op!r}")
        if "value" not in cond:
            raise ValueError(f"Rule {rule_id!r} condition for {cond['field']!r} requires 'value'")
        if op in ("in", "not_in") and not isinstance(cond["value"], (list, tuple, set)):
            raise ValueError(f"Rule {rule_id!r} operator {op!r} requires a list or set target")


def validate_ruleset(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate declarative YAML rules and aggregates before any transaction batch runs.

    Checks aggregate window bounds, rule metadata, logic modes, and condition operators.
    """
    if not isinstance(raw, dict):
        raise ValueError("Ruleset YAML must be a mapping")

    # 1. Validate aggregate definitions and enforce finite positive window bounds.
    _validate_aggregates(raw.get("aggregates", {}))

    # 2. Validate each rule's metadata, logic mode, and condition operators before evaluation.
    rules = raw.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError("Ruleset 'rules' must be a list")
    for rule in rules:
        _validate_rule(rule)

    # 3. Return validated ruleset structure for canonical SHA-256 hashing.
    return raw


def compute_ruleset_hash(ruleset: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest for a validated ruleset dictionary.

    Serializes the ruleset with sorted keys and compact separators so formatting differences do not alter the hash.
    """
    canonical_json = json.dumps(ruleset, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def bump_ruleset_version(version: Any) -> str:
    """Increment the patch segment of a semantic ruleset version string.

    Matches major.minor.patch strings and returns the next patch value; otherwise returns '1.0.1'.
    """
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)$", str(version or "").strip())
    if not match:
        return "1.0.1"
    major, minor, patch = (int(part) for part in match.groups())
    return f"{major}.{minor}.{patch + 1}"


def load_ruleset(path: str | Path) -> tuple[dict[str, Any], str]:
    """Load, validate, and hash a YAML ruleset file from disk.

    Reads the file with yaml.safe_load, runs validate_ruleset, and returns (ruleset, ruleset_hash).
    """
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    validated = validate_ruleset(raw)
    return validated, compute_ruleset_hash(validated)


def normalize_value(field: str, value: Any) -> Any:
    """Normalize a rule condition target using FIELD_NORMALIZERS so it matches stored transactions.

    Applies string normalizers to scalar strings and each string item inside list, tuple, or set targets.
    """
    normalizer = FIELD_NORMALIZERS.get(field)
    if normalizer is None:
        return value
    if isinstance(value, str):
        return normalizer(value.strip())
    if isinstance(value, (list, tuple, set)):
        return [normalizer(item.strip()) if isinstance(item, str) else item for item in value]
    return value


def evaluate_rule(rule: dict[str, Any], context: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
    """Check one rule against a transaction context and capture every condition outcome for audit evidence.

    Evaluates all conditions in OPS without short-circuiting and applies ALL or ANY logic across results.
    """
    results: list[dict[str, Any]] = []
    # 1. Evaluate every condition without short-circuiting so evidence_json records full pass/fail proof.
    for cond in rule["conditions"]:
        field = cond["field"]
        actual = context.get(field)
        # Normalize YAML literals with FIELD_NORMALIZERS so rule targets match canonical transaction values.
        target = normalize_value(field, cond["value"])
        passed = False
        if actual is not None:
            try:
                passed = bool(OPS[cond["op"]](actual, target))
            except TypeError:
                passed = False
        results.append(
            {
                "field": field,
                "op": cond["op"],
                "value": target,
                "actual": actual,
                "passed": passed,
            }
        )

    # 2. Combine condition flags using the rule's ALL or ANY mode.
    flags = [item["passed"] for item in results]
    fired = all(flags) if rule.get("logic", "ALL") == "ALL" else any(flags)
    return fired, results
