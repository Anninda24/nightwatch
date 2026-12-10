"""Validator for compiled rules."""

from __future__ import annotations

from typing import Any

from app.compiler.keyword_table import ALL_FACTS, DECISIONS, OPERATORS, REASONS

MAX_NESTING = 5


def _is_real_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_valid_fact_name(fact: Any) -> bool:
    if not isinstance(fact, str) or not fact:
        return False
    if fact in ALL_FACTS:
        return True
    if fact.startswith("unknown.") and len(fact) > len("unknown."):
        return True
    return False


def _validate_condition(cond: Any, depth: int) -> tuple[bool, str | None]:
    if depth > MAX_NESTING:
        return False, f"condition nesting exceeds {MAX_NESTING}"
    if not isinstance(cond, dict):
        return False, "condition must be a dict"

    if "all" in cond:
        if len(cond) != 1 or not isinstance(cond["all"], list):
            return False, "'all' must be a list and sole key"
        for child in cond["all"]:
            ok, err = _validate_condition(child, depth + 1)
            if not ok:
                return False, err
        return True, None

    if "any" in cond:
        if len(cond) != 1 or not isinstance(cond["any"], list):
            return False, "'any' must be a list and sole key"
        for child in cond["any"]:
            ok, err = _validate_condition(child, depth + 1)
            if not ok:
                return False, err
        return True, None

    if "not" in cond:
        if len(cond) != 1:
            return False, "'not' must be sole key"
        return _validate_condition(cond["not"], depth + 1)

    if "fact" in cond and "op" in cond:
        fact = cond["fact"]
        op = cond["op"]
        if not _is_valid_fact_name(fact):
            return False, f"invalid fact name: {fact!r}"
        if not isinstance(op, str) or op not in OPERATORS:
            return False, f"invalid operator: {op!r}"

        val = cond.get("value")
        if op == "is_missing":
            return True, None

        if op in ("in", "not_in"):
            if not isinstance(val, list):
                return False, f"operator {op!r} requires a list value"
            return True, None

        if op == "contains_any":
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                return False, "operator 'contains_any' requires a list of strings"
            return True, None

        if op in ("gt", "gte", "lt", "lte"):
            if not _is_real_int(val):
                return False, f"operator {op!r} requires a real int value"
            return True, None

        if op in ("eq", "neq"):
            if "value" not in cond:
                return False, f"operator {op!r} requires a 'value' key"
            if not (isinstance(val, (str, bool)) or _is_real_int(val) or val is None):
                return False, f"operator {op!r} has invalid value type: {type(val).__name__}"
            return True, None

    return False, f"unrecognized condition shape: {list(cond.keys())}"


def validate_compiled_rule_with_reason(rule_dict: Any) -> tuple[bool, str | None]:
    """Validate a compiled rule dict, returning (ok, error_reason)."""
    if not isinstance(rule_dict, dict):
        return False, "rule must be a dict"

    if "when" not in rule_dict:
        return False, "missing 'when'"
    ok, err = _validate_condition(rule_dict["when"], depth=1)
    if not ok:
        return False, err

    then = rule_dict.get("then")
    if not isinstance(then, dict):
        return False, "missing or invalid 'then'"

    decision = then.get("decision")
    if not isinstance(decision, str) or decision not in DECISIONS:
        return False, f"invalid decision: {decision!r}"

    reason = then.get("reason")
    if not isinstance(reason, str) or reason not in REASONS:
        return False, f"invalid reason: {reason!r}"

    if "freeze" in then:
        freeze = then["freeze"]
        if not isinstance(freeze, bool):
            return False, "freeze must be a bool"
        if freeze and decision != "DECLINE":
            return False, "freeze=True is only allowed when decision is DECLINE"

    stop = rule_dict.get("stop")
    if not isinstance(stop, bool):
        return False, "stop must be a bool"

    return True, None


def validate_compiled_rule(rule_dict: Any) -> bool:
    """Return True iff rule_dict is a valid compiled rule."""
    ok, _ = validate_compiled_rule_with_reason(rule_dict)
    return ok
