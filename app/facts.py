"""Built-in facts and generic feature evaluator driven by feature_registry.json."""

from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any

_REGISTRY_PATH = Path(__file__).resolve().parent.parent / "feature_registry.json"


def load_feature_registry(path: Path = _REGISTRY_PATH) -> dict[str, dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {entry["name"]: entry for entry in data["features"]}


FEATURE_REGISTRY: dict[str, dict[str, Any]] = load_feature_registry()

BUILTIN_FACTS = frozenset({
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
})

MONEY_OUT_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})

_MISSING = object()


def parse_ts_epoch(ts_str: str) -> float:
    return datetime.fromisoformat(ts_str).timestamp()


def get_event_ts_epoch(event: dict[str, Any]) -> float:
    cached = event.get("_ts_epoch")
    if cached is None:
        cached = parse_ts_epoch(event["ts"])
        event["_ts_epoch"] = cached
    return cached


def get_path(obj: Any, dotted_path: str) -> Any:
    """Resolve a dotted path on a dict; return _MISSING if absent or None."""
    cur = obj
    for part in dotted_path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    if cur is None:
        return _MISSING
    return cur


def _passes_filter(event: dict[str, Any], flt: dict[str, Any] | None) -> bool:
    if flt is None:
        return True
    val = get_path(event, flt["field"])
    op = flt["op"]
    if op == "is_missing":
        return val is _MISSING
    if val is _MISSING:
        return False
    target = flt["value"]
    if op == "eq":
        return type(val) is type(target) and val == target
    if op == "gte":
        return isinstance(val, int) and not isinstance(val, bool) and val >= target
    if op == "lte":
        return isinstance(val, int) and not isinstance(val, bool) and val <= target
    return False


def eval_builtin_fact(name: str, event: dict[str, Any], session: Any) -> Any:
    """Evaluate a built-in fact for the current event; return None if missing."""
    etype = event["type"]
    if etype not in MONEY_OUT_TYPES:
        return None

    if name == "account.balance":
        return session.ledger[event["account_id"]]

    if name == "txn.hour":
        return datetime.fromisoformat(event["ts"]).hour

    if name == "txn.geo_is_home":
        if "geo" not in event or event["geo"] is None:
            return None
        return event["geo"] == event["customer"]["home_geo"]

    if name == "txn.amount_pct_of_monthly_avg":
        avg = max(1, event["customer"]["avg_monthly_out"])
        return (event["amount"] * 100) // avg

    if etype != "TRANSFER":
        return None

    cp = event["counterparty"]
    if name == "counterparty.is_new":
        return cp["first_seen"] is None

    if name == "counterparty.first_seen_days":
        if cp["first_seen"] is None:
            return None
        ev_date = datetime.fromisoformat(event["ts"]).date()
        fs_date = datetime.strptime(cp["first_seen"], "%Y-%m-%d").date()
        return (ev_date - fs_date).days

    if name == "counterparty.confirmed_fraud":
        return cp["account_id"] in session.fraud_payees

    if name == "counterparty.mins_since_beneficiary_add":
        cust_id = event["customer"]["id"]
        cp_id = cp["account_id"]
        ben_epoch = session.beneficiaries.get((cust_id, cp_id))
        if ben_epoch is None:
            return None
        ev_epoch = get_event_ts_epoch(event)
        return math.floor((ev_epoch - ben_epoch) / 60.0)

    return None


def eval_feature(name: str, event: dict[str, Any], session: Any) -> Any:
    """Evaluate one f.* feature from feature_registry.json over session.history."""
    spec = FEATURE_REGISTRY.get(name)
    if spec is None:
        return None

    key_val = get_path(event, spec["key"])
    if key_val is _MISSING:
        return None

    t_epoch = get_event_ts_epoch(event)
    window_min = spec["window_min"]
    min_epoch = t_epoch - window_min * 60.0 if window_min is not None else None
    allowed_types = set(spec["types"])
    flt = spec["filter"]
    kind = spec["kind"]
    field_path = spec["field"]
    empty_val = spec["empty"]

    def _matches(ev: dict[str, Any]) -> bool:
        if ev["type"] not in allowed_types:
            return False
        ev_key = get_path(ev, spec["key"])
        if ev_key is _MISSING or type(ev_key) is not type(key_val) or ev_key != key_val:
            return False
        if not _passes_filter(ev, flt):
            return False
        if min_epoch is not None:
            ev_t = get_event_ts_epoch(ev)
            if ev_t < min_epoch or ev_t > t_epoch:
                return False
        return True

    if kind == "last_value":
        for past in reversed(session.history):
            if _matches(past):
                val = get_path(past, field_path)
                return None if val is _MISSING else val
        return empty_val

    if kind == "mins_since":
        for past in reversed(session.history):
            if _matches(past):
                return math.floor((t_epoch - get_event_ts_epoch(past)) / 60.0)
        return empty_val

    candidates = [ev for ev in session.history if _matches(ev)]
    if spec["include_current"] and _matches(event):
        candidates.append(event)

    if kind == "count":
        return len(candidates) if candidates else empty_val

    if kind == "sum":
        total = 0
        any_found = False
        for ev in candidates:
            val = get_path(ev, field_path)
            if val is not _MISSING and isinstance(val, int) and not isinstance(val, bool):
                total += val
                any_found = True
        return total if any_found else empty_val

    if kind == "max":
        vals: list[int] = []
        for ev in candidates:
            val = get_path(ev, field_path)
            if val is not _MISSING and isinstance(val, int) and not isinstance(val, bool):
                vals.append(val)
        return max(vals) if vals else empty_val

    if kind == "distinct":
        seen: set[tuple[str, Any]] = set()
        for ev in candidates:
            val = get_path(ev, field_path)
            if val is not _MISSING:
                seen.add((type(val).__name__, val))
        return len(seen) if seen else empty_val

    return None


def collect_fact_names_from_condition(cond: dict[str, Any], out: set[str]) -> None:
    if "fact" in cond:
        out.add(cond["fact"])
    elif "all" in cond:
        for child in cond["all"]:
            collect_fact_names_from_condition(child, out)
    elif "any" in cond:
        for child in cond["any"]:
            collect_fact_names_from_condition(child, out)
    elif "not" in cond:
        collect_fact_names_from_condition(cond["not"], out)


def compute_facts_for_ruleset(ruleset: dict[str, Any], event: dict[str, Any], session: Any) -> dict[str, Any]:
    """Compute every built-in fact and f.* feature read by enabled rules in ruleset."""
    referenced: set[str] = set()
    for rule in ruleset.get("rules", []):
        if rule.get("enabled", True) and "when" in rule:
            collect_fact_names_from_condition(rule["when"], referenced)

    facts: dict[str, Any] = {}
    for name in referenced:
        if name in BUILTIN_FACTS:
            facts[name] = eval_builtin_fact(name, event, session)
        elif name in FEATURE_REGISTRY:
            facts[name] = eval_feature(name, event, session)
    return facts
