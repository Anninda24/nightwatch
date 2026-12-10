"""Random valid AST generator and English renderer for Night Watch compiler round-trip tests."""

from __future__ import annotations

import json
import random
from typing import Any

# Canonical fact -> (English meaning phrase, value kind)
FACT_TEMPLATES: list[tuple[str, str, str]] = [
    ("event.amount", "the transaction amount", "int"),
    ("event.rail", "the transfer rail", "rail"),
    ("event.customer.segment", "the customer's segment", "segment"),
    ("event.customer.age_band", "the customer's age band", "age_band"),
    ("event.memo", "the memo", "str"),
    ("event.merchant.category", "the merchant's category", "str"),
    ("event.merchant.country", "the merchant's country", "str"),
    ("event.biller_category", "the biller category", "str"),
    ("event.success", "whether the login worked", "bool"),
    ("account.balance", "the account balance", "int"),
    ("txn.hour", "the transaction hour in Dhaka", "int"),
    ("txn.geo_is_home", "whether the geo is the customer's home geo", "bool"),
    ("counterparty.is_new", "whether the payee is new", "bool"),
    ("counterparty.confirmed_fraud", "whether the payee is a confirmed fraudster", "bool"),
    ("f.mins_since_sim_swap", "the minutes since the customer's latest SIM swap", "int"),
    ("f.mins_since_reset", "the minutes since the customer's latest password reset", "int"),
    ("f.failed_logins_45m", "the number of earlier failed logins of the same customer in the 45 minutes before this event", "int"),
    ("f.out_count_10m", "the number of earlier outgoing payments from the same account in the 10 minutes before this one", "int"),
    ("f.out_sum_60m", "the sum of earlier outgoing payments from the same account in the 60 minutes before this event", "int"),
    ("f.card_cnt_5m", "the number of earlier card payments of the same card in the 5 minutes before this event", "int"),
    ("f.agents_90m", "the number of different MFS agents among the earlier MFS cash-outs of the same account in the 90 minutes before this event, including the current one", "int"),
    ("f.last_memo", "the memo of the latest earlier transfer of the same account", "str"),
]

REASON_PHRASES = {
    "ACCOUNT_TAKEOVER": "as an account takeover",
    "MULE_ACTIVITY": "as mule activity",
    "SOCIAL_ENGINEERING_SCAM": "as a social engineering scam",
    "CARD_TESTING": "as card testing",
    "DORMANT_REACTIVATION": "as a dormant reactivation",
    "NONE": "with no fraud reason",
}

DECISION_PHRASES = {
    "APPROVE": "approve it",
    "HOLD": "hold it for the analysts",
    "DECLINE": "decline it",
}

_COUNT_WORD = {2: "two", 3: "three", 4: "four", 5: "five"}


def _random_value(kind: str, rng: random.Random) -> Any:
    if kind == "int":
        return rng.choice([0, 1, 5, 60, 100, 5000, 50000])
    if kind == "bool":
        return rng.choice([True, False])
    if kind == "rail":
        return rng.choice(["NPSB", "BEFTN", "RTGS", "INTERNAL"])
    if kind == "segment":
        return rng.choice(["STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"])
    if kind == "age_band":
        return rng.choice(["18-25", "26-35", "36-45", "46-59", "60+"])
    return rng.choice(["GROCERY", "BD", "SMS_OTP", "cash", "টাকা", "7000"])


def random_leaf(rng: random.Random) -> dict[str, Any]:
    fact, _, kind = rng.choice(FACT_TEMPLATES)
    if kind == "int":
        op = rng.choice(["eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "is_missing"])
    elif kind == "bool":
        op = rng.choice(["eq", "neq", "is_missing"])
    elif kind in ("rail", "segment", "age_band"):
        op = rng.choice(["eq", "neq", "in", "not_in", "is_missing"])
    else:
        op = rng.choice(["eq", "neq", "in", "not_in", "contains_any", "is_missing"])

    if op == "is_missing":
        return {"fact": fact, "op": "is_missing", "value": None}
    if op in ("in", "not_in"):
        vals = [_random_value(kind, rng) for _ in range(rng.randint(1, 3))]
        return {"fact": fact, "op": op, "value": vals}
    if op == "contains_any":
        vals = [_random_value("str", rng) for _ in range(rng.randint(1, 3))]
        return {"fact": fact, "op": "contains_any", "value": vals}
    return {"fact": fact, "op": op, "value": _random_value(kind, rng)}


def random_condition(rng: random.Random, depth: int = 1) -> dict[str, Any]:
    if depth >= 3:
        return random_leaf(rng)
    choice = rng.random()
    if choice < 0.45:
        return random_leaf(rng)
    if choice < 0.65:
        n = rng.randint(2, 3)
        return {"all": [random_condition(rng, depth + 1) for _ in range(n)]}
    if choice < 0.85:
        n = rng.randint(2, 3)
        return {"any": [random_condition(rng, depth + 1) for _ in range(n)]}
    return {"not": random_condition(rng, depth + 1)}


def random_ast(rng: random.Random) -> dict[str, Any]:
    decision = rng.choice(["APPROVE", "HOLD", "DECLINE"])
    reason = rng.choice(list(REASON_PHRASES.keys()))
    freeze = rng.choice([True, False]) if decision == "DECLINE" else False
    stop = rng.choice([True, False])
    then: dict[str, Any] = {"decision": decision, "reason": reason}
    if freeze:
        then["freeze"] = True
    return {"when": random_condition(rng, depth=1), "then": then, "stop": stop}


def _render_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if val is None:
        return "null"
    return json.dumps(val, ensure_ascii=False)


def _render_list(vals: list[Any], conj: str) -> str:
    if not vals:
        return "an empty list"
    rendered = [_render_val(v) for v in vals]
    if len(rendered) == 1:
        return rendered[0]
    if len(rendered) == 2:
        return f"{rendered[0]} {conj} {rendered[1]}"
    return ", ".join(rendered[:-1]) + f", {conj} {rendered[-1]}"


def render_condition(cond: dict[str, Any], rng: random.Random) -> str:
    if "fact" in cond:
        fact = cond["fact"]
        op = cond["op"]
        val = cond.get("value")
        phrase = next(p for f, p, _ in FACT_TEMPLATES if f == fact)

        if op == "is_missing":
            return f"{phrase} is missing or null"
        if op == "eq":
            tpl = rng.choice([f"{phrase} is equal to {_render_val(val)}", f"{phrase} equals {_render_val(val)}"])
            return tpl
        if op == "neq":
            tpl = rng.choice([
                f"{phrase} is not equal to {_render_val(val)}",
                f"{phrase} is something other than {_render_val(val)}",
            ])
            return tpl
        if op == "gte":
            return rng.choice([
                f"{phrase} is {val} or more",
                f"{phrase} is at least {val}",
            ])
        if op == "lte":
            return rng.choice([
                f"{phrase} is {val} or less",
                f"{phrase} is no more than {val}",
            ])
        if op == "gt":
            return f"{phrase} is more than {val}"
        if op == "lt":
            return f"{phrase} is less than {val}"
        if op == "in":
            return f"{phrase} is one of these: {_render_list(val, 'or')}"
        if op == "not_in":
            return f"{phrase} is none of these: {_render_list(val, 'or')}"
        if op == "contains_any":
            return f"{phrase} contains any of these, ignoring case: {_render_list(val, 'or')}"

    if "not" in cond:
        inner = render_condition(cond["not"], rng)
        return f"it is not the case that ({inner})"

    if "all" in cond:
        children = cond["all"]
        if not children:
            return "all of an empty list of conditions are met, which is always true"
        rendered = [render_condition(c, rng) for c in children]
        if len(rendered) == 2 and rng.random() < 0.5:
            return f"both ({rendered[0]}) and ({rendered[1]})"
        if len(rendered) in _COUNT_WORD and rng.random() < 0.4:
            cw = _COUNT_WORD[len(rendered)]
            joined = ", ".join(f"({r})" for r in rendered[:-1]) + f", and ({rendered[-1]})"
            return f"{cw} things come together: {joined}"
        joined = ", ".join(f"({r})" for r in rendered[:-1]) + f", and ({rendered[-1]})"
        return f"all of these: {joined}"

    if "any" in cond:
        children = cond["any"]
        if not children:
            return "any of an empty list of conditions is met, which is never true"
        rendered = [render_condition(c, rng) for c in children]
        if len(rendered) == 2 and rng.random() < 0.5:
            return f"either ({rendered[0]}) or ({rendered[1]})"
        joined = ", ".join(f"({r})" for r in rendered[:-1]) + f", or ({rendered[-1]})"
        return f"any one of these: {joined}"

    raise ValueError(f"Unsupported condition: {cond}")


def render_rule(ast: dict[str, Any], rng: random.Random) -> str:
    cond_text = render_condition(ast["when"], rng)
    then = ast["then"]
    dec = DECISION_PHRASES[then["decision"]]
    rsn = REASON_PHRASES[then["reason"]]
    freeze_part = ", freeze the account" if then.get("freeze") else ""
    stop_part = (
        "don't check any further rules" if ast["stop"] else "keep checking the rest"
    )

    if rng.random() < 0.5:
        # Condition first
        return f"If {cond_text}, then {dec} {rsn}{freeze_part}, and {stop_part}."
    else:
        # Outcome first
        dec_cap = dec[0].upper() + dec[1:]
        freeze_out = " and freeze the account" if then.get("freeze") else ""
        return f"{dec_cap} {rsn}{freeze_out} when {cond_text}. Once that matches, {stop_part}."
