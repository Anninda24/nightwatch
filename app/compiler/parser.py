"""Fail-closed lexicon-driven recursive descent parser for Night Watch rules."""

from __future__ import annotations

import re
from typing import Any

from app.compiler.keyword_table import ENUMS
from app.compiler.validate import validate_compiled_rule

# ---------------------------------------------------------------------------
# Quote masking / unmasking so quoted literals are never altered or split
# ---------------------------------------------------------------------------

_QUOTE_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


class _QuoteStore:
    def __init__(self) -> None:
        self.items: list[str] = []

    def mask(self, text: str) -> str:
        def _repl(m: re.Match[str]) -> str:
            idx = len(self.items)
            raw = m.group(1).replace('\\"', '"').replace("\\\\", "\\")
            self.items.append(raw)
            return f"__Q{idx}__"

        return _QUOTE_RE.sub(_repl, text)

    def get(self, token: str) -> str | None:
        m = re.fullmatch(r"__Q(\d+)__", token.strip())
        if not m:
            return None
        return self.items[int(m.group(1))]


# ---------------------------------------------------------------------------
# Depth-aware string helpers (parens & quotes already masked)
# ---------------------------------------------------------------------------


def _find_top_level(text: str, pattern: str, start: int = 0) -> re.Match[str] | None:
    """Find regex pattern in text where paren depth == 0."""
    depth = 0
    i = start
    rx = re.compile(pattern, re.IGNORECASE)
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            m = rx.match(text, i)
            if m:
                return m
        i += 1
    return None


def _split_top_level_commas(text: str) -> list[str]:
    """Split text on ',' at paren depth 0."""
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def _strip_outer_parens(text: str) -> str:
    s = text.strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        matched = True
        for i, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(s) - 1:
                    matched = False
                    break
        if matched and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


# ---------------------------------------------------------------------------
# Outcome parser
# ---------------------------------------------------------------------------

_DECISION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bapprove\s+it\b", re.IGNORECASE), "APPROVE"),
    (re.compile(r"\bhold\s+it(?:\s+for\s+the\s+analysts)?\b", re.IGNORECASE), "HOLD"),
    (re.compile(r"\bdecline\s+it\b", re.IGNORECASE), "DECLINE"),
]

_REASON_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bas\s+(?:an\s+)?account\s+takeover\b", re.IGNORECASE), "ACCOUNT_TAKEOVER"),
    (re.compile(r"\bas\s+(?:a\s+)?mule\s+activity\b", re.IGNORECASE), "MULE_ACTIVITY"),
    (
        re.compile(r"\bas\s+(?:a\s+)?social\s+engineering\s+scam\b", re.IGNORECASE),
        "SOCIAL_ENGINEERING_SCAM",
    ),
    (re.compile(r"\bas\s+(?:a\s+)?card\s+testing\b", re.IGNORECASE), "CARD_TESTING"),
    (
        re.compile(r"\bas\s+(?:a\s+)?dormant\s+reactivation\b", re.IGNORECASE),
        "DORMANT_REACTIVATION",
    ),
    (re.compile(r"\bwith\s+no\s+fraud\s+reason\b", re.IGNORECASE), "NONE"),
]

_FREEZE_RE = re.compile(r"\bfreeze\s+the\s+account\b", re.IGNORECASE)
_STOP_TRUE_RE = re.compile(
    r"\b(?:don't|do\s+not)\s+check\s+any\s+further\s+rules\b", re.IGNORECASE
)
_STOP_FALSE_RE = re.compile(r"\bkeep\s+checking\s+the\s+rest\b", re.IGNORECASE)


def _parse_outcome(text: str, require_stop: bool = True) -> dict[str, Any] | None:
    """Parse decision, reason, freeze, and stop from outcome text. Fail-closed."""
    work = text.strip().rstrip(".")
    decision: str | None = None
    for rx, val in _DECISION_PATTERNS:
        m = rx.search(work)
        if m:
            if decision is not None:
                return None
            decision = val
            work = work[: m.start()] + " " + work[m.end() :]
            break
    if decision is None:
        return None

    reason: str | None = None
    for rx, val in _REASON_PATTERNS:
        m = rx.search(work)
        if m:
            if reason is not None:
                return None
            reason = val
            work = work[: m.start()] + " " + work[m.end() :]
            break
    if reason is None:
        return None

    freeze = False
    m_freeze = _FREEZE_RE.search(work)
    if m_freeze:
        if decision != "DECLINE":
            return None
        freeze = True
        work = work[: m_freeze.start()] + " " + work[m_freeze.end() :]

    stop: bool | None = None
    m_stop_t = _STOP_TRUE_RE.search(work)
    m_stop_f = _STOP_FALSE_RE.search(work)
    if m_stop_t and m_stop_f:
        return None
    if m_stop_t:
        stop = True
        work = work[: m_stop_t.start()] + " " + work[m_stop_t.end() :]
    elif m_stop_f:
        stop = False
        work = work[: m_stop_f.start()] + " " + work[m_stop_f.end() :]

    if require_stop and stop is None:
        return None

    # Strip allowed glue words/punctuation
    leftover = re.sub(
        r"\b(?:once\s+that\s+matches|and|then)\b|[.,;\s]+",
        " ",
        work,
        flags=re.IGNORECASE,
    ).strip()
    if leftover:
        return None

    then: dict[str, Any] = {"decision": decision, "reason": reason}
    if freeze:
        then["freeze"] = True
    return {"then": then, "stop": stop}


def _parse_stop_only(text: str) -> bool | None:
    work = text.strip().rstrip(".")
    m_t = _STOP_TRUE_RE.search(work)
    m_f = _STOP_FALSE_RE.search(work)
    if m_t and m_f:
        return None
    if m_t:
        work = work[: m_t.start()] + " " + work[m_t.end() :]
        stop = True
    elif m_f:
        work = work[: m_f.start()] + " " + work[m_f.end() :]
        stop = False
    else:
        return None
    leftover = re.sub(
        r"\b(?:once\s+that\s+matches|and|then)\b|[.,;\s]+",
        " ",
        work,
        flags=re.IGNORECASE,
    ).strip()
    if leftover:
        return None
    return stop


# ---------------------------------------------------------------------------
# Value parsing
# ---------------------------------------------------------------------------

_ENUM_SYNONYMS: dict[str, dict[str, str]] = {
    "event.type": {
        "login": "LOGIN",
        "device change": "DEVICE_CHANGE",
        "sim swap": "SIM_SWAP",
        "password reset": "PASSWORD_RESET",
        "beneficiary add": "BENEFICIARY_ADD",
        "transfer": "TRANSFER",
        "a transfer": "TRANSFER",
        "mfs cash-out": "MFS_CASHOUT",
        "mfs cashout": "MFS_CASHOUT",
        "card payment": "CARD_TXN",
        "a card payment": "CARD_TXN",
        "bill payment": "BILL_PAY",
        "a bill payment": "BILL_PAY",
        "salary credit": "SALARY_CREDIT",
        "incoming remittance": "REMITTANCE_IN",
        "analyst verdict": "ANALYST_VERDICT",
    },
    "event.rail": {
        "npsb": "NPSB",
        "beftn": "BEFTN",
        "rtgs": "RTGS",
        "internal": "INTERNAL",
    },
    "event.customer.segment": {
        "student": "STUDENT",
        "students": "STUDENT",
        "salaried": "SALARIED",
        "business": "BUSINESS",
        "elderly": "ELDERLY",
        "elderly customer": "ELDERLY",
        "elderly customers": "ELDERLY",
        "expat family": "EXPAT_FAMILY",
        "expat_family": "EXPAT_FAMILY",
        "general": "GENERAL",
    },
    "event.customer.age_band": {
        "18-25": "18-25",
        "26-35": "26-35",
        "36-45": "36-45",
        "46-59": "46-59",
        "60+": "60+",
    },
    "event.entry_mode": {
        "online": "ONLINE",
        "pos": "POS",
        "point of sale": "POS",
    },
    "event.verdict": {
        "fraud": "FRAUD",
        "legit": "LEGIT",
    },
}


def _parse_single_value(raw: str, qs: _QuoteStore, fact: str | None = None) -> tuple[bool, Any]:
    """Parse a single value literal. Returns (ok, value)."""
    s = raw.strip()
    if not s:
        return False, None

    # Explicit typed wrappers
    m_num = re.fullmatch(r"(?:the\s+)?(?:number|integer|int)\s+(-?\d+)", s, re.IGNORECASE)
    if m_num:
        return True, int(m_num.group(1))

    m_str = re.fullmatch(r"(?:the\s+)?string\s+(__Q\d+__)", s, re.IGNORECASE)
    if m_str:
        q = qs.get(m_str.group(1))
        return (q is not None), q

    m_bool = re.fullmatch(r"(?:the\s+)?boolean\s+(true|false)", s, re.IGNORECASE)
    if m_bool:
        return True, m_bool.group(1).lower() == "true"

    # Quoted string
    q = qs.get(s)
    if q is not None:
        return True, q

    low = s.lower()
    if low == "true":
        return True, True
    if low == "false":
        return True, False
    if low == "null":
        return True, None

    # Plain integer (optionally followed by unit like Taka, minutes, days, times)
    m_int = re.fullmatch(
        r"(-?\d+)(?:\s+(?:taka|minutes?|mins?|days?|times?))?", s, re.IGNORECASE
    )
    if m_int:
        return True, int(m_int.group(1))

    # Enum plain words
    if fact in _ENUM_SYNONYMS:
        if low in _ENUM_SYNONYMS[fact]:
            return True, _ENUM_SYNONYMS[fact][low]
    if fact in ENUMS:
        if s in ENUMS[fact]:
            return True, s
        if s.upper() in ENUMS[fact]:
            return True, s.upper()

    return False, None


def _parse_value_list(raw: str, qs: _QuoteStore, fact: str | None = None) -> tuple[bool, list[Any]]:
    """Parse a list of values for in / not_in / contains_any."""
    s = raw.strip()
    low = s.lower()
    if re.search(r"\ban\s+empty\s+list\b", low):
        return True, []

    # Split on commas, and handle trailing 'and' / 'or'
    chunks = [c.strip() for c in s.split(",") if c.strip()]
    if len(chunks) == 1:
        # Might be '"A" or "B"' or '"A" and "B"'
        m_two = re.match(r"^(.+?)\s+(?:and|or)\s+(.+)$", chunks[0], re.IGNORECASE)
        if m_two:
            ok1, _ = _parse_single_value(m_two.group(1), qs, fact)
            ok2, _ = _parse_single_value(m_two.group(2), qs, fact)
            if ok1 and ok2:
                chunks = [m_two.group(1).strip(), m_two.group(2).strip()]

    result: list[Any] = []
    for idx, ch in enumerate(chunks):
        if idx == len(chunks) - 1 and idx > 0:
            ch = re.sub(r"^(?:and|or)\s+", "", ch, flags=re.IGNORECASE).strip()
        ok, val = _parse_single_value(ch, qs, fact)
        if not ok:
            return False, []
        result.append(val)
    return True, result


# ---------------------------------------------------------------------------
# Fact lexicon (all 36 event.*, 8 built-ins, 49 f.* features)
# ---------------------------------------------------------------------------

# Each entry: (compiled_regex, fact_name)
# Ordered from most specific to least specific!
_FACT_PATTERNS: list[tuple[re.Pattern[str], str]] = []


def _add_fact(pattern: str, fact: str) -> None:
    _FACT_PATTERNS.append((re.compile(rf"^{pattern}$", re.IGNORECASE), fact))


def _build_fact_lexicon() -> None:
    # --- Built-in facts ---
    _add_fact(
        r"(?:the\s+)?(?:account(?:'s)?\s+)?available\s+balance(?:\s+just\s+before\s+this\s+event)?|"
        r"(?:the\s+)?account\s+balance",
        "account.balance",
    )
    _add_fact(
        r"(?:the\s+)?(?:transaction\s+)?hour(?:\s+in\s+dhaka)?|"
        r"(?:the\s+)?dhaka\s+hour",
        "txn.hour",
    )
    _add_fact(
        r"(?:whether\s+)?(?:the\s+)?(?:geo|location)\s+is\s+(?:the\s+)?customer(?:'s)?\s+home\s+(?:geo|city|district|location)|"
        r"(?:whether\s+)?(?:the\s+)?transaction\s+is\s+from\s+(?:the\s+)?customer(?:'s)?\s+home\s+(?:geo|city|district|location)",
        "txn.geo_is_home",
    )
    _add_fact(
        r"(?:the\s+)?amount\s+as\s+a\s+percentage\s+of\s+(?:the\s+)?(?:customer(?:'s)?\s+)?(?:average|avg)\s+monthly\s+(?:outgoing|out)(?:\s+amount)?|"
        r"(?:the\s+)?(?:transaction\s+)?amount\s+pct\s+of\s+monthly\s+avg",
        "txn.amount_pct_of_monthly_avg",
    )
    _add_fact(
        r"(?:whether\s+)?(?:the\s+)?(?:payee|counterparty)\s+is\s+new|"
        r"(?:whether\s+)?this\s+is\s+a\s+transfer\s+to\s+a\s+new\s+payee",
        "counterparty.is_new",
    )
    _add_fact(
        r"(?:the\s+)?(?:number\s+of\s+)?days\s+since\s+(?:the\s+)?customer\s+first\s+paid\s+(?:this|the)\s+payee|"
        r"(?:the\s+)?(?:payee|counterparty)\s+first\s+seen\s+days",
        "counterparty.first_seen_days",
    )
    _add_fact(
        r"(?:whether\s+)?(?:the\s+)?(?:payee|counterparty)\s+is\s+(?:a\s+)?confirmed\s+fraud(?:ster)?",
        "counterparty.confirmed_fraud",
    )
    _add_fact(
        r"(?:the\s+)?(?:whole\s+|full\s+)?minutes\s+since\s+(?:this\s+customer\s+last\s+added\s+(?:this|the)\s+payee\s+as\s+a\s+beneficiary|beneficiary\s+add)",
        "counterparty.mins_since_beneficiary_add",
    )

    # --- Features (49) ---
    # f.mins_since_*
    _add_fact(
        r"(?:the\s+)?(?:whole\s+|full\s+)?minutes\s+since\s+(?:the\s+)?(?:customer(?:'s)?\s+)?(?:latest\s+)?(?:earlier\s+)?sim\s+swap",
        "f.mins_since_sim_swap",
    )
    _add_fact(
        r"(?:the\s+)?(?:whole\s+|full\s+)?minutes\s+since\s+(?:the\s+)?(?:customer(?:'s)?\s+)?(?:latest\s+)?(?:earlier\s+)?device\s+change",
        "f.mins_since_device_change",
    )
    _add_fact(
        r"(?:the\s+)?(?:whole\s+|full\s+)?minutes\s+since\s+(?:the\s+)?(?:customer(?:'s)?\s+)?(?:latest\s+)?(?:earlier\s+)?failed\s+login",
        "f.mins_since_fail",
    )
    _add_fact(
        r"(?:the\s+)?(?:whole\s+|full\s+)?minutes\s+since\s+(?:the\s+)?(?:customer(?:'s)?\s+)?(?:latest\s+)?(?:earlier\s+)?(?:successful\s+)?login",
        "f.mins_since_login",
    )
    _add_fact(
        r"(?:the\s+)?(?:whole\s+|full\s+)?minutes\s+since\s+(?:the\s+)?(?:account(?:'s)?\s+)?(?:latest\s+)?(?:earlier\s+)?outgoing\s+payment(?:\s*\([^)]*\))?",
        "f.mins_since_out",
    )
    _add_fact(
        r"(?:the\s+)?(?:whole\s+|full\s+)?minutes\s+since\s+(?:the\s+)?(?:customer(?:'s)?\s+)?(?:latest\s+)?(?:earlier\s+)?password\s+reset",
        "f.mins_since_reset",
    )

    # f.last_* / f.new_device
    _add_fact(
        r"(?:the\s+)?(?:memo\s+of\s+the\s+latest\s+(?:earlier\s+)?transfer(?:\s+of\s+the\s+same\s+account)?|latest\s+transfer\s+memo)",
        "f.last_memo",
    )
    _add_fact(
        r"(?:the\s+)?(?:memo\s+of\s+the\s+latest\s+(?:earlier\s+)?(?:transfer\s+or\s+mfs\s+cash-out|outgoing\s+transfer\s+or\s+cash-out)|latest\s+outgoing\s+memo)",
        "f.last_out_memo",
    )
    _add_fact(
        r"(?:the\s+)?(?:method\s+of\s+the\s+latest\s+(?:earlier\s+)?password\s+reset|latest\s+password\s+reset\s+method)",
        "f.last_reset_method",
    )
    _add_fact(
        r"(?:the\s+)?(?:new\s+device\s+(?:id\s+)?(?:of|from)\s+the\s+latest\s+(?:earlier\s+)?device\s+change|latest\s+new\s+device)",
        "f.new_device",
    )

    # f.out_count_{10,15,20,25,30}m & f.out_cnt_60m
    for n, fname in [
        (10, "f.out_count_10m"),
        (15, "f.out_count_15m"),
        (20, "f.out_count_20m"),
        (25, "f.out_count_25m"),
        (30, "f.out_count_30m"),
        (60, "f.out_cnt_60m"),
    ]:
        _add_fact(
            rf"(?:the\s+)?number\s+of\s+(?:earlier\s+)?outgoing\s+payments(?:\s*\([^)]*\))?\s+(?:from|of)\s+the\s+same\s+account\s+in\s+the\s+{n}\s+minutes\s+before\s+this\s+(?:one|event)",
            fname,
        )

    # f.out_sum_{15,30,60,90}m & f.out_sum_30m_inc
    _add_fact(
        r"(?:the\s+)?(?:total\s+|sum\s+of\s+)(?:the\s+)?(?:amount\s+of\s+|amounts?\s+over\s+)?(?:earlier\s+)?outgoing\s+payments(?:\s*\([^)]*\))?\s+(?:from|of)\s+the\s+same\s+account\s+in\s+the\s+30\s+minutes\s+before\s+this\s+(?:one|event)(?:\s*,?\s*including\s+(?:the\s+)?current\s+(?:one|event))",
        "f.out_sum_30m_inc",
    )
    for n, fname in [
        (15, "f.out_sum_15m"),
        (30, "f.out_sum_30m"),
        (60, "f.out_sum_60m"),
        (90, "f.out_sum_90m"),
    ]:
        _add_fact(
            rf"(?:the\s+)?(?:total\s+|sum\s+of\s+)(?:the\s+)?(?:amount\s+of\s+|amounts?\s+over\s+)?(?:earlier\s+)?outgoing\s+payments(?:\s*\([^)]*\))?\s+(?:from|of)\s+the\s+same\s+account\s+in\s+the\s+{n}\s+minutes\s+before\s+this\s+(?:one|event)",
            fname,
        )

    _add_fact(
        r"(?:the\s+)?(?:total\s+|sum\s+of\s+)(?:the\s+)?(?:amount\s+of\s+|amounts?\s+over\s+)?(?:earlier\s+)?transfers\s+to\s+new\s+payees\s+(?:from|of)\s+the\s+same\s+account\s+in\s+the\s+90\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.out_new_sum_90m",
    )
    _add_fact(
        r"(?:the\s+)?(?:total\s+|sum\s+of\s+)(?:the\s+)?(?:amount\s+of\s+|amounts?\s+over\s+)?(?:earlier\s+)?transfers\s+or\s+logins\s+of\s+the\s+same\s+customer\s+in\s+the\s+60\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.cust_amt_60m",
    )

    # f.failed_*
    for n, fname in [
        (20, "f.failed_logins_20m"),
        (25, "f.failed_25m"),
        (30, "f.failed_logins_30m"),
        (45, "f.failed_logins_45m"),
        (60, "f.failed_logins_60m"),
    ]:
        _add_fact(
            rf"(?:the\s+)?number\s+of\s+(?:earlier\s+)?failed\s+logins\s+(?:of|for|by)\s+the\s+same\s+customer\s+in\s+the\s+{n}\s+minutes\s+before\s+this\s+(?:one|event)",
            fname,
        )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:earlier\s+)?failed\s+logins\s+(?:of|on|from)\s+the\s+same\s+device\s+in\s+the\s+30\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.dev_fail_30m",
    )

    # f.bills_20m, f.card_*, f.cash_*
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:earlier\s+)?bill\s+payments\s+(?:of|from)\s+the\s+same\s+account\s+in\s+the\s+20\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.bills_20m",
    )
    for n, fname in [
        (5, "f.card_cnt_5m"),
        (10, "f.card_count_10m"),
        (15, "f.card_txn_15m"),
        (30, "f.card_30m"),
    ]:
        _add_fact(
            rf"(?:the\s+)?number\s+of\s+(?:earlier\s+)?card\s+payments\s+(?:of|on|with)\s+the\s+same\s+card\s+in\s+the\s+{n}\s+minutes\s+before\s+this\s+(?:one|event)",
            fname,
        )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:earlier\s+)?(?:small\s+)?card\s+payments\s+(?:of\s+100\s+taka\s+or\s+less\s+)?(?:of|on|with)\s+the\s+same\s+card\s+in\s+the\s+10\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.small_card_10m",
    )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:earlier\s+)?mfs\s+cash-outs\s+(?:of|by)\s+the\s+same\s+customer\s+in\s+the\s+60\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.cash_count_60m",
    )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:earlier\s+)?mfs\s+cash-outs\s+(?:of|from)\s+the\s+same\s+account\s+in\s+the\s+10\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.cashouts_10m",
    )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:earlier\s+)?(?:large\s+)?transfers\s+or\s+mfs\s+cash-outs\s+(?:of\s+at\s+least\s+10000\s+taka\s+)?(?:of|on|from)\s+the\s+same\s+device\s+in\s+the\s+60\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.dev_big_60m",
    )

    # Distinct features
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:different|distinct)\s+(?:mfs\s+)?agents\s+(?:used\s+by|among\s+(?:the\s+)?(?:earlier\s+)?mfs\s+cash-outs\s+of)\s+(?:the\s+same|this)\s+account\s+in\s+the\s+90\s+minutes\s+before\s+this\s+(?:one|event)(?:\s*,?\s*including\s+(?:this|the\s+current)\s+(?:one|event)|\s*\(\s*including\s+(?:this|the\s+current)\s+(?:one|event)\s*\))?",
        "f.agents_90m",
    )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:different|distinct)\s+(?:customers|people)\s+(?:among\s+(?:the\s+)?(?:earlier\s+)?logins\s+or\s+transfers\s+(?:of|on)|on)\s+the\s+same\s+device\s+in\s+the\s+60\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.dev_people_60m",
    )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:different|distinct)\s+devices\s+(?:used\s+(?:in\s+(?:earlier\s+)?logins\s+)?by|for)\s+the\s+same\s+customer\s+in\s+the\s+60\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.devices_60m",
    )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:different|distinct)\s+(?:sender\s+)?accounts\s+(?:sending\s+transfers\s+to|among\s+(?:the\s+)?(?:earlier\s+)?transfers\s+of)\s+the\s+same\s+payee(?:\s+account)?\s+in\s+the\s+30\s+minutes\s+before\s+this\s+(?:one|event)(?:\s*,?\s*including\s+(?:the\s+)?current\s+(?:one|event))",
        "f.cp_senders_30m",
    )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:different|distinct)\s+(?:sender\s+|paying\s+)?accounts\s+(?:sending\s+transfers\s+to|among\s+(?:the\s+)?(?:earlier\s+)?transfers\s+of)\s+the\s+same\s+payee(?:\s+account)?\s+in\s+the\s+15\s+minutes\s+before\s+this\s+(?:one|event)(?:\s*,?\s*including\s+(?:the\s+)?current\s+(?:one|event))",
        "f.senders_15m",
    )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:different|distinct)\s+(?:sender\s+|paying\s+)?accounts\s+(?:sending\s+transfers\s+to|among\s+(?:the\s+)?(?:earlier\s+)?transfers\s+of)\s+the\s+same\s+payee(?:\s+account)?\s+in\s+the\s+60\s+minutes\s+before\s+this\s+(?:one|event)\s*,?\s*including\s+(?:the\s+)?current\s+(?:one|event)",
        "f.senders_to_cp_60m",
    )
    _add_fact(
        r"(?:the\s+)?number\s+of\s+(?:different|distinct)\s+(?:sender\s+|paying\s+)?accounts\s+(?:sending\s+transfers\s+to|among\s+(?:the\s+)?(?:earlier\s+)?transfers\s+of)\s+the\s+same\s+payee(?:\s+account)?\s+in\s+the\s+60\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.payers_60m",
    )

    # Max features
    _add_fact(
        r"(?:the\s+)?largest\s+(?:amount\s+among\s+(?:the\s+)?(?:earlier\s+)?card\s+payments|card\s+payment\s+amount)\s+(?:of|on|with)\s+the\s+same\s+card\s+in\s+the\s+120\s+minutes\s+before\s+this\s+(?:one|event)(?:\s*,?\s*including\s+(?:the\s+)?current\s+(?:one|event))?",
        "f.card_max_120m",
    )
    _add_fact(
        r"(?:the\s+)?largest\s+(?:amount\s+among\s+(?:the\s+)?(?:earlier\s+)?card\s+payments|card\s+payment\s+amount)\s+(?:of|on|with)\s+the\s+same\s+card\s+in\s+the\s+30\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.card_max_30m",
    )
    _add_fact(
        r"(?:the\s+)?largest\s+(?:amount\s+among\s+(?:the\s+)?(?:earlier\s+)?mfs\s+cash-outs|mfs\s+cash-out\s+amount)\s+(?:of|from)\s+the\s+same\s+account\s+in\s+the\s+45\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.cash_max_45m",
    )
    _add_fact(
        r"(?:the\s+)?largest\s+(?:amount\s+among\s+(?:the\s+)?(?:earlier\s+)?transfers|transfer\s+amount)\s+(?:of|from)\s+the\s+same\s+account\s+in\s+the\s+60\s+minutes\s+before\s+this\s+(?:one|event)",
        "f.tr_max_60m",
    )

    # --- Event fields (36) ---
    _add_fact(r"(?:the\s+)?event\s+type", "event.type")
    _add_fact(r"(?:the\s+)?(?:transaction\s+)?amount", "event.amount")
    _add_fact(r"(?:the\s+)?(?:customer(?:'s)?\s+)?account(?:\s+id)?", "event.account_id")
    _add_fact(r"(?:the\s+)?customer(?:'s)?\s+id", "event.customer.id")
    _add_fact(r"(?:the\s+)?customer(?:'s)?\s+segment", "event.customer.segment")
    _add_fact(r"(?:the\s+)?customer(?:'s)?\s+age\s+band", "event.customer.age_band")
    _add_fact(
        r"(?:the\s+)?(?:customer(?:'s)?\s+account\s+age(?:\s+in\s+days)?|days\s+since\s+the\s+customer(?:'s)?\s+account\s+was\s+opened)",
        "event.customer.account_age_days",
    )
    _add_fact(
        r"(?:the\s+)?(?:customer(?:'s)?\s+)?days\s+since\s+last\s+active(?:\s+before\s+tonight)?|"
        r"(?:the\s+)?customer(?:'s)?\s+last\s+active\s+days",
        "event.customer.last_active_days",
    )
    _add_fact(
        r"(?:the\s+)?customer(?:'s)?\s+(?:average|avg)\s+monthly\s+(?:outgoing|out)(?:\s+amount)?",
        "event.customer.avg_monthly_out",
    )
    _add_fact(
        r"(?:the\s+)?customer(?:'s)?\s+home\s+(?:city|district|geo|location)",
        "event.customer.home_geo",
    )
    _add_fact(r"(?:the\s+)?(?:event\s+)?(?:geo|location|city|district)", "event.geo")
    _add_fact(r"(?:the\s+)?device(?:\s+id)?", "event.device_id")
    _add_fact(r"(?:the\s+)?(?:transfer\s+)?rail", "event.rail")
    _add_fact(r"(?:the\s+)?memo", "event.memo")
    _add_fact(r"(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+account(?:\s+id)?", "event.counterparty.account_id")
    _add_fact(r"(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+bank", "event.counterparty.bank")
    _add_fact(r"(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+name", "event.counterparty.name")
    _add_fact(
        r"(?:the\s+)?(?:payee|counterparty)(?:'s)?\s+first\s+seen(?:\s+date)?",
        "event.counterparty.first_seen",
    )
    _add_fact(r"(?:the\s+)?(?:mfs\s+)?agent(?:\s+id)?", "event.agent_id")
    _add_fact(r"(?:the\s+)?card(?:\s+id)?", "event.card_id")
    _add_fact(r"(?:the\s+)?merchant(?:'s)?\s+id", "event.merchant.id")
    _add_fact(r"(?:the\s+)?merchant(?:'s)?\s+category", "event.merchant.category")
    _add_fact(r"(?:the\s+)?merchant(?:'s)?\s+country", "event.merchant.country")
    _add_fact(r"(?:the\s+)?(?:card\s+)?entry\s+mode", "event.entry_mode")
    _add_fact(r"(?:the\s+)?biller\s+category", "event.biller_category")
    _add_fact(r"(?:the\s+)?salary\s+source", "event.source")
    _add_fact(r"(?:the\s+)?(?:remittance\s+)?source\s+country", "event.source_country")
    _add_fact(r"(?:whether\s+the\s+login\s+worked|the\s+login\s+success)", "event.success")
    _add_fact(r"(?:the\s+)?old\s+device(?:\s+id)?", "event.old_device_id")
    _add_fact(r"(?:the\s+)?new\s+device(?:\s+id)?", "event.new_device_id")
    _add_fact(r"(?:the\s+)?(?:password\s+reset\s+)?method", "event.method")
    _add_fact(r"(?:the\s+)?beneficiary(?:'s)?\s+account(?:\s+id)?", "event.beneficiary.account_id")
    _add_fact(r"(?:the\s+)?beneficiary(?:'s)?\s+bank", "event.beneficiary.bank")
    _add_fact(r"(?:the\s+)?beneficiary(?:'s)?\s+name", "event.beneficiary.name")
    _add_fact(r"(?:the\s+)?referenced\s+seq", "event.ref_seq")
    _add_fact(r"(?:the\s+)?(?:analyst\s+)?verdict", "event.verdict")


_build_fact_lexicon()


def _match_fact(phrase: str) -> str | None:
    s = phrase.strip()
    for rx, fact in _FACT_PATTERNS:
        if rx.match(s):
            return fact
    return None


# ---------------------------------------------------------------------------
# Leaf parser (idioms + <fact> <op> <value>)
# ---------------------------------------------------------------------------

# Idiomatic leaves that don't follow strict `<fact> <op> <value>` order
_IDIOM_SIM_SWAP_RE = re.compile(
    r"^(?:(?:the\s+)?customer(?:'s)?|their)\s+(?:latest\s+)?sim\s+(?:was\s+swapped|swap\s+was)\s+"
    r"(?P<val>.+)$",
    re.IGNORECASE,
)

_IDIOM_NEW_PAYEE_RE = re.compile(
    r"^(?:it's|it\s+is)\s+a\s+transfer\s+to\s+a\s+payee\s+(?:they|this\s+customer|the\s+customer)\s+"
    r"(?:have|has)\s+never\s+paid\s+before$",
    re.IGNORECASE,
)

_IDIOM_OUTGOING_COUNT_RE = re.compile(
    r"^(?:the|this)\s+account\s+(?:has\s+)?already\s+(?:sent|made)\s+"
    r"(?P<cmp>.+?)\s+outgoing\s+payments?\s*(?:\([^)]*\))?\s+"
    r"in\s+the\s+(?P<win>\d+)\s+minutes\s+before\s+this\s+(?:one|event)$",
    re.IGNORECASE,
)

_IDIOM_FAILED_LOGINS_RE = re.compile(
    r"^(?:the|this)\s+customer\s+has\s+failed\s+to\s+log\s+in\s+"
    r"(?P<cmp>.+?)\s+times?\s+in\s+the\s+(?P<win>\d+)\s+minutes\s+before\s+this\s+(?:one|event)$",
    re.IGNORECASE,
)

_IDIOM_EVENT_TYPE_RE = re.compile(
    r"^(?:it's|it\s+is|the\s+event\s+is)\s+(?:a|an)\s+(?P<etype>.+)$",
    re.IGNORECASE,
)

_IDIOM_RAIL_RE = re.compile(
    r"^(?:the\s+transfer\s+is\s+)?(?:sent\s+by|over)\s+(?P<rail>npsb|beftn|rtgs|internal)$",
    re.IGNORECASE,
)

_IDIOM_CONFIRMED_FRAUD_RE = re.compile(
    r"^(?:the\s+)?(?:payee|counterparty)\s+(?:is\s+(?:a\s+)?confirmed\s+fraud(?:ster)?|has\s+been\s+confirmed\s+as\s+a\s+fraudster(?:\s+by\s+the\s+bank(?:'s)?\s+analysts)?)$",
    re.IGNORECASE,
)

_IDIOM_GEO_HOME_RE = re.compile(
    r"^(?:the\s+)?(?:transaction|event)\s+(?:is|was)\s+(?:made\s+)?(?:at|from|in)\s+(?:the\s+)?customer(?:'s)?\s+home\s+(?:city\s+or\s+district|geo|city|district|location)$",
    re.IGNORECASE,
)

_IDIOM_GEO_NOT_HOME_RE = re.compile(
    r"^(?:the\s+)?(?:transaction|event)\s+(?:is|was)\s+not\s+(?:made\s+)?(?:at|from|in)\s+(?:the\s+)?customer(?:'s)?\s+home\s+(?:city\s+or\s+district|geo|city|district|location)$",
    re.IGNORECASE,
)

_IDIOM_SMALL_CARD_RE = re.compile(
    r"^(?:the|this)\s+card\s+(?:has\s+)?(?:already\s+)?made\s+(?P<cmp>.+?)\s+small\s+card\s+payments?\s+(?:of\s+100\s+taka\s+or\s+less\s+)?in\s+the\s+10\s+minutes\s+before\s+this\s+(?:one|event)$",
    re.IGNORECASE,
)

_IDIOM_CP_SENDERS_RE = re.compile(
    r"^(?P<cmp>.+?)\s+(?:different|distinct)\s+(?:sender\s+|paying\s+)?accounts\s+(?:have\s+)?sent\s+transfers\s+to\s+(?:this|the)\s+payee\s+in\s+the\s+(?P<win>15|30|60)\s+minutes\s+before\s+this\s+(?:one|event)(?P<inc>\s*\(including\s+this\s+(?:one|event)\)|\s*,?\s*including\s+(?:this|the\s+current)\s+(?:one|event))?$",
    re.IGNORECASE,
)

_IDIOM_BENEFICIARY_ADD_RE = re.compile(
    r"^(?:the|this)\s+customer\s+(?:last\s+)?added\s+(?:this|the)\s+payee\s+as\s+a\s+beneficiary\s+(?P<val>.+)$",
    re.IGNORECASE,
)

_IDIOM_LAST_ACTIVE_RE = re.compile(
    r"^(?:the|this)\s+customer\s+was\s+last\s+active\s+(?P<val>.+)$",
    re.IGNORECASE,
)

_IDIOM_LOGIN_WORKED_RE = re.compile(
    r"^(?:the\s+)?login\s+(succeeded|worked|failed)$",
    re.IGNORECASE,
)

_IDIOM_AGED_RE = re.compile(
    r"^(?:the\s+)?customer\s+is\s+aged\s+(60\s+or\s+more|60\+|18-25|26-35|36-45|46-59)$",
    re.IGNORECASE,
)

_IDIOM_ELDERLY_RE = re.compile(
    r"^(?:the\s+)?customer\s+is\s+(elderly|a\s+student|salaried|a\s+business|an\s+expat\s+family|general)$",
    re.IGNORECASE,
)


def _parse_boundary_expr(expr: str) -> tuple[str, int] | None:
    """Parse '60 minutes ago or less', 'at least 50000 Taka', '50000 Taka or more', 'more than 5'."""
    s = expr.strip()
    # Suffix forms: "<int> [Taka|minutes|times] [ago] or more/less"
    m = re.fullmatch(
        r"(-?\d+)(?:\s+(?:taka|minutes?|mins?|days?|times?))?(?:\s+ago)?\s+or\s+(more|less)",
        s,
        re.IGNORECASE,
    )
    if m:
        op = "gte" if m.group(2).lower() == "more" else "lte"
        return op, int(m.group(1))

    # Prefix forms: "at least <int> ...", "no more than <int> ...", "at most <int> ...", "more than <int> ...", "less than <int> ..."
    m = re.fullmatch(
        r"(at\s+least|no\s+more\s+than|at\s+most|more\s+than|greater\s+than|less\s+than)\s+"
        r"(-?\d+)(?:\s+(?:taka|minutes?|mins?|days?|times?))?(?:\s+ago)?",
        s,
        re.IGNORECASE,
    )
    if m:
        kw = re.sub(r"\s+", " ", m.group(1).lower())
        val = int(m.group(2))
        if kw == "at least":
            return "gte", val
        if kw in ("no more than", "at most"):
            return "lte", val
        if kw in ("more than", "greater than"):
            return "gt", val
        if kw == "less than":
            return "lt", val

    return None


def _parse_leaf(text: str, qs: _QuoteStore) -> dict[str, Any] | None:
    s = _strip_outer_parens(text.strip())
    if not s:
        return None

    # 1. Idioms
    if m := _IDIOM_SIM_SWAP_RE.match(s):
        b = _parse_boundary_expr(m.group("val"))
        if b:
            return {"fact": "f.mins_since_sim_swap", "op": b[0], "value": b[1]}

    if _IDIOM_NEW_PAYEE_RE.match(s):
        return {"fact": "counterparty.is_new", "op": "eq", "value": True}

    if m := _IDIOM_OUTGOING_COUNT_RE.match(s):
        win = int(m.group("win"))
        fname = {
            10: "f.out_count_10m",
            15: "f.out_count_15m",
            20: "f.out_count_20m",
            25: "f.out_count_25m",
            30: "f.out_count_30m",
            60: "f.out_cnt_60m",
        }.get(win)
        b = _parse_boundary_expr(m.group("cmp"))
        if fname and b:
            return {"fact": fname, "op": b[0], "value": b[1]}

    if m := _IDIOM_FAILED_LOGINS_RE.match(s):
        win = int(m.group("win"))
        fname = {
            20: "f.failed_logins_20m",
            25: "f.failed_25m",
            30: "f.failed_logins_30m",
            45: "f.failed_logins_45m",
            60: "f.failed_logins_60m",
        }.get(win)
        b = _parse_boundary_expr(m.group("cmp"))
        if fname and b:
            return {"fact": fname, "op": b[0], "value": b[1]}

    if m := _IDIOM_EVENT_TYPE_RE.match(s):
        ok, val = _parse_single_value(m.group("etype"), qs, "event.type")
        if ok:
            return {"fact": "event.type", "op": "eq", "value": val}

    if m := _IDIOM_RAIL_RE.match(s):
        return {"fact": "event.rail", "op": "eq", "value": m.group("rail").upper()}

    if _IDIOM_CONFIRMED_FRAUD_RE.match(s):
        return {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}

    if _IDIOM_GEO_HOME_RE.match(s):
        return {"fact": "txn.geo_is_home", "op": "eq", "value": True}

    if _IDIOM_GEO_NOT_HOME_RE.match(s):
        return {"fact": "txn.geo_is_home", "op": "eq", "value": False}

    if m := _IDIOM_SMALL_CARD_RE.match(s):
        b = _parse_boundary_expr(m.group("cmp"))
        if b:
            return {"fact": "f.small_card_10m", "op": b[0], "value": b[1]}

    if m := _IDIOM_CP_SENDERS_RE.match(s):
        win = int(m.group("win"))
        inc = bool(m.group("inc"))
        if win == 15 and inc:
            fname = "f.senders_15m"
        elif win == 30 and inc:
            fname = "f.cp_senders_30m"
        elif win == 60 and inc:
            fname = "f.senders_to_cp_60m"
        elif win == 60 and not inc:
            fname = "f.payers_60m"
        else:
            fname = None
        b = _parse_boundary_expr(m.group("cmp"))
        if fname and b:
            return {"fact": fname, "op": b[0], "value": b[1]}

    if m := _IDIOM_BENEFICIARY_ADD_RE.match(s):
        b = _parse_boundary_expr(m.group("val"))
        if b:
            return {"fact": "counterparty.mins_since_beneficiary_add", "op": b[0], "value": b[1]}

    if m := _IDIOM_LAST_ACTIVE_RE.match(s):
        b = _parse_boundary_expr(m.group("val"))
        if b:
            return {"fact": "event.customer.last_active_days", "op": b[0], "value": b[1]}

    if m := _IDIOM_LOGIN_WORKED_RE.match(s):
        worked = m.group(1).lower() != "failed"
        return {"fact": "event.success", "op": "eq", "value": worked}

    if m := _IDIOM_AGED_RE.match(s):
        band = "60+" if "60" in m.group(1) else m.group(1)
        return {"fact": "event.customer.age_band", "op": "eq", "value": band}

    if m := _IDIOM_ELDERLY_RE.match(s):
        seg_map = {
            "elderly": "ELDERLY",
            "a student": "STUDENT",
            "salaried": "SALARIED",
            "a business": "BUSINESS",
            "an expat family": "EXPAT_FAMILY",
            "general": "GENERAL",
        }
        seg = seg_map.get(re.sub(r"\s+", " ", m.group(1).lower()))
        if seg:
            return {"fact": "event.customer.segment", "op": "eq", "value": seg}

    # 2. General `<fact> <op> <value>`
    # Check is_missing first (no value)
    m_miss = re.match(
        r"^(?P<fact>.+?)\s+(?:is\s+missing\s+or\s+null|is\s+null\s+or\s+missing|is\s+missing|is\s+null)$",
        s,
        re.IGNORECASE,
    )
    if m_miss:
        fact = _match_fact(m_miss.group("fact"))
        if fact:
            return {"fact": fact, "op": "is_missing", "value": None}

    # Ordered operator patterns
    op_patterns: list[tuple[str, str]] = [
        (r"contains\s+any\s+of\s+these\s*,?\s*ignoring\s+case\s*:", "contains_any"),
        (r"contains\s+any\s+of\s*\(?\s*ignoring\s+case\s*\)?\s*:", "contains_any"),
        (r"contains\s+any\s+of\s*:", "contains_any"),
        (r"is\s+one\s+of\s+these\s*:", "in"),
        (r"is\s+one\s+of\s*:", "in"),
        (r"is\s+one\s+of\b", "in"),
        (r"is\s+none\s+of\s+these\s*:", "not_in"),
        (r"is\s+none\s+of\s*:", "not_in"),
        (r"is\s+none\s+of\b", "not_in"),
        (r"is\s+not\s+equal\s+to\b", "neq"),
        (r"does\s+not\s+equal\b", "neq"),
        (r"is\s+something\s+other\s+than\b", "neq"),
        (r"is\s+greater\s+than\s+or\s+equal\s+to\b", "gte"),
        (r"is\s+at\s+least\b", "gte"),
        (r"is\s+less\s+than\s+or\s+equal\s+to\b", "lte"),
        (r"is\s+no\s+more\s+than\b", "lte"),
        (r"is\s+at\s+most\b", "lte"),
        (r"is\s+more\s+than\b", "gt"),
        (r"is\s+greater\s+than\b", "gt"),
        (r"is\s+less\s+than\b", "lt"),
        (r"is\s+equal\s+to\b", "eq"),
        (r"equals\b", "eq"),
        (r"(?:is|was)\b", "_is_or_boundary"),
    ]

    for op_rx, op in op_patterns:
        m_op = _find_top_level(s, rf"\s+{op_rx}\s*")
        if not m_op:
            continue
        fact_str = s[: m_op.start()].strip()
        val_str = s[m_op.end() :].strip()
        fact = _match_fact(fact_str)
        if not fact:
            continue

        if op == "_is_or_boundary":
            b = _parse_boundary_expr(val_str)
            if b:
                return {"fact": fact, "op": b[0], "value": b[1]}
            ok, val = _parse_single_value(val_str, qs, fact)
            if ok:
                return {"fact": fact, "op": "eq", "value": val}
            continue

        if op in ("in", "not_in"):
            # Handle empty list phrasing: "one of an empty list of values, which is never true"
            val_clean = re.sub(
                r",?\s*which\s+is\s+(?:never|always)\s+true$", "", val_str, flags=re.IGNORECASE
            ).strip()
            ok, vals = _parse_value_list(val_clean, qs, fact)
            if ok:
                return {"fact": fact, "op": op, "value": vals}
            continue

        if op == "contains_any":
            ok, vals = _parse_value_list(val_str, qs, fact)
            if ok and all(isinstance(v, str) for v in vals):
                return {"fact": fact, "op": "contains_any", "value": vals}
            continue

        if op in ("gt", "gte", "lt", "lte"):
            ok, val = _parse_single_value(val_str, qs, fact)
            if ok and isinstance(val, int) and not isinstance(val, bool):
                return {"fact": fact, "op": op, "value": val}
            continue

        if op in ("eq", "neq"):
            ok, val = _parse_single_value(val_str, qs, fact)
            if ok:
                return {"fact": fact, "op": op, "value": val}
            continue

    return None


# ---------------------------------------------------------------------------
# Condition recursive descent parser
# ---------------------------------------------------------------------------

_EMPTY_ALL_RE = re.compile(
    r"^(?:all\s+of\s+an\s+empty\s+list\s+of\s+conditions\s+are\s+met\s*,?\s*which\s+is\s+always\s+true|"
    r"an\s+empty\s+list\s+of\s+all\s+conditions)$",
    re.IGNORECASE,
)
_EMPTY_ANY_RE = re.compile(
    r"^(?:(?:any|one)\s+of\s+an\s+empty\s+list\s+of\s+conditions\s+(?:is|are)\s+met\s*,?\s*which\s+is\s+never\s+true|"
    r"an\s+empty\s+list\s+of\s+any\s+conditions)$",
    re.IGNORECASE,
)

_COUNT_WORDS = {
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

_COLON_ALL_RE = re.compile(
    r"^(?:all\s+of\s+these|all\s+of\s+the\s+following|"
    r"(?:two|three|four|five|six|seven|eight|nine|ten|\d+)\s+things(?:\s+come\s+together)?)\s*:\s*(?P<body>.+)$",
    re.IGNORECASE,
)

_COLON_ANY_RE = re.compile(
    r"^(?:any\s+(?:one\s+)?of\s+these|any\s+of\s+the\s+following|at\s+least\s+one\s+of\s+these)\s*:\s*(?P<body>.+)$",
    re.IGNORECASE,
)


def _split_colon_items(body: str, qs: _QuoteStore, is_any: bool) -> list[dict[str, Any]] | None:
    raw_items = _split_top_level_commas(body)
    # Handle 2-item list without comma: "A and B" or "A or B"
    if len(raw_items) == 1:
        kw = "or" if is_any else "and"
        # Try splitting on top-level ' and ' / ' or '
        s = raw_items[0]
        i = 0
        depth = 0
        rx = re.compile(rf"\s+{kw}\s+", re.IGNORECASE)
        while i < len(s):
            if s[i] == "(":
                depth += 1
            elif s[i] == ")":
                depth = max(0, depth - 1)
            elif depth == 0:
                m = rx.match(s, i)
                if m:
                    left = _parse_condition(s[: m.start()], qs)
                    right = _parse_condition(s[m.end() :], qs)
                    if left is not None and right is not None:
                        return [left, right]
            i += 1

    items: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_items):
        item_str = raw.strip()
        if idx == len(raw_items) - 1 and idx > 0:
            item_str = re.sub(r"^(?:and|or)\s+", "", item_str, flags=re.IGNORECASE).strip()
        parsed = _parse_condition(item_str, qs)
        if parsed is None:
            return None
        items.append(parsed)
    return items


def _split_flat_conjunction(text: str, qs: _QuoteStore) -> dict[str, Any] | None:
    """Split flat 'A, and B, and C' or 'A, or B' at top level (paren depth 0)."""
    # Find candidate split points: ', and on top of both of those ', ', and ', ' and ', ', or ', ' or '
    sep_rx = re.compile(
        r"(?:,\s+and\s+on\s+top\s+of\s+both\s+of\s+those\s+|,\s+and\s+|\s+and\s+|,\s+or\s+|\s+or\s+)",
        re.IGNORECASE,
    )
    splits: list[tuple[int, int, str]] = []
    depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            depth = max(0, depth - 1)
            i += 1
        elif depth == 0:
            m = sep_rx.match(text, i)
            if m:
                kind = "or" if "or" in m.group(0).lower() else "and"
                splits.append((m.start(), m.end(), kind))
                i = m.end()
            else:
                i += 1
        else:
            i += 1

    if not splits:
        return None

    # Try greedy left-to-right parsing so 'X or more' / 'missing or null' / 'either A or B' are not split
    def _try_split_all(kind_target: str) -> list[dict[str, Any]] | None:
        # Backtracking split at positions matching kind_target
        relevant = [sp for sp in splits if sp[2] == kind_target]
        if not relevant:
            return None

        def _rec(start_idx: int) -> list[dict[str, Any]] | None:
            sub = text[start_idx:].strip()
            # If the whole remainder is a single valid condition (e.g. 'either A or B'), take it
            single = _parse_condition_no_flat(sub, qs)
            if single is not None and start_idx > 0:
                return [single]
            for sp_start, sp_end, _ in relevant:
                if sp_start <= start_idx:
                    continue
                left_str = text[start_idx:sp_start].strip()
                left_cond = _parse_condition_no_flat(left_str, qs)
                if left_cond is not None:
                    rest = _rec(sp_end)
                    if rest is not None:
                        return [left_cond] + rest
            return None

        return _rec(0)

    # Only allow all-AND or all-OR at the same flat level (never bare mixed A and B or C)
    res_and = _try_split_all("and")
    if res_and and len(res_and) >= 2:
        return {"all": res_and}
    res_or = _try_split_all("or")
    if res_or and len(res_or) >= 2:
        return {"any": res_or}
    return None


def _parse_condition_no_flat(text: str, qs: _QuoteStore) -> dict[str, Any] | None:
    s = _strip_outer_parens(text.strip())
    if not s:
        return None

    if _EMPTY_ALL_RE.match(s):
        return {"all": []}
    if _EMPTY_ANY_RE.match(s):
        return {"any": []}

    # Negation: "it is not the case that ..."
    m_not = re.match(r"^it\s+is\s+not\s+the\s+case\s+that\s+(?P<inner>.+)$", s, re.IGNORECASE)
    if m_not:
        inner = _parse_condition(m_not.group("inner"), qs)
        if inner is not None:
            return {"not": inner}
        return None

    # Colon lists
    if m := _COLON_ALL_RE.match(s):
        items = _split_colon_items(m.group("body"), qs, is_any=False)
        if items is not None:
            return {"all": items}
        return None

    if m := _COLON_ANY_RE.match(s):
        items = _split_colon_items(m.group("body"), qs, is_any=True)
        if items is not None:
            return {"any": items}
        return None

    # "both <A> and <B>"
    m_both = re.match(r"^both\s+(?P<body>.+)$", s, re.IGNORECASE)
    if m_both:
        body = m_both.group("body")
        depth = 0
        i = 0
        rx = re.compile(r"\s+and\s+", re.IGNORECASE)
        while i < len(body):
            if body[i] == "(":
                depth += 1
            elif body[i] == ")":
                depth = max(0, depth - 1)
            elif depth == 0:
                m_and = rx.match(body, i)
                if m_and:
                    c1 = _parse_condition(body[: m_and.start()], qs)
                    c2 = _parse_condition(body[m_and.end() :], qs)
                    if c1 is not None and c2 is not None:
                        return {"all": [c1, c2]}
            i += 1
        return None

    # "either <A> or <B>"
    m_either = re.match(r"^either\s+(?P<body>.+)$", s, re.IGNORECASE)
    if m_either:
        body = m_either.group("body")
        depth = 0
        i = 0
        rx = re.compile(r"\s+or\s+", re.IGNORECASE)
        while i < len(body):
            if body[i] == "(":
                depth += 1
            elif body[i] == ")":
                depth = max(0, depth - 1)
            elif depth == 0:
                m_or = rx.match(body, i)
                if m_or:
                    c1 = _parse_condition(body[: m_or.start()], qs)
                    c2 = _parse_condition(body[m_or.end() :], qs)
                    if c1 is not None and c2 is not None:
                        return {"any": [c1, c2]}
            i += 1
        return None

    return _parse_leaf(s, qs)


def _parse_condition(text: str, qs: _QuoteStore) -> dict[str, Any] | None:
    s = _strip_outer_parens(text.strip())
    if not s:
        return None

    res = _parse_condition_no_flat(s, qs)
    if res is not None:
        return res

    return _split_flat_conjunction(s, qs)


# ---------------------------------------------------------------------------
# Top-level rule parser
# ---------------------------------------------------------------------------


def parse_rule(text: str) -> dict[str, Any] | None:
    """Parse a Night Watch English rule into {when, then, stop}, or None if not understood."""
    if not isinstance(text, str) or not text.strip():
        return None

    qs = _QuoteStore()
    masked = qs.mask(text.strip())

    cond_str: str | None = None
    outcome_dict: dict[str, Any] | None = None

    # Pattern A: Condition-first ("If <cond>, [then] <outcome>." / "When <cond>, <outcome>.")
    m_cond_first = re.match(r"^(?:if|when|whenever)\s+(?P<rest>.+)$", masked, re.IGNORECASE)
    if m_cond_first:
        rest = m_cond_first.group("rest").strip()
        # Try splitting at ', then ' or ', (approve|hold|decline) it'
        split_rx = re.compile(
            r",\s*(?:then\s+)?(?=(?:approve|hold|decline)\s+it\b)", re.IGNORECASE
        )
        # Find all candidate split points at paren depth 0
        candidates: list[int] = []
        depth = 0
        i = 0
        while i < len(rest):
            if rest[i] == "(":
                depth += 1
            elif rest[i] == ")":
                depth = max(0, depth - 1)
            elif depth == 0:
                m = split_rx.match(rest, i)
                if m:
                    candidates.append(i)
            i += 1

        for pos in candidates:
            c_part = rest[:pos].strip()
            o_part = rest[pos:].lstrip(", ").strip()
            o_part = re.sub(r"^then\s+", "", o_part, flags=re.IGNORECASE).strip()
            out = _parse_outcome(o_part, require_stop=True)
            if out is not None:
                cond = _parse_condition(c_part, qs)
                if cond is not None:
                    cond_str = c_part
                    outcome_dict = out
                    compiled = {"when": cond, "then": out["then"], "stop": out["stop"]}
                    return compiled if validate_compiled_rule(compiled) else None

    # Pattern B: Outcome-first ("Decline it ... when <cond>. Once that matches, ...")
    m_out_first = re.match(
        r"^(?P<out_head>(?:approve|hold|decline)\s+it\b.+?)\s+(?:when|if)\s+(?P<rest>.+)$",
        masked,
        re.IGNORECASE,
    )
    if m_out_first:
        out_head = m_out_first.group("out_head").strip().rstrip(",")
        rest = m_out_first.group("rest").strip()

        # Check if stop is in a trailing sentence after '.'
        m_dot = _find_top_level(rest, r"\.\s+")
        if m_dot:
            c_part = rest[: m_dot.start()].strip()
            stop_part = rest[m_dot.end() :].strip()
            out = _parse_outcome(out_head, require_stop=False)
            stop_val = _parse_stop_only(stop_part)
            if out is not None and out["stop"] is None and stop_val is not None:
                cond = _parse_condition(c_part, qs)
                if cond is not None:
                    compiled = {"when": cond, "then": out["then"], "stop": stop_val}
                    return compiled if validate_compiled_rule(compiled) else None
        else:
            # Maybe stop was already inside out_head
            out = _parse_outcome(out_head, require_stop=True)
            if out is not None:
                c_part = rest.rstrip(".").strip()
                cond = _parse_condition(c_part, qs)
                if cond is not None:
                    compiled = {"when": cond, "then": out["then"], "stop": out["stop"]}
                    return compiled if validate_compiled_rule(compiled) else None

    return None
