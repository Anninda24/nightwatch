"""Machine-readable keyword table from Rule Language §2 and feature_registry.json."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent.parent
_REGISTRY_PATH = _ROOT / "feature_registry.json"

EVENT_TYPES: dict[str, str] = {
    "LOGIN": "The customer tried to log in, on a device, from a place; success says whether it worked.",
    "DEVICE_CHANGE": "The customer moved the account from an old device to a new one.",
    "SIM_SWAP": "The customer's SIM card was replaced.",
    "PASSWORD_RESET": "The customer's password was reset, by a method such as SMS_OTP or CALL_CENTER.",
    "BENEFICIARY_ADD": "The customer saved a new payee (beneficiary).",
    "TRANSFER": "Money sent from the customer's account to a payee account, at this bank or another, over a rail.",
    "MFS_CASHOUT": "Cash taken out of the customer's account through a mobile financial services agent.",
    "CARD_TXN": "A payment with the customer's card at a merchant, online or at a point of sale.",
    "BILL_PAY": "A bill paid from the customer's account (electricity, gas, ...).",
    "SALARY_CREDIT": "Salary paid into the customer's account.",
    "REMITTANCE_IN": "Money sent into the customer's account from abroad.",
    "ANALYST_VERDICT": "The bank's analysts' verdict (FRAUD or LEGIT) on an earlier event.",
}

EVENT_FIELDS: dict[str, str] = {
    "event.type": "The event type, one of the event types above.",
    "event.amount": "The amount in whole Taka (money events).",
    "event.account_id": "The customer's own account at the bank (money events).",
    "event.customer.id": "The customer.",
    "event.customer.segment": "The customer's segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL.",
    "event.customer.age_band": "The customer's age band: 18-25, 26-35, 36-45, 46-59 or 60+.",
    "event.customer.account_age_days": "Days since the customer's account was opened.",
    "event.customer.last_active_days": "Days since the customer was last active before tonight.",
    "event.customer.avg_monthly_out": "The customer's average monthly outgoing amount in Taka.",
    "event.customer.home_geo": "The customer's usual city or district.",
    "event.geo": "Where this event was made (transfer, MFS cash-out, login).",
    "event.device_id": "The device used (transfer, login, password reset).",
    "event.rail": "The transfer rail: NPSB, BEFTN, RTGS or INTERNAL.",
    "event.memo": "Free text the customer wrote on a transfer or MFS cash-out; may be absent or null.",
    "event.counterparty.account_id": "The payee's account (transfer).",
    "event.counterparty.bank": "The payee's bank (transfer).",
    "event.counterparty.name": "The payee's name (transfer).",
    "event.counterparty.first_seen": "The date this customer first paid this payee, or null if never (transfer).",
    "event.agent_id": "The MFS agent who paid the cash out.",
    "event.card_id": "The card used (card payment).",
    "event.merchant.id": "The merchant (card payment).",
    "event.merchant.category": "What the merchant sells, e.g. GROCERY (card payment).",
    "event.merchant.country": "The merchant's country, e.g. BD (card payment).",
    "event.entry_mode": "How the card was used: ONLINE or POS.",
    "event.biller_category": "What kind of bill, e.g. ELECTRICITY (bill payment).",
    "event.source": "Who paid the salary (salary credit).",
    "event.source_country": "Where the remittance came from (incoming remittance).",
    "event.success": "Whether the login worked (login).",
    "event.old_device_id": "The device before the change (device change).",
    "event.new_device_id": "The device after the change (device change).",
    "event.method": "How the password was reset, e.g. SMS_OTP or CALL_CENTER (password reset).",
    "event.beneficiary.account_id": "The account saved as a payee (beneficiary add).",
    "event.beneficiary.bank": "The saved payee's bank (beneficiary add).",
    "event.beneficiary.name": "The saved payee's name (beneficiary add).",
    "event.ref_seq": "The seq of the earlier event the verdict is about (analyst verdict).",
    "event.verdict": "FRAUD or LEGIT (analyst verdict).",
}

BUILTIN_FACTS: dict[str, dict[str, Any]] = {
    "account.balance": {
        "type": "int",
        "meaning": "What the customer could still spend from account_id just before this event. Money-out events only.",
    },
    "txn.hour": {
        "type": "int",
        "meaning": "The hour a clock in Dhaka showed when the event happened, 0-23. Money-out events only.",
    },
    "txn.geo_is_home": {
        "type": "bool",
        "meaning": "Whether geo is exactly customer.home_geo. Money-out events that carry a geo; missing on the others.",
    },
    "txn.amount_pct_of_monthly_avg": {
        "type": "int",
        "meaning": "floor(amount * 100 / max(1, avg_monthly_out)). Money-out events only.",
    },
    "counterparty.is_new": {
        "type": "bool",
        "meaning": "Whether this is a transfer to a payee this customer has never paid before: first_seen is null. Transfers only.",
    },
    "counterparty.first_seen_days": {
        "type": "int",
        "meaning": "How many days ago, counted on a calendar in Dhaka, the customer first paid this payee. Missing if first_seen is null. Transfers only.",
    },
    "counterparty.confirmed_fraud": {
        "type": "bool",
        "meaning": "Whether the bank's analysts have confirmed this payee as a fraudster (a FRAUD verdict on an earlier transfer to it). Transfers only.",
    },
    "counterparty.mins_since_beneficiary_add": {
        "type": "int",
        "meaning": "Full minutes that had passed, when this event happened, since this customer last added this payee as a beneficiary. Missing if never. Transfers only.",
    },
}


def _load_features() -> dict[str, dict[str, Any]]:
    with open(_REGISTRY_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    return {entry["name"]: entry for entry in data.get("features", [])}


FEATURES: dict[str, dict[str, Any]] = _load_features()

ALL_FACTS: frozenset[str] = frozenset(
    list(EVENT_FIELDS.keys()) + list(BUILTIN_FACTS.keys()) + list(FEATURES.keys())
)

OPERATORS: frozenset[str] = frozenset({
    "eq",
    "neq",
    "gt",
    "gte",
    "lt",
    "lte",
    "in",
    "not_in",
    "contains_any",
    "is_missing",
})

DECISIONS: frozenset[str] = frozenset({"APPROVE", "HOLD", "DECLINE"})

REASONS: frozenset[str] = frozenset({
    "ACCOUNT_TAKEOVER",
    "MULE_ACTIVITY",
    "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING",
    "DORMANT_REACTIVATION",
    "NONE",
})

ENUMS: dict[str, frozenset[str]] = {
    "event.type": frozenset(EVENT_TYPES.keys()),
    "event.customer.segment": frozenset(
        {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
    ),
    "event.customer.age_band": frozenset({"18-25", "26-35", "36-45", "46-59", "60+"}),
    "event.rail": frozenset({"NPSB", "BEFTN", "RTGS", "INTERNAL"}),
    "event.entry_mode": frozenset({"ONLINE", "POS"}),
    "event.verdict": frozenset({"FRAUD", "LEGIT"}),
}
