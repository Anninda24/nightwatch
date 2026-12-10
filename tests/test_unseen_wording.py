"""Tests for compiler against diverse unseen rule wordings following Rule Language §1.7."""

import pytest

from app.compiler.parser import parse_rule

UNSEEN_CASES = [
    # 1. Card testing with f.small_card_10m and f.card_cnt_5m
    (
        "If it's a card payment, and the card has made 3 or more small card payments of 100 Taka or less in the 10 minutes before this one, and the amount is more than 5000 Taka, then hold it for the analysts as card testing, and don't check any further rules.",
        {
            "when": {
                "all": [
                    {"fact": "event.type", "op": "eq", "value": "CARD_TXN"},
                    {"fact": "f.small_card_10m", "op": "gte", "value": 3},
                    {"fact": "event.amount", "op": "gt", "value": 5000},
                ]
            },
            "then": {"decision": "HOLD", "reason": "CARD_TESTING"},
            "stop": True,
        },
    ),
    # 2. Mule activity with f.cp_senders_30m and counterparty.confirmed_fraud
    (
        "Decline it as mule activity and freeze the account when either the payee has been confirmed as a fraudster by the bank's analysts or 4 or more different accounts have sent transfers to this payee in the 30 minutes before this event (including this one). Once that matches, don't check any further rules.",
        {
            "when": {
                "any": [
                    {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                    {"fact": "f.cp_senders_30m", "op": "gte", "value": 4},
                ]
            },
            "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
            "stop": True,
        },
    ),
    # 3. Social engineering scam with elderly segment, memo contains_any, and mins_since_beneficiary_add
    (
        'If the customer\'s segment is elderly, and the customer added this payee as a beneficiary 15 minutes ago or less, and the memo contains any of these, ignoring case: "lottery", "prize", "বিকাশ", then hold it for the analysts as a social engineering scam, and keep checking the rest.',
        {
            "when": {
                "all": [
                    {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"},
                    {"fact": "counterparty.mins_since_beneficiary_add", "op": "lte", "value": 15},
                    {"fact": "event.memo", "op": "contains_any", "value": ["lottery", "prize", "বিকাশ"]},
                ]
            },
            "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM"},
            "stop": False,
        },
    ),
    # 4. Dormant reactivation with last_active_days, txn.geo_is_home, and txn.amount_pct_of_monthly_avg
    (
        "If the customer was last active 90 days ago or more, and the event was not made in the customer's home city or district, and the amount as a percentage of the customer's average monthly outgoing amount is at least 200, then decline it as a dormant reactivation, freeze the account, and don't check any further rules.",
        {
            "when": {
                "all": [
                    {"fact": "event.customer.last_active_days", "op": "gte", "value": 90},
                    {"fact": "txn.geo_is_home", "op": "eq", "value": False},
                    {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 200},
                ]
            },
            "then": {"decision": "DECLINE", "reason": "DORMANT_REACTIVATION", "freeze": True},
            "stop": True,
        },
    ),
    # 5. MFS cashout with f.agents_90m and txn.hour
    (
        "Hold it for the analysts as mule activity and keep checking the rest if both the number of different MFS agents used by this account in the 90 minutes before this event (including this one) is 3 or more and the hour in Dhaka is 2 or less.",
        {
            "when": {
                "all": [
                    {"fact": "f.agents_90m", "op": "gte", "value": 3},
                    {"fact": "txn.hour", "op": "lte", "value": 2},
                ]
            },
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
            "stop": False,
        },
    ),
    # 6. Negated group with not + is_none_of
    (
        'If it is not the case that both the merchant country is none of these: "BD" and the entry mode is online, then approve it with no fraud reason, and keep checking the rest.',
        {
            "when": {
                "not": {
                    "all": [
                        {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
                        {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"},
                    ]
                }
            },
            "then": {"decision": "APPROVE", "reason": "NONE"},
            "stop": False,
        },
    ),
]


@pytest.mark.parametrize("text,expected", UNSEEN_CASES)
def test_unseen_wordings(text, expected):
    parsed = parse_rule(text)
    assert parsed == expected, f"Failed on: {text!r}\nGot: {parsed!r}"
