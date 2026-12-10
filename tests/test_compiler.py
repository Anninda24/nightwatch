"""Tests for Phase 5: keyword_table, validate, cache, parser, llm, compiler, and renderer."""

from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.compiler import compile_rule, compile_ruleset
from app.compiler.cache import RuleCache
from app.compiler.keyword_table import ALL_FACTS, FEATURES
from app.compiler.parser import parse_rule
from app.compiler.validate import validate_compiled_rule, validate_compiled_rule_with_reason
from tests.render import random_ast, render_rule


# ---------------------------------------------------------------------------
# 1. Gold Night 0 R-1 & R-2 exact AST tests (Rule Language §1.7)
# ---------------------------------------------------------------------------


def test_night0_r1_gold_exact():
    text = (
        "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have "
        "never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already "
        "sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes "
        "before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
    )
    expected = {
        "when": {
            "all": [
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                {"fact": "counterparty.is_new", "op": "eq", "value": True},
                {
                    "any": [
                        {"fact": "event.amount", "op": "gte", "value": 50000},
                        {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                    ]
                },
            ]
        },
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        "stop": True,
    }
    assert parse_rule(text) == expected


def test_night0_r2_gold_exact():
    text_1 = (
        "Decline it as an account takeover and freeze the account when three things come together: the "
        "customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid "
        "before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a "
        "transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't "
        "check any further rules."
    )
    expected_1 = {
        "when": {
            "all": [
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                {"fact": "counterparty.is_new", "op": "eq", "value": True},
                {
                    "any": [
                        {"fact": "event.amount", "op": "gte", "value": 50000},
                        {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                    ]
                },
            ]
        },
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        "stop": True,
    }
    assert parse_rule(text_1) == expected_1

    text_2 = (
        "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their "
        "SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the "
        "rest."
    )
    expected_2 = {
        "when": {
            "all": [
                {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            ]
        },
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"},
        "stop": False,
    }
    assert parse_rule(text_2) == expected_2


# ---------------------------------------------------------------------------
# 2. Random AST renderer + round-trip tests
# ---------------------------------------------------------------------------


def test_random_ast_roundtrip_50():
    rng = random.Random(20261210)
    for i in range(50):
        ast = random_ast(rng)
        assert validate_compiled_rule(ast), f"Generated invalid AST at {i}: {ast}"
        english = render_rule(ast, rng)
        parsed = parse_rule(english)
        assert parsed == ast, f"Round-trip mismatch at {i}:\nText: {english}\nExpected: {ast}\nGot: {parsed}"


# ---------------------------------------------------------------------------
# 3. 18+ Hand-written paraphrase tests covering every construct
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        # 1. eq + enum plain word + APPROVE + NONE + stop=False
        (
            "If the transfer rail is equal to RTGS, then approve it with no fraud reason, and keep checking the rest.",
            {
                "when": {"fact": "event.rail", "op": "eq", "value": "RTGS"},
                "then": {"decision": "APPROVE", "reason": "NONE"},
                "stop": False,
            },
        ),
        # 2. neq ("is something other than") + MULE_ACTIVITY
        (
            'If the payee\'s bank is something other than "PUBALI", then hold it for the analysts as mule activity, and keep checking the rest.',
            {
                "when": {"fact": "event.counterparty.bank", "op": "neq", "value": "PUBALI"},
                "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
                "stop": False,
            },
        ),
        # 3. gt + SOCIAL_ENGINEERING_SCAM
        (
            "If the transaction amount is more than 25000 Taka, then hold it as a social engineering scam, and keep checking the rest.",
            {
                "when": {"fact": "event.amount", "op": "gt", "value": 25000},
                "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM"},
                "stop": False,
            },
        ),
        # 4. lt + CARD_TESTING + DECLINE + freeze=True + stop=True
        (
            "If the transaction amount is less than 100 Taka, then decline it as card testing, freeze the account, and don't check any further rules.",
            {
                "when": {"fact": "event.amount", "op": "lt", "value": 100},
                "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True},
                "stop": True,
            },
        ),
        # 5. gte ("at least") + DORMANT_REACTIVATION
        (
            "If the customer's last active days is at least 90, then hold it for the analysts as a dormant reactivation, and keep checking the rest.",
            {
                "when": {"fact": "event.customer.last_active_days", "op": "gte", "value": 90},
                "then": {"decision": "HOLD", "reason": "DORMANT_REACTIVATION"},
                "stop": False,
            },
        ),
        # 6. lte ("no more than") + negative int
        (
            "If the account balance is no more than 500 Taka, then decline it with no fraud reason, and don't check any further rules.",
            {
                "when": {"fact": "account.balance", "op": "lte", "value": 500},
                "then": {"decision": "DECLINE", "reason": "NONE"},
                "stop": True,
            },
        ),
        # 7. in ("is one of these:")
        (
            'If the merchant\'s country is one of these: "US", "GB", or "SG", then hold it as card testing, and keep checking the rest.',
            {
                "when": {"fact": "event.merchant.country", "op": "in", "value": ["US", "GB", "SG"]},
                "then": {"decision": "HOLD", "reason": "CARD_TESTING"},
                "stop": False,
            },
        ),
        # 8. not_in ("is none of these:") with single item
        (
            'If the merchant\'s country is none of these: "BD", then hold it as card testing, and keep checking the rest.',
            {
                "when": {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
                "then": {"decision": "HOLD", "reason": "CARD_TESTING"},
                "stop": False,
            },
        ),
        # 9. contains_any with Bangla & Banglish strings
        (
            'If the memo contains any of these, ignoring case: "টাকা", "জরুরি", "bKash", or "urgent", then hold it as a social engineering scam, and keep checking the rest.',
            {
                "when": {
                    "fact": "event.memo",
                    "op": "contains_any",
                    "value": ["টাকা", "জরুরি", "bKash", "urgent"],
                },
                "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM"},
                "stop": False,
            },
        ),
        # 10. is_missing ("is missing or null")
        (
            "If the memo is missing or null, then approve it with no fraud reason, and keep checking the rest.",
            {
                "when": {"fact": "event.memo", "op": "is_missing", "value": None},
                "then": {"decision": "APPROVE", "reason": "NONE"},
                "stop": False,
            },
        ),
        # 11. Typed value: "the number 1" on boolean fact
        (
            "If whether the payee is new equals the number 1, then hold it as mule activity, and keep checking the rest.",
            {
                "when": {"fact": "counterparty.is_new", "op": "eq", "value": 1},
                "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
                "stop": False,
            },
        ),
        # 12. Typed value: 'the string "7000"' on numeric fact
        (
            'If the transaction amount is equal to the string "7000", then decline it with no fraud reason, and don\'t check any further rules.',
            {
                "when": {"fact": "event.amount", "op": "eq", "value": "7000"},
                "then": {"decision": "DECLINE", "reason": "NONE"},
                "stop": True,
            },
        ),
        # 13. not over a group ("it is not the case that both ... and ...")
        (
            'If it is not the case that both the customer\'s segment is equal to ELDERLY and the transfer rail is equal to RTGS, then approve it with no fraud reason, and keep checking the rest.',
            {
                "when": {
                    "not": {
                        "all": [
                            {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"},
                            {"fact": "event.rail", "op": "eq", "value": "RTGS"},
                        ]
                    }
                },
                "then": {"decision": "APPROVE", "reason": "NONE"},
                "stop": False,
            },
        ),
        # 14. not over "all of these:"
        (
            "If it is not the case that all of these: the transaction hour in Dhaka is 2 or more, and the transaction hour in Dhaka is 5 or less, then approve it with no fraud reason, and keep checking the rest.",
            {
                "when": {
                    "not": {
                        "all": [
                            {"fact": "txn.hour", "op": "gte", "value": 2},
                            {"fact": "txn.hour", "op": "lte", "value": 5},
                        ]
                    }
                },
                "then": {"decision": "APPROVE", "reason": "NONE"},
                "stop": False,
            },
        ),
        # 15. Outcome first with "any one of these:"
        (
            'Hold it for the analysts as card testing when any one of these: the number of earlier card payments of the same card in the 5 minutes before this event is 3 or more, or the merchant\'s category is equal to "GAMBLING". Once that matches, keep checking the rest.',
            {
                "when": {
                    "any": [
                        {"fact": "f.card_cnt_5m", "op": "gte", "value": 3},
                        {"fact": "event.merchant.category", "op": "eq", "value": "GAMBLING"},
                    ]
                },
                "then": {"decision": "HOLD", "reason": "CARD_TESTING"},
                "stop": False,
            },
        ),
        # 16. Empty list of conditions
        (
            "If any of an empty list of conditions is met, which is never true, then decline it with no fraud reason, and don't check any further rules.",
            {
                "when": {"any": []},
                "then": {"decision": "DECLINE", "reason": "NONE"},
                "stop": True,
            },
        ),
        # 17. Confirmed fraudster idiom + freeze=True
        (
            "If the payee is a confirmed fraudster, then decline it as mule activity, freeze the account, and don't check any further rules.",
            {
                "when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
                "stop": True,
            },
        ),
        # 18. Distinct feature + sum feature
        (
            "If both the number of different sender accounts sending transfers to the same payee account in the 60 minutes before this event, including the current one is 4 or more and the sum of earlier outgoing payments from the same account in the 60 minutes before this event is at least 100000 Taka, then decline it as mule activity, freeze the account, and don't check any further rules.",
            {
                "when": {
                    "all": [
                        {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 4},
                        {"fact": "f.out_sum_60m", "op": "gte", "value": 100000},
                    ]
                },
                "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
                "stop": True,
            },
        ),
        # 19. Negative integer + eq
        (
            "If the number of days since the customer first paid this payee is equal to -5, then hold it with no fraud reason, and keep checking the rest.",
            {
                "when": {"fact": "counterparty.first_seen_days", "op": "eq", "value": -5},
                "then": {"decision": "HOLD", "reason": "NONE"},
                "stop": False,
            },
        ),
    ],
)
def test_paraphrases(text: str, expected: dict[str, Any]):
    assert parse_rule(text) == expected


def test_parser_fail_closed():
    assert parse_rule("If the customer's secret risk score is above 80, block it.") is None
    assert parse_rule("If the amount is 5000, hold it as an account takeover.") is None  # missing stop
    assert parse_rule("If the amount is 5000, hold it as an account takeover, freeze the account, and keep checking the rest.") is None  # freeze on HOLD
    assert parse_rule("gibberish text") is None


# ---------------------------------------------------------------------------
# 4. Keyword table, Validator & Cache tests
# ---------------------------------------------------------------------------


def test_keyword_table_completeness():
    assert len(FEATURES) == 49
    assert "event.amount" in ALL_FACTS
    assert "txn.geo_is_home" in ALL_FACTS
    assert "f.mins_since_sim_swap" in ALL_FACTS


def test_validator_rules():
    valid = {
        "when": {"fact": "unknown.risk_score", "op": "gt", "value": 50},
        "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
        "stop": False,
    }
    assert validate_compiled_rule(valid)

    # bool is not int for gt
    bad_bool = {
        "when": {"fact": "event.amount", "op": "gt", "value": True},
        "then": {"decision": "HOLD", "reason": "NONE"},
        "stop": False,
    }
    ok, err = validate_compiled_rule_with_reason(bad_bool)
    assert not ok and "real int" in (err or "")

    # in requires list
    bad_in = {
        "when": {"fact": "event.rail", "op": "in", "value": "RTGS"},
        "then": {"decision": "HOLD", "reason": "NONE"},
        "stop": False,
    }
    assert not validate_compiled_rule(bad_in)

    # freeze=True only on DECLINE
    bad_freeze = {
        "when": {"fact": "event.amount", "op": "gt", "value": 10},
        "then": {"decision": "HOLD", "reason": "NONE", "freeze": True},
        "stop": False,
    }
    assert not validate_compiled_rule(bad_freeze)

    # nesting > 5 rejected
    deep: dict[str, Any] = {"fact": "event.amount", "op": "gt", "value": 1}
    for _ in range(5):
        deep = {"not": deep}
    too_deep = {"when": deep, "then": {"decision": "HOLD", "reason": "NONE"}, "stop": False}
    assert not validate_compiled_rule(too_deep)


def test_cache_memory_and_persistence(tmp_path: Path):
    cache_file = tmp_path / "rules_cache.json"
    c1 = RuleCache(cache_file)
    rule = {"when": {"any": []}, "then": {"decision": "APPROVE", "reason": "NONE"}, "stop": False}
    c1.set("some rule text", rule)
    assert c1.get("some rule text") == rule

    c2 = RuleCache(cache_file)
    assert c2.get("some rule text") == rule


# ---------------------------------------------------------------------------
# 5. Orchestrator tests: no LLM_API_KEY vs mocked LLM
# ---------------------------------------------------------------------------


def test_compile_ruleset_without_llm_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    cache = RuleCache()
    ruleset = {
        "version": "test-v1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-1",
                "priority": 10,
                "enabled": True,
                "text": "If the transaction amount is more than 10000 Taka, then hold it as mule activity, and keep checking the rest.",
            },
            {
                "id": "R-DISABLED",
                "priority": 20,
                "enabled": False,
                "text": "uncompilable disabled rule",
            },
            {
                "id": "R-BAD",
                "priority": 30,
                "enabled": True,
                "text": "Some completely unknown phrasing with no keywords.",
            },
        ],
    }
    compiled = asyncio.run(compile_ruleset(ruleset, cache=cache))
    assert compiled["version"] == "test-v1"
    assert len(compiled["rules"]) == 3
    assert compiled["rules"][0]["when"] == {"fact": "event.amount", "op": "gt", "value": 10000}
    assert compiled["rules"][1]["enabled"] is False
    assert "when" not in compiled["rules"][1]
    # Uncompilable rule never raises 422; becomes never-matching
    assert compiled["rules"][2]["when"] == {"any": []}
    assert compiled["rules"][2]["stop"] is False


def test_compile_rule_with_mocked_llm_agreement_disagreement_and_fallback():
    text = "If the transaction amount is more than 10000 Taka, then hold it as mule activity, and keep checking the rest."
    det_ast = parse_rule(text)
    assert det_ast is not None

    # 1. Agreement: llm_compile returns identical AST -> llm_verify NOT called
    with (
        patch("app.compiler.llm_compile", new=AsyncMock(return_value=det_ast)),
        patch("app.compiler.llm_verify", new=AsyncMock()) as mock_verify,
    ):
        res = asyncio.run(compile_rule(text, cache=RuleCache(), verify_with_llm=True))
        assert res == det_ast
        mock_verify.assert_not_called()

    # 2. Disagreement: llm_compile returns different AST -> llm_verify IS called and wins
    alt_ast = {
        "when": {"fact": "event.amount", "op": "gte", "value": 10000},
        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
        "stop": False,
    }
    with (
        patch("app.compiler.llm_compile", new=AsyncMock(return_value=alt_ast)),
        patch("app.compiler.llm_verify", new=AsyncMock(return_value=alt_ast)) as mock_verify,
    ):
        res = asyncio.run(compile_rule(text, cache=RuleCache(), verify_with_llm=True))
        assert res == alt_ast
        mock_verify.assert_called_once()

    # 3. LLM timeout / error (returns None) -> falls back to det_ast
    with patch("app.compiler.llm_compile", new=AsyncMock(return_value=None)):
        res = asyncio.run(compile_rule(text, cache=RuleCache(), verify_with_llm=True))
        assert res == det_ast

    # 4. Deterministic None + LLM valid (e.g. unknown.* concept) -> accepts LLM
    unknown_text = "If the customer's external risk score is more than 90, then decline it as an account takeover, and don't check any further rules."
    unknown_ast = {
        "when": {"fact": "unknown.external_risk_score", "op": "gt", "value": 90},
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER"},
        "stop": True,
    }
    with patch("app.compiler.llm_compile", new=AsyncMock(return_value=unknown_ast)):
        res = asyncio.run(compile_rule(unknown_text, cache=RuleCache()))
        assert res == unknown_ast


def test_llm_backoff_and_key_rotation(monkeypatch):
    import json as _json
    import httpx
    from app.compiler.llm import llm_compile

    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_API_KEY", "key-1")
    monkeypatch.setenv("LLM_API_KEY_2", "key-2")
    monkeypatch.setenv("LLM_MODEL", "gemini-3.5-flash-lite")

    used_keys: list[str] = []
    valid_rule = {
        "when": {"fact": "event.amount", "op": "gt", "value": 500},
        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
        "stop": False,
    }

    async def fake_post(self, url, **kwargs):
        key = url.split("key=")[-1]
        used_keys.append(key)
        if len(used_keys) == 1:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": _json.dumps(valid_rule)}]}}]},
        )

    with patch.object(httpx.AsyncClient, "post", new=fake_post):
        res = asyncio.run(llm_compile("If amount > 500 hold as mule activity."))
        assert res == valid_rule
        assert used_keys == ["key-1", "key-2"]
