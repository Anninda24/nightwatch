"""Bank mechanics, decision pipeline, ledger, holds, freeze, and analyst verdicts."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Awaitable, Callable

from app.compiler import ensure_ruleset_ready
from app.facts import MONEY_OUT_TYPES, compute_facts_for_ruleset, get_event_ts_epoch
from app.rules import evaluate_ruleset
from app.session import ACK_BODY, OpenHold, Session
from app.validate import MONEY_IN_TYPES

RulesetCompiler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


async def _identity_ruleset_compiler(ruleset: dict[str, Any]) -> dict[str, Any]:
    """Fallback compiler for pre-compiled rulesets in unit tests."""
    return ruleset


def make_processor(compile_ruleset_fn: RulesetCompiler = _identity_ruleset_compiler):
    """Create an async EventProcessor bound to the given ruleset compiler."""

    async def process_event(session: Session, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        etype = event["type"]

        if etype == "SESSION_START":
            cfg = event["config"]
            session.config = cfg
            session.account_ids = {a["account_id"] for a in cfg["accounts"]}
            session.ledger = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
            session.ruleset = await compile_ruleset_fn(cfg["rules"])
            return 200, ACK_BODY

        if etype == "RULES_UPDATE":
            session.ruleset = await compile_ruleset_fn(event["rules"])
            return 200, ACK_BODY

        if etype == "BENEFICIARY_ADD":
            key = (event["customer"]["id"], event["beneficiary"]["account_id"])
            session.beneficiaries[key] = get_event_ts_epoch(event)
            return 200, ACK_BODY

        if etype == "ANALYST_VERDICT":
            ref_seq = event["ref_seq"]
            verdict = event["verdict"]
            hold = session.holds.pop(ref_seq, None)
            if hold is not None:
                if verdict == "FRAUD":
                    session.ledger[hold.account_id] += hold.amount
                elif verdict == "LEGIT":
                    if hold.rail == "INTERNAL" and hold.counterparty_account_id:
                        session.ledger[hold.counterparty_account_id] += hold.amount

            if verdict == "FRAUD":
                ref_event = session.events_by_seq.get(ref_seq)
                if ref_event is not None and ref_event["type"] == "TRANSFER":
                    session.fraud_payees.add(ref_event["counterparty"]["account_id"])

            return 200, ACK_BODY

        if etype in MONEY_IN_TYPES:
            acc = event["account_id"]
            session.ledger[acc] += event["amount"]
            return 200, {
                "decision": "APPROVE",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
                "balance_after": session.ledger[acc],
                "facts": {},
                "explanation": f"APPROVE incoming {etype} of {event['amount']}.",
            }

        if etype in MONEY_OUT_TYPES:
            acc = event["account_id"]
            amount = event["amount"]

            # Step 2: Frozen account
            if acc in session.frozen:
                return 200, {
                    "decision": "DECLINE",
                    "reason_codes": ["ACCOUNT_FROZEN"],
                    "matched_rules": [],
                    "actions": [],
                    "balance_after": session.ledger[acc],
                    "facts": {},
                    "explanation": f"DECLINE {etype}: account {acc} is frozen.",
                }

            # Step 3: Insufficient funds
            if session.ledger[acc] < amount:
                return 200, {
                    "decision": "DECLINE",
                    "reason_codes": ["INSUFFICIENT_FUNDS"],
                    "matched_rules": [],
                    "actions": [],
                    "balance_after": session.ledger[acc],
                    "facts": {},
                    "explanation": f"DECLINE {etype}: insufficient funds on {acc}.",
                }

            # Step 4: Rule engine (await any background rule compilations first)
            ruleset = session.ruleset or {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
            await ensure_ruleset_ready(ruleset)
            facts = compute_facts_for_ruleset(ruleset, event, session)
            decision, reason_codes, matched_rules, should_freeze = evaluate_ruleset(ruleset, event, facts)

            # Step 5: Hold capacity per Dhaka hour
            if decision == "HOLD":
                dt = datetime.fromisoformat(event["ts"])
                bucket = (dt.date().isoformat(), dt.hour)
                used = session.hold_usage.get(bucket, 0)
                cap = session.config.get("hold_capacity_per_hour", 0)
                if used >= cap:
                    decision = "APPROVE"
                    reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
                else:
                    session.hold_usage[bucket] = used + 1

            # Step 6: Freeze action
            if decision == "DECLINE" and should_freeze:
                actions = [{"type": "FREEZE", "account_id": acc}]
                session.frozen.add(acc)
            else:
                actions = []

            # Step 7: Apply money effect
            if decision == "APPROVE":
                session.ledger[acc] -= amount
                if etype == "TRANSFER" and event["rail"] == "INTERNAL":
                    session.ledger[event["counterparty"]["account_id"]] += amount
            elif decision == "HOLD":
                session.ledger[acc] -= amount
                cp_acc = event["counterparty"]["account_id"] if etype == "TRANSFER" else None
                session.holds[event["seq"]] = OpenHold(
                    seq=event["seq"],
                    account_id=acc,
                    amount=amount,
                    rail=event.get("rail"),
                    counterparty_account_id=cp_acc,
                )

            balance_after = session.ledger[acc]
            rule_desc = ", ".join(matched_rules) if matched_rules else "default"
            fact_desc = ", ".join(f"{k}={v}" for k, v in facts.items())
            explanation = f"{decision} by {rule_desc} ({', '.join(reason_codes)}); facts: {fact_desc}."

            return 200, {
                "decision": decision,
                "reason_codes": reason_codes,
                "matched_rules": matched_rules,
                "actions": actions,
                "balance_after": balance_after,
                "facts": facts,
                "explanation": explanation,
            }

        # Non-money events: SESSION_END, LOGIN, SIM_SWAP, DEVICE_CHANGE, PASSWORD_RESET
        return 200, ACK_BODY

    return process_event
