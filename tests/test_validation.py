"""Phase 1 tests for hand-written request validation."""

import copy
import json

import pytest

from app.validate import ValidationError, parse_and_validate, validate_session_and_accounts


def _base_customer():
    return {
        "id": "C-1",
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": 0,
        "home_geo": "Dhaka",
    }


def _base_transfer():
    return {
        "session_id": "S-1",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:40:00+06:00",
        "customer": _base_customer(),
        "account_id": "A-1",
        "amount": 500,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-1",
            "bank": "Test Bank",
            "name": "Receiver",
            "first_seen": None,
        },
    }


def _assert_err(payload_bytes: bytes, expected_code: str):
    with pytest.raises(ValidationError) as exc_info:
        parse_and_validate(payload_bytes)
    assert exc_info.value.status == 400
    assert exc_info.value.code == expected_code


def test_malformed_json():
    _assert_err(b"{bad", "MALFORMED_JSON")
    _assert_err(b"[]", "MALFORMED_JSON")
    _assert_err(b'"hello"', "MALFORMED_JSON")
    _assert_err(b"null", "MALFORMED_JSON")


def test_unknown_type():
    ev = _base_transfer()
    ev["type"] = "WIRE_TRANSFER"
    _assert_err(json.dumps(ev).encode(), "UNKNOWN_TYPE")


def test_missing_and_null_fields():
    ev = _base_transfer()
    del ev["amount"]
    _assert_err(json.dumps(ev).encode(), "MISSING_FIELD")

    ev = _base_transfer()
    ev["amount"] = None
    _assert_err(json.dumps(ev).encode(), "MISSING_FIELD")

    # counterparty.first_seen key is required, value may be null
    ev = _base_transfer()
    del ev["counterparty"]["first_seen"]
    _assert_err(json.dumps(ev).encode(), "MISSING_FIELD")

    # null first_seen is valid
    ev = _base_transfer()
    parsed = parse_and_validate(json.dumps(ev).encode())
    assert parsed["counterparty"]["first_seen"] is None


def test_invalid_field_types_and_ranges():
    # bool is not int
    for bad_amt in (True, False, 500.0, "500", 0, -10):
        ev = _base_transfer()
        ev["amount"] = bad_amt
        _assert_err(json.dumps(ev).encode(), "INVALID_FIELD")

    # seq must be >= 1 and real int
    for bad_seq in (0, -1, True, 1.0, "1"):
        ev = _base_transfer()
        ev["seq"] = bad_seq
        _assert_err(json.dumps(ev).encode(), "INVALID_FIELD")

    # timestamp format & calendar check
    for bad_ts in (
        "2026-12-10T22:40:00Z",
        "2026-12-10 22:40:00+06:00",
        "2026-02-30T22:40:00+06:00",
        12345,
    ):
        ev = _base_transfer()
        ev["ts"] = bad_ts
        _assert_err(json.dumps(ev).encode(), "INVALID_FIELD")

    # enum checks
    ev = _base_transfer()
    ev["rail"] = "SWIFT"
    _assert_err(json.dumps(ev).encode(), "INVALID_FIELD")

    ev = _base_transfer()
    ev["customer"]["segment"] = "VIP"
    _assert_err(json.dumps(ev).encode(), "INVALID_FIELD")

    ev = _base_transfer()
    ev["counterparty"]["first_seen"] = "2026-02-31"
    _assert_err(json.dumps(ev).encode(), "INVALID_FIELD")


def test_optional_and_extra_fields_allowed():
    ev = _base_transfer()
    ev["extra_top"] = {"nested": [1, 2, 3]}
    ev["customer"]["extra_cust"] = "ignored"
    ev["memo"] = None
    parsed = parse_and_validate(json.dumps(ev).encode())
    assert parsed["session_id"] == "S-1"


def test_all_15_event_types_valid():
    base_env = {"session_id": "S-1", "seq": 2, "ts": "2026-12-10T22:40:00+06:00"}
    events = [
        {
            **base_env,
            "seq": 1,
            "type": "SESSION_START",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 1500,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}],
                "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
            },
        },
        {**base_env, "type": "SESSION_END"},
        {
            **base_env,
            "type": "RULES_UPDATE",
            "rules": {"version": "R-2", "default": {"decision": "HOLD", "reason": "NONE"}, "rules": []},
        },
        {**base_env, "type": "LOGIN", "customer": _base_customer(), "device_id": "D-1", "geo": "Dhaka", "success": True},
        {**base_env, "type": "SIM_SWAP", "customer": _base_customer()},
        {**base_env, "type": "DEVICE_CHANGE", "customer": _base_customer(), "old_device_id": "D-1", "new_device_id": "D-2"},
        {**base_env, "type": "PASSWORD_RESET", "customer": _base_customer(), "device_id": "D-1", "method": "SMS_OTP"},
        {
            **base_env,
            "type": "BENEFICIARY_ADD",
            "customer": _base_customer(),
            "beneficiary": {"account_id": "X-1", "bank": "EBL", "name": "Bob"},
        },
        _base_transfer(),
        {**base_env, "type": "MFS_CASHOUT", "customer": _base_customer(), "account_id": "A-1", "amount": 100, "agent_id": "AG-1", "geo": "Dhaka"},
        {
            **base_env,
            "type": "CARD_TXN",
            "customer": _base_customer(),
            "account_id": "A-1",
            "amount": 100,
            "card_id": "CARD-1",
            "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"},
            "entry_mode": "POS",
        },
        {**base_env, "type": "BILL_PAY", "customer": _base_customer(), "account_id": "A-1", "amount": 200, "biller_category": "ELECTRICITY"},
        {**base_env, "type": "SALARY_CREDIT", "customer": _base_customer(), "account_id": "A-1", "amount": 50000, "source": "ACME"},
        {**base_env, "type": "REMITTANCE_IN", "customer": _base_customer(), "account_id": "A-1", "amount": 20000, "source_country": "AE"},
        {**base_env, "type": "ANALYST_VERDICT", "ref_seq": 6, "verdict": "FRAUD"},
    ]
    for ev in events:
        parsed = parse_and_validate(json.dumps(ev).encode())
        assert parsed["type"] == ev["type"]


def test_unknown_session_and_unknown_account():
    ev = _base_transfer()
    with pytest.raises(ValidationError) as exc:
        validate_session_and_accounts(ev, None)
    assert exc.value.status == 400 and exc.value.code == "UNKNOWN_SESSION"

    with pytest.raises(ValidationError) as exc:
        validate_session_and_accounts(ev, {"A-999"})
    assert exc.value.status == 400 and exc.value.code == "UNKNOWN_ACCOUNT"

    # INTERNAL transfer with unknown counterparty.account_id
    internal_ev = copy.deepcopy(ev)
    internal_ev["rail"] = "INTERNAL"
    internal_ev["counterparty"]["account_id"] = "A-999"
    with pytest.raises(ValidationError) as exc:
        validate_session_and_accounts(internal_ev, {"A-1"})
    assert exc.value.status == 400 and exc.value.code == "UNKNOWN_ACCOUNT"

    # INTERNAL transfer with known counterparty.account_id passes
    internal_ev["counterparty"]["account_id"] = "A-2"
    validate_session_and_accounts(internal_ev, {"A-1", "A-2"})
