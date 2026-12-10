"""Phase 3 tests for ledger, pipeline, holds, freeze, capacity, verdicts, and concurrency."""

import asyncio

from app.engine import make_processor
from app.session import SessionManager


def _cust(cid="C-1"):
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": 10000,
        "home_geo": "Dhaka",
    }


def _start(accounts, rules=None, cap=1, sid="S-1"):
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": cap,
            "gap_timeout_ms": 1500,
            "accounts": accounts,
            "rules": rules or {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
        },
    }


def _transfer(seq, amount, ts="2026-12-10T22:10:00+06:00", acc="A-1", cid="C-1", rail="NPSB", cp_acc="X-1", sid="S-1"):
    return {
        "session_id": sid,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "customer": _cust(cid),
        "account_id": acc,
        "amount": amount,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": cp_acc, "bank": "EBL", "name": "Bob", "first_seen": None},
    }


def test_funds_freeze_and_incoming_on_frozen():
    async def run():
        rules = {
            "version": "R-1",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {
                    "id": "R-FREEZE",
                    "priority": 10,
                    "enabled": True,
                    "when": {"fact": "event.amount", "op": "gte", "value": 5000},
                    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
                    "stop": True,
                }
            ],
        }
        mgr = SessionManager(processor=make_processor())
        await mgr.handle_event(_start([{"account_id": "A-1", "customer_id": "C-1", "balance": 6000}], rules=rules))

        # Insufficient funds at step 3
        _, b2 = await mgr.handle_event(_transfer(2, 7000))
        assert b2["decision"] == "DECLINE"
        assert b2["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        assert b2["balance_after"] == 6000
        assert b2["actions"] == []

        # Trigger freeze rule
        _, b3 = await mgr.handle_event(_transfer(3, 5000))
        assert b3["decision"] == "DECLINE"
        assert b3["reason_codes"] == ["ACCOUNT_TAKEOVER"]
        assert b3["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert b3["balance_after"] == 6000

        # Subsequent money-out hits step 2 (ACCOUNT_FROZEN)
        _, b4 = await mgr.handle_event(_transfer(4, 100))
        assert b4["decision"] == "DECLINE"
        assert b4["reason_codes"] == ["ACCOUNT_FROZEN"]
        assert b4["actions"] == []

        # Money-in still credits frozen account
        _, b5 = await mgr.handle_event({
            "session_id": "S-1",
            "seq": 5,
            "type": "SALARY_CREDIT",
            "ts": "2026-12-10T22:20:00+06:00",
            "customer": _cust(),
            "account_id": "A-1",
            "amount": 1000,
            "source": "ACME",
        })
        assert b5["decision"] == "APPROVE"
        assert b5["balance_after"] == 7000

    asyncio.run(run())


def test_hold_capacity_and_verdicts_including_internal():
    async def run():
        rules = {
            "version": "R-1",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {
                    "id": "R-HOLD",
                    "priority": 10,
                    "enabled": True,
                    "when": {"fact": "event.amount", "op": "gte", "value": 1000},
                    "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                    "stop": True,
                }
            ],
        }
        mgr = SessionManager(processor=make_processor())
        await mgr.handle_event(
            _start(
                [
                    {"account_id": "A-1", "customer_id": "C-1", "balance": 10000},
                    {"account_id": "A-2", "customer_id": "C-2", "balance": 5000},
                ],
                rules=rules,
                cap=1,
            )
        )

        # seq 2: HOLD (consumes hour 22 capacity)
        _, b2 = await mgr.handle_event(_transfer(2, 2000, rail="INTERNAL", cp_acc="A-2", ts="2026-12-10T22:10:00+06:00"))
        assert b2["decision"] == "HOLD"
        assert b2["balance_after"] == 8000
        assert mgr.sessions["S-1"].ledger["A-2"] == 5000  # not credited yet

        # seq 3: capacity exceeded in hour 22 -> converted to APPROVE
        _, b3 = await mgr.handle_event(_transfer(3, 1500, rail="NPSB", cp_acc="X-1", ts="2026-12-10T22:15:00+06:00"))
        assert b3["decision"] == "APPROVE"
        assert b3["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert b3["matched_rules"] == ["R-HOLD"]
        assert b3["balance_after"] == 6500

        # seq 4: ANALYST_VERDICT LEGIT on seq 2 -> credits A-2!
        await mgr.handle_event({
            "session_id": "S-1",
            "seq": 4,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T22:20:00+06:00",
            "ref_seq": 2,
            "verdict": "LEGIT",
        })
        assert mgr.sessions["S-1"].ledger["A-2"] == 7000

        # seq 5: new hour (23) -> capacity available again -> HOLD
        _, b5 = await mgr.handle_event(_transfer(5, 1000, rail="NPSB", cp_acc="X-9", ts="2026-12-10T23:05:00+06:00"))
        assert b5["decision"] == "HOLD"
        assert b5["balance_after"] == 5500

        # seq 6: ANALYST_VERDICT FRAUD on seq 5 -> releases 1000 back to A-1 AND marks X-9 confirmed_fraud
        await mgr.handle_event({
            "session_id": "S-1",
            "seq": 6,
            "type": "ANALYST_VERDICT",
            "ts": "2026-12-10T23:06:00+06:00",
            "ref_seq": 5,
            "verdict": "FRAUD",
        })
        assert mgr.sessions["S-1"].ledger["A-1"] == 6500
        assert "X-9" in mgr.sessions["S-1"].fraud_payees

    asyncio.run(run())


def test_30_simultaneous_withdrawals_never_overspend():
    async def run():
        mgr = SessionManager(processor=make_processor())
        await mgr.handle_event(_start([{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}]))

        # 30 concurrent transfers of 1000 each -> exactly 10 should APPROVE, 20 INSUFFICIENT_FUNDS
        tasks = [
            asyncio.create_task(mgr.handle_event(_transfer(seq, 1000, ts=f"2026-12-10T22:{seq:02d}:00+06:00")))
            for seq in range(2, 32)
        ]
        results = await asyncio.gather(*tasks)
        approved = [b for _, b in results if b["decision"] == "APPROVE"]
        declined = [b for _, b in results if b["decision"] == "DECLINE"]
        assert len(approved) == 10
        assert len(declined) == 20
        assert all(b["reason_codes"] == ["INSUFFICIENT_FUNDS"] for b in declined)
        assert mgr.sessions["S-1"].ledger["A-1"] == 0

    asyncio.run(run())
