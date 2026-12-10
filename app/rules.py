"""Rule evaluation, strict operators, and combine()."""

from __future__ import annotations

import unicodedata
from typing import Any

from app.facts import _MISSING, get_path

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def _is_real_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _strict_eq(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b


def _resolve_fact(name: str, event: dict[str, Any], computed_facts: dict[str, Any]) -> Any:
    if name.startswith("event."):
        return get_path(event, name[6:])
    if name in computed_facts:
        val = computed_facts[name]
        return _MISSING if val is None else val
    return _MISSING


def eval_operator(fact_val: Any, op: str, target: Any) -> bool:
    """Evaluate a single leaf operator with strict JSON type semantics."""
    if op == "is_missing":
        return fact_val is _MISSING or fact_val is None

    if fact_val is _MISSING or fact_val is None:
        return False

    if op == "eq":
        return _strict_eq(fact_val, target)
    if op == "neq":
        return not _strict_eq(fact_val, target)

    if op in ("gt", "gte", "lt", "lte"):
        if not (_is_real_int(fact_val) and _is_real_int(target)):
            return False
        if op == "gt":
            return fact_val > target
        if op == "gte":
            return fact_val >= target
        if op == "lt":
            return fact_val < target
        return fact_val <= target

    if op in ("in", "not_in"):
        if not isinstance(target, list):
            return False
        matched = any(_strict_eq(fact_val, elem) for elem in target)
        return matched if op == "in" else not matched

    if op == "contains_any":
        if not isinstance(fact_val, str) or not isinstance(target, list):
            return False
        haystack = unicodedata.normalize("NFC", fact_val).lower()
        for elem in target:
            if isinstance(elem, str):
                needle = unicodedata.normalize("NFC", elem).lower()
                if needle in haystack:
                    return True
        return False

    return False


def eval_condition(cond: dict[str, Any], event: dict[str, Any], computed_facts: dict[str, Any]) -> bool:
    if "fact" in cond:
        fval = _resolve_fact(cond["fact"], event, computed_facts)
        return eval_operator(fval, cond["op"], cond.get("value"))
    if "all" in cond:
        return all(eval_condition(c, event, computed_facts) for c in cond["all"])
    if "any" in cond:
        return any(eval_condition(c, event, computed_facts) for c in cond["any"])
    if "not" in cond:
        return not eval_condition(cond["not"], event, computed_facts)
    return False


def combine(
    matched: list[dict[str, Any]],
    default: dict[str, str],
) -> tuple[str, list[str], list[str], bool]:
    """Combine matched compiled rules into (decision, reason_codes, matched_rule_ids, should_freeze).

    NOTE: Unconfirmed assumption per SPEC.md §5.5 — multi-rule combination is not
    explicitly specified in the PDFs. Most severe decision wins (DECLINE > HOLD > APPROVE);
    reason_codes are collected in evaluation order, deduplicated, with NONE dropped unless
    nothing else remains.
    """
    if not matched:
        return default["decision"], [default["reason"]], [], False

    best_decision = max((r["then"]["decision"] for r in matched), key=lambda d: SEVERITY[d])

    reasons: list[str] = []
    seen_reasons: set[str] = set()
    for r in matched:
        reason = r["then"]["reason"]
        if reason != "NONE" and reason not in seen_reasons:
            seen_reasons.add(reason)
            reasons.append(reason)
    if not reasons:
        reasons = ["NONE"]

    matched_ids = [r["id"] for r in matched]
    should_freeze = best_decision == "DECLINE" and any(
        r["then"]["decision"] == "DECLINE" and bool(r["then"].get("freeze", False))
        for r in matched
    )
    return best_decision, reasons, matched_ids, should_freeze


def evaluate_ruleset(
    ruleset: dict[str, Any],
    event: dict[str, Any],
    computed_facts: dict[str, Any],
) -> tuple[str, list[str], list[str], bool]:
    """Evaluate enabled rules sorted by (priority asc, id asc) and combine matched rules."""
    enabled_rules = [r for r in ruleset.get("rules", []) if r.get("enabled", True) and "when" in r]
    enabled_rules.sort(key=lambda r: (r["priority"], r["id"]))

    matched: list[dict[str, Any]] = []
    for rule in enabled_rules:
        if eval_condition(rule["when"], event, computed_facts):
            matched.append(rule)
            if rule.get("stop", False):
                break

    return combine(matched, ruleset["default"])
