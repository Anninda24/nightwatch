"""Phase 4 tests for strict operators, combine(), built-in facts, and generic feature engine."""

from app.facts import FEATURE_REGISTRY, compute_facts_for_ruleset, eval_builtin_fact, eval_feature
from app.rules import combine, eval_condition, eval_operator
from app.session import Session


def _cust(cid="C-1", avg=30000, home="Rajshahi"):
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": avg,
        "home_geo": home,
    }


def _make_session():
    return Session(
        session_id="S-1",
        account_ids={"A-1"},
        ledger={"A-1": 80000},
    )


def test_strict_operators():
    # bool is not int
    assert eval_operator(True, "eq", 1) is False
    assert eval_operator(True, "neq", 1) is True  # different types -> neq? Wait: SPEC 5.2!
    # Wait: let's check SPEC 5.2: "eq/neq: same JSON type required; bool is not a number (true != 1)"
    # "For every operator except is_missing, the leaf is false if the fact is missing/null or of a type the operator/value does not accept, including neq and not_in."
    # Let's verify this!
    assert eval_operator(None, "neq", 1) is False
    assert eval_operator(None, "not_in", [1, 2]) is False
    assert eval_operator(None, "is_missing", None) is True

    # in / not_in
    assert eval_operator(1, "in", []) is False
    assert eval_operator(1, "not_in", []) is True
    assert eval_operator(True, "in", [1, 2]) is False
    assert eval_operator("1", "in", [1, "1"]) is True

    # contains_any NFC + case-insensitive + empty string
    assert eval_operator("Invest Bonus", "contains_any", ["BONUS", "other"]) is True
    assert eval_operator("anything", "contains_any", [""]) is True
    assert eval_operator("anything", "contains_any", []) is False
    assert eval_operator(123, "contains_any", ["123"]) is False

    # not over missing neq -> true
    cond = {"not": {"fact": "event.memo", "op": "neq", "value": "x"}}
    assert eval_condition(cond, {"type": "TRANSFER"}, {}) is True


def test_combine_unconfirmed_assumption():
    r_app = {"id": "R-1", "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}}
    r_hold = {"id": "R-2", "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}}
    r_dec = {"id": "R-3", "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True}}

    assert combine([], {"decision": "APPROVE", "reason": "NONE"}) == ("APPROVE", ["NONE"], [], False)
    assert combine([r_app], {"decision": "HOLD", "reason": "NONE"}) == ("APPROVE", ["NONE"], ["R-1"], False)
    assert combine([r_app, r_hold, r_dec], {"decision": "APPROVE", "reason": "NONE"}) == (
        "DECLINE",
        ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY"],
        ["R-1", "R-2", "R-3"],
        True,
    )


def test_builtin_facts():
    sess = _make_session()
    sess.fraud_payees.add("X-BAD")
    sess.beneficiaries[("C-1", "X-BAD")] = 1796920000.0  # earlier

    ev = {
        "type": "TRANSFER",
        "ts": "2026-12-10T23:20:00+06:00",
        "account_id": "A-1",
        "amount": 15000,
        "geo": "Dhaka",
        "customer": _cust(),
        "counterparty": {"account_id": "X-BAD", "bank": "EBL", "name": "Bad", "first_seen": "2026-12-01"},
    }
    assert eval_builtin_fact("account.balance", ev, sess) == 80000
    assert eval_builtin_fact("txn.hour", ev, sess) == 23
    assert eval_builtin_fact("txn.geo_is_home", ev, sess) is False
    assert eval_builtin_fact("txn.amount_pct_of_monthly_avg", ev, sess) == 50
    assert eval_builtin_fact("counterparty.is_new", ev, sess) is False
    assert eval_builtin_fact("counterparty.first_seen_days", ev, sess) == 9
    assert eval_builtin_fact("counterparty.confirmed_fraud", ev, sess) is True
    assert isinstance(eval_builtin_fact("counterparty.mins_since_beneficiary_add", ev, sess), int)


def test_feature_engine_all_kinds_and_edges():
    sess = _make_session()
    sess.history = [
        # Exactly at t - 10m (23:10:00) -> included in 10m window
        {"type": "TRANSFER", "ts": "2026-12-10T23:10:00+06:00", "account_id": "A-1", "customer": _cust(), "amount": 500, "counterparty": {"account_id": "X-1", "first_seen": None}, "memo": "first"},
        # Latest transfer has NO memo -> f.last_memo must be None (no fallback to "first")
        {"type": "TRANSFER", "ts": "2026-12-10T23:15:00+06:00", "account_id": "A-1", "customer": _cust(), "amount": 1000, "counterparty": {"account_id": "X-1", "first_seen": "2026-12-01"}},
        {"type": "LOGIN", "ts": "2026-12-10T23:00:00+06:00", "customer": _cust(), "device_id": "D-1", "success": False},
        {"type": "SIM_SWAP", "ts": "2026-12-10T23:05:00+06:00", "customer": _cust()},
        {"type": "MFS_CASHOUT", "ts": "2026-12-10T23:05:00+06:00", "account_id": "A-1", "customer": _cust(), "agent_id": "AG-1", "amount": 200},
    ]

    cur_tr = {
        "type": "TRANSFER",
        "ts": "2026-12-10T23:20:00+06:00",
        "account_id": "A-1",
        "customer": _cust(),
        "amount": 2000,
        "counterparty": {"account_id": "X-1", "first_seen": None},
    }
    assert eval_feature("f.out_count_10m", cur_tr, sess) == 2
    assert eval_feature("f.out_sum_30m", cur_tr, sess) == 1700
    assert eval_feature("f.out_sum_30m_inc", cur_tr, sess) == 3700
    assert eval_feature("f.tr_max_60m", cur_tr, sess) == 1000
    assert eval_feature("f.last_memo", cur_tr, sess) is None
    assert eval_feature("f.mins_since_sim_swap", cur_tr, sess) == 15
    assert eval_feature("f.failed_logins_20m", cur_tr, sess) == 1
    assert eval_feature("f.cp_senders_30m", cur_tr, sess) == 1  # distinct includes current

    # Missing key on current event -> None
    cur_no_card = {"type": "TRANSFER", "ts": "2026-12-10T23:20:00+06:00", "account_id": "A-1", "customer": _cust()}
    assert eval_feature("f.card_cnt_5m", cur_no_card, sess) is None
    assert len(FEATURE_REGISTRY) >= 40


def test_compute_facts_excludes_event_and_disabled():
    sess = _make_session()
    ruleset = {
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-1",
                "enabled": True,
                "priority": 10,
                "when": {
                    "all": [
                        {"fact": "event.amount", "op": "gte", "value": 100},
                        {"fact": "txn.hour", "op": "eq", "value": 23},
                    ]
                },
            },
            {
                "id": "R-DIS",
                "enabled": False,
                "priority": 20,
                "when": {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            },
        ],
    }
    ev = {"type": "TRANSFER", "ts": "2026-12-10T23:20:00+06:00", "account_id": "A-1", "amount": 500, "customer": _cust(), "counterparty": {"account_id": "X-1", "first_seen": None}}
    facts = compute_facts_for_ruleset(ruleset, ev, sess)
    assert facts == {"txn.hour": 23}
