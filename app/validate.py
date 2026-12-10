"""Hand-written request validator for Night Watch /decide events."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

EVENT_TYPES = frozenset({
    "SESSION_START",
    "SESSION_END",
    "RULES_UPDATE",
    "LOGIN",
    "SIM_SWAP",
    "DEVICE_CHANGE",
    "PASSWORD_RESET",
    "BENEFICIARY_ADD",
    "TRANSFER",
    "MFS_CASHOUT",
    "CARD_TXN",
    "BILL_PAY",
    "SALARY_CREDIT",
    "REMITTANCE_IN",
    "ANALYST_VERDICT",
})

SEGMENTS = frozenset({"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"})
AGE_BANDS = frozenset({"18-25", "26-35", "36-45", "46-59", "60+"})
RAILS = frozenset({"NPSB", "BEFTN", "RTGS", "INTERNAL"})
ENTRY_MODES = frozenset({"ONLINE", "POS"})
VERDICTS = frozenset({"FRAUD", "LEGIT"})
DECISIONS = frozenset({"APPROVE", "HOLD", "DECLINE"})
REASONS = frozenset({
    "ACCOUNT_TAKEOVER",
    "MULE_ACTIVITY",
    "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING",
    "DORMANT_REACTIVATION",
    "NONE",
})
MONEY_IN_TYPES = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY_OUT_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
MONEY_TYPES = MONEY_IN_TYPES | MONEY_OUT_TYPES

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ValidationError(Exception):
    """Raised when an incoming /decide payload fails validation."""

    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code
        super().__init__(f"{status} {code}")


def is_real_int(val: Any) -> bool:
    """Return True iff val is a JSON integer (not a bool or float)."""
    return isinstance(val, int) and not isinstance(val, bool)


def is_valid_ts(val: Any) -> bool:
    """Return True iff val is a valid YYYY-MM-DDTHH:MM:SS+06:00 timestamp."""
    if not isinstance(val, str) or not TS_RE.match(val):
        return False
    try:
        datetime.fromisoformat(val)
        return True
    except ValueError:
        return False


def is_valid_date(val: Any) -> bool:
    """Return True iff val is a valid YYYY-MM-DD calendar date."""
    if not isinstance(val, str) or not DATE_RE.match(val):
        return False
    try:
        datetime.strptime(val, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _require_field(obj: dict[str, Any], key: str) -> Any:
    if key not in obj or obj[key] is None:
        raise ValidationError(400, "MISSING_FIELD")
    return obj[key]


def _require_str(obj: dict[str, Any], key: str) -> str:
    val = _require_field(obj, key)
    if not isinstance(val, str):
        raise ValidationError(400, "INVALID_FIELD")
    return val


def _require_int(obj: dict[str, Any], key: str, *, min_val: int | None = None) -> int:
    val = _require_field(obj, key)
    if not is_real_int(val):
        raise ValidationError(400, "INVALID_FIELD")
    if min_val is not None and val < min_val:
        raise ValidationError(400, "INVALID_FIELD")
    return val


def _require_bool(obj: dict[str, Any], key: str) -> bool:
    val = _require_field(obj, key)
    if not isinstance(val, bool):
        raise ValidationError(400, "INVALID_FIELD")
    return val


def _require_ts(obj: dict[str, Any], key: str) -> str:
    val = _require_field(obj, key)
    if not is_valid_ts(val):
        raise ValidationError(400, "INVALID_FIELD")
    return val


def _require_enum(obj: dict[str, Any], key: str, allowed: frozenset[str]) -> str:
    val = _require_str(obj, key)
    if val not in allowed:
        raise ValidationError(400, "INVALID_FIELD")
    return val


def _require_dict(obj: dict[str, Any], key: str) -> dict[str, Any]:
    val = _require_field(obj, key)
    if not isinstance(val, dict):
        raise ValidationError(400, "INVALID_FIELD")
    return val


def _validate_customer(event: dict[str, Any]) -> None:
    cust = _require_dict(event, "customer")
    _require_str(cust, "id")
    _require_enum(cust, "segment", SEGMENTS)
    _require_enum(cust, "age_band", AGE_BANDS)
    _require_int(cust, "account_age_days")
    _require_int(cust, "last_active_days")
    _require_int(cust, "avg_monthly_out", min_val=0)
    _require_str(cust, "home_geo")


def _validate_ruleset(rules: dict[str, Any]) -> None:
    _require_str(rules, "version")
    default = _require_dict(rules, "default")
    _require_enum(default, "decision", DECISIONS)
    _require_enum(default, "reason", REASONS)
    rule_list = _require_field(rules, "rules")
    if not isinstance(rule_list, list):
        raise ValidationError(400, "INVALID_FIELD")
    for r in rule_list:
        if not isinstance(r, dict):
            raise ValidationError(400, "INVALID_FIELD")
        _require_str(r, "id")
        _require_int(r, "priority")
        _require_bool(r, "enabled")
        _require_str(r, "text")


def parse_and_validate(raw_body: bytes) -> dict[str, Any]:
    """Parse raw JSON bytes and validate the event structure.

    Raises ValidationError(status, code) on any error.
    """
    try:
        data = json.loads(raw_body)
    except Exception as exc:
        raise ValidationError(400, "MALFORMED_JSON") from exc

    if not isinstance(data, dict):
        raise ValidationError(400, "MALFORMED_JSON")

    # Envelope
    _require_str(data, "session_id")
    _require_int(data, "seq", min_val=1)
    event_type = _require_str(data, "type")
    if event_type not in EVENT_TYPES:
        raise ValidationError(400, "UNKNOWN_TYPE")
    _require_ts(data, "ts")

    if "received_at" in data and data["received_at"] is not None:
        if not is_valid_ts(data["received_at"]):
            raise ValidationError(400, "INVALID_FIELD")

    # Per-type validation
    if event_type == "SESSION_START":
        cfg = _require_dict(data, "config")
        _require_ts(cfg, "night_start")
        _require_ts(cfg, "night_end")
        _require_int(cfg, "hold_capacity_per_hour", min_val=0)
        _require_int(cfg, "gap_timeout_ms", min_val=0)
        accounts = _require_field(cfg, "accounts")
        if not isinstance(accounts, list):
            raise ValidationError(400, "INVALID_FIELD")
        for acc in accounts:
            if not isinstance(acc, dict):
                raise ValidationError(400, "INVALID_FIELD")
            _require_str(acc, "account_id")
            _require_str(acc, "customer_id")
            _require_int(acc, "balance")
        rules = _require_dict(cfg, "rules")
        _validate_ruleset(rules)
    elif event_type == "SESSION_END":
        pass
    elif event_type == "RULES_UPDATE":
        rules = _require_dict(data, "rules")
        _validate_ruleset(rules)
    elif event_type == "LOGIN":
        _validate_customer(data)
        _require_str(data, "device_id")
        _require_str(data, "geo")
        _require_bool(data, "success")
    elif event_type == "SIM_SWAP":
        _validate_customer(data)
    elif event_type == "DEVICE_CHANGE":
        _validate_customer(data)
        _require_str(data, "old_device_id")
        _require_str(data, "new_device_id")
    elif event_type == "PASSWORD_RESET":
        _validate_customer(data)
        _require_str(data, "device_id")
        _require_str(data, "method")
    elif event_type == "BENEFICIARY_ADD":
        _validate_customer(data)
        ben = _require_dict(data, "beneficiary")
        _require_str(ben, "account_id")
        _require_str(ben, "bank")
        _require_str(ben, "name")
    elif event_type == "TRANSFER":
        _validate_customer(data)
        _require_str(data, "account_id")
        _require_int(data, "amount", min_val=1)
        _require_enum(data, "rail", RAILS)
        _require_str(data, "device_id")
        _require_str(data, "geo")
        cp = _require_dict(data, "counterparty")
        _require_str(cp, "account_id")
        _require_str(cp, "bank")
        _require_str(cp, "name")
        if "first_seen" not in cp:
            raise ValidationError(400, "MISSING_FIELD")
        if cp["first_seen"] is not None and not is_valid_date(cp["first_seen"]):
            raise ValidationError(400, "INVALID_FIELD")
        if "memo" in data and data["memo"] is not None and not isinstance(data["memo"], str):
            raise ValidationError(400, "INVALID_FIELD")
    elif event_type == "MFS_CASHOUT":
        _validate_customer(data)
        _require_str(data, "account_id")
        _require_int(data, "amount", min_val=1)
        _require_str(data, "agent_id")
        _require_str(data, "geo")
        if "memo" in data and data["memo"] is not None and not isinstance(data["memo"], str):
            raise ValidationError(400, "INVALID_FIELD")
    elif event_type == "CARD_TXN":
        _validate_customer(data)
        _require_str(data, "account_id")
        _require_int(data, "amount", min_val=1)
        _require_str(data, "card_id")
        merch = _require_dict(data, "merchant")
        _require_str(merch, "id")
        _require_str(merch, "category")
        _require_str(merch, "country")
        _require_enum(data, "entry_mode", ENTRY_MODES)
    elif event_type == "BILL_PAY":
        _validate_customer(data)
        _require_str(data, "account_id")
        _require_int(data, "amount", min_val=1)
        _require_str(data, "biller_category")
    elif event_type == "SALARY_CREDIT":
        _validate_customer(data)
        _require_str(data, "account_id")
        _require_int(data, "amount", min_val=1)
        _require_str(data, "source")
    elif event_type == "REMITTANCE_IN":
        _validate_customer(data)
        _require_str(data, "account_id")
        _require_int(data, "amount", min_val=1)
        _require_str(data, "source_country")
    elif event_type == "ANALYST_VERDICT":
        _require_int(data, "ref_seq", min_val=1)
        _require_enum(data, "verdict", VERDICTS)

    return data


def validate_session_and_accounts(event: dict[str, Any], account_ids: set[str] | None) -> None:
    """Validate session existence and account membership for money events.

    account_ids is None if no SESSION_START has been seen for this session_id.
    Raises ValidationError(400, UNKNOWN_SESSION | UNKNOWN_ACCOUNT).
    """
    event_type = event["type"]
    if event_type != "SESSION_START" and account_ids is None:
        raise ValidationError(400, "UNKNOWN_SESSION")

    if event_type in MONEY_TYPES:
        assert account_ids is not None
        if event["account_id"] not in account_ids:
            raise ValidationError(400, "UNKNOWN_ACCOUNT")
        if event_type == "TRANSFER" and event["rail"] == "INTERNAL":
            if event["counterparty"]["account_id"] not in account_ids:
                raise ValidationError(400, "UNKNOWN_ACCOUNT")
