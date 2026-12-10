"""Hardening pass tests (Part 2 edge cases + Part 3 hostile inputs, never 422)."""

import asyncio
import json
import time
from unittest.mock import patch

import httpx

from app.main import app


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


def _start(sid, balance=50000, cap=1, gap_ms=100, rules=None):
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": cap,
            "gap_timeout_ms": gap_ms,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balance}],
            "rules": rules or {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
        },
    }


def _transfer(sid, seq, amount=1000, ts="2026-12-10T22:10:00+06:00", rail="NPSB", first_seen=None):
    return {
        "session_id": sid,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "customer": _cust(),
        "account_id": "A-1",
        "amount": amount,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "EBL", "name": "Bob", "first_seen": first_seen},
    }


def test_edge_facts_include_skipped_stop_rules_and_pre_update_history():
    async def run():
        sid = "H-EDGE-1"
        rules_1 = {
            "version": "R-1",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {
                    "id": "R-STOP",
                    "priority": 10,
                    "enabled": True,
                    "text": "If the amount is 100 Taka or more, then approve it with no fraud reason, and don't check any further rules.",
                },
                {
                    "id": "R-SKIPPED",
                    "priority": 20,
                    "enabled": True,
                    "text": "If the customer's SIM was swapped 60 minutes ago or less, then hold it for the analysts as an account takeover, and keep checking the rest.",
                },
            ],
        }
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post("/decide", json=_start(sid, rules=rules_1))
            # SIM_SWAP at seq 2 (before RULES_UPDATE)
            await client.post("/decide", json={"session_id": sid, "seq": 2, "type": "SIM_SWAP", "ts": "2026-12-10T22:02:00+06:00", "customer": _cust()})
            # TRANSFER at seq 3: R-STOP matches & stops, but facts MUST still include f.mins_since_sim_swap from R-SKIPPED
            r3 = await client.post("/decide", json=_transfer(sid, 3, amount=500, ts="2026-12-10T22:05:00+06:00"))
            b3 = r3.json()
            assert b3["matched_rules"] == ["R-STOP"]
            assert b3["facts"] == {"f.mins_since_sim_swap": 3}

            # RULES_UPDATE at seq 4 introducing f.out_count_10m (never read before)
            await client.post(
                "/decide",
                json={
                    "session_id": sid,
                    "seq": 4,
                    "type": "RULES_UPDATE",
                    "ts": "2026-12-10T22:06:00+06:00",
                    "rules": {
                        "version": "R-2",
                        "default": {"decision": "APPROVE", "reason": "NONE"},
                        "rules": [
                            {
                                "id": "R-OUT",
                                "priority": 10,
                                "enabled": True,
                                "text": "If the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then hold it for the analysts as mule activity, and keep checking the rest.",
                            }
                        ],
                    },
                },
            )
            # seq 5 must see seq 3 (from BEFORE RULES_UPDATE)
            r5 = await client.post("/decide", json=_transfer(sid, 5, amount=500, ts="2026-12-10T22:07:00+06:00"))
            b5 = r5.json()
            assert b5["decision"] == "HOLD"
            assert b5["facts"] == {"f.out_count_10m": 1}

    asyncio.run(run())


def test_edge_balance_after_on_declines_and_hold_capacity_exceeded():
    async def run():
        sid = "H-EDGE-2"
        rules = {
            "version": "R-1",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {
                    "id": "R-HOLD-100",
                    "priority": 10,
                    "enabled": True,
                    "text": "If the amount is 100 Taka or more and the amount is 2000 Taka or less and the transaction hour in Dhaka is 22, then hold it for the analysts as mule activity, and keep checking the rest.",
                },
                {
                    "id": "R-FREEZE-3000",
                    "priority": 20,
                    "enabled": True,
                    "text": "If the amount is 3000 Taka or more, then decline it as an account takeover, freeze the account, and don't check any further rules.",
                },
            ],
        }
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post("/decide", json=_start(sid, balance=5000, cap=1, rules=rules))

            # seq 2: insufficient funds -> balance_after present and unchanged (5000)
            r2 = await client.post("/decide", json=_transfer(sid, 2, amount=6000))
            assert r2.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"]
            assert r2.json()["balance_after"] == 5000

            # seq 3: HOLD (uses capacity=1) -> balance_after = 4000
            r3 = await client.post("/decide", json=_transfer(sid, 3, amount=1000))
            assert r3.json()["decision"] == "HOLD"
            assert r3.json()["balance_after"] == 4000

            # seq 4: HOLD_CAPACITY_EXCEEDED -> keeps matched_rules and facts, approves (4000 - 500 = 3500)
            r4 = await client.post("/decide", json=_transfer(sid, 4, amount=500))
            b4 = r4.json()
            assert b4["decision"] == "APPROVE"
            assert b4["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
            assert b4["matched_rules"] == ["R-HOLD-100"]
            assert b4["facts"] == {"txn.hour": 22}
            assert b4["balance_after"] == 3500

            # seq 5: trigger FREEZE
            r5 = await client.post("/decide", json=_transfer(sid, 5, amount=3000))
            assert r5.json()["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
            assert r5.json()["balance_after"] == 3500

            # seq 6: frozen decline -> balance_after present and unchanged (3500)
            r6 = await client.post("/decide", json=_transfer(sid, 6, amount=100))
            assert r6.json()["reason_codes"] == ["ACCOUNT_FROZEN"]
            assert r6.json()["balance_after"] == 3500

    asyncio.run(run())


def test_edge_duplicate_after_rules_update_400_turn_and_gap_timeout():
    async def run():
        sid = "H-EDGE-3"
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post("/decide", json=_start(sid, balance=10000, gap_ms=60))

            # seq 2 invalid (400 MISSING_FIELD) does NOT consume seq 2's turn
            bad_ev = _transfer(sid, 2, amount=1000)
            del bad_ev["amount"]
            r_bad = await client.post("/decide", json=bad_ev)
            assert r_bad.status_code == 400
            assert r_bad.json() == {"error": "MISSING_FIELD"}

            # Valid seq 2 is accepted afterwards
            ev2 = _transfer(sid, 2, amount=1000)
            r2 = await client.post("/decide", json=ev2)
            assert r2.status_code == 200
            first_resp = r2.json()
            assert first_resp["decision"] == "APPROVE"

            # seq 3: RULES_UPDATE changes default to DECLINE
            await client.post(
                "/decide",
                json={
                    "session_id": sid,
                    "seq": 3,
                    "type": "RULES_UPDATE",
                    "ts": "2026-12-10T22:11:00+06:00",
                    "rules": {"version": "R-2", "default": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"}, "rules": []},
                },
            )

            # Duplicate seq 2 returns exact first stored response (APPROVE, not DECLINE)
            r2_dup = await client.post("/decide", json=ev2)
            assert r2_dup.status_code == 200
            assert r2_dup.json() == first_resp

            # Drop seq 4; send seq 5 -> waits ~60ms, then proceeds
            t0 = time.perf_counter()
            r5 = await client.post("/decide", json=_transfer(sid, 5, amount=500, ts="2026-12-10T22:15:00+06:00"))
            elapsed_ms = (time.perf_counter() - t0) * 1000
            assert r5.status_code == 200
            assert elapsed_ms >= 45

            # Late copy of seq 4 -> 409 STALE_SEQ
            r4_late = await client.post("/decide", json=_transfer(sid, 4, amount=500, ts="2026-12-10T22:12:00+06:00"))
            assert r4_late.status_code == 409
            assert r4_late.json() == {"error": "STALE_SEQ"}

    asyncio.run(run())


def test_edge_slow_llm_does_not_block_other_sessions():
    async def run():
        async def slow_llm(text: str):
            await asyncio.sleep(0.5)
            return None

        transport = httpx.ASGITransport(app=app)
        with patch("app.compiler.llm_compile", side_effect=slow_llm):
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # Start fast session S-FAST
                await client.post("/decide", json=_start("H-FAST"))

                # Launch slow uncompilable-by-parser SESSION_START on H-SLOW
                slow_start = _start(
                    "H-SLOW",
                    rules={
                        "version": "R-SLOW",
                        "default": {"decision": "APPROVE", "reason": "NONE"},
                        "rules": [{"id": "R-1", "priority": 10, "enabled": True, "text": "Unmatched phrasing needing slow LLM."}],
                    },
                )
                slow_task = asyncio.create_task(client.post("/decide", json=slow_start))
                await asyncio.sleep(0.05)

                # H-FAST must answer immediately (< 0.2s) while H-SLOW is awaiting slow LLM
                t0 = time.perf_counter()
                r_fast = await client.post("/decide", json=_transfer("H-FAST", 2, amount=100))
                fast_dt = time.perf_counter() - t0
                assert r_fast.status_code == 200
                assert fast_dt < 0.2, f"Fast session blocked for {fast_dt:.3f}s"

                r_slow = await slow_task
                assert r_slow.status_code == 200

    asyncio.run(run())


def test_hostile_bodies_never_422_and_never_crash():
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Invalid UTF-8 bytes
            r1 = await client.post("/decide", content=b"\xff\xfe\x00\x80", headers={"Content-Type": "application/json"})
            assert r1.status_code == 400 and r1.json() == {"error": "MALFORMED_JSON"}

            # 2. Deeply nested garbage
            nested: dict = {"x": 1}
            for _ in range(150):
                nested = {"n": nested}
            r2 = await client.post("/decide", json={"session_id": "S-X", "seq": 1, "type": "SESSION_START", "ts": "2026-12-10T22:00:00+06:00", "config": nested})
            assert r2.status_code == 400 and r2.status_code != 422

            # 3. Huge integers (> 64-bit)
            await client.post("/decide", json=_start("H-HUGE", balance=10**30))
            r3 = await client.post("/decide", json=_transfer("H-HUGE", 2, amount=10**25))
            assert r3.status_code == 200
            assert r3.json()["balance_after"] == (10**30) - (10**25)

            # 4. Uncompilable rule text in RULES_UPDATE -> never 422
            r4 = await client.post(
                "/decide",
                json={
                    "session_id": "H-HUGE",
                    "seq": 3,
                    "type": "RULES_UPDATE",
                    "ts": "2026-12-10T22:05:00+06:00",
                    "rules": {
                        "version": "BAD",
                        "default": {"decision": "APPROVE", "reason": "NONE"},
                        "rules": [{"id": "R-GARBAGE", "priority": 1, "enabled": True, "text": "<<< total nonsense 999999999999999999999 >>>"}],
                    },
                },
            )
            assert r4.status_code == 200 and r4.json()["decision"] == "ACK"

    asyncio.run(run())


def test_edge_background_compile_awaited_at_step_4():
    async def run():
        async def slow_valid_llm(text: str):
            await asyncio.sleep(0.25)
            return {
                "when": {"fact": "event.amount", "op": "gte", "value": 500},
                "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
                "stop": False,
            }

        transport = httpx.ASGITransport(app=app)
        with (
            patch("app.compiler._RULESET_DEADLINE_SEC", 0.05),
            patch("app.compiler.llm_compile", side_effect=slow_valid_llm),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                t0 = time.perf_counter()
                r1 = await client.post(
                    "/decide",
                    json=_start(
                        "H-BG-AWAIT",
                        rules={
                            "version": "BG-1",
                            "default": {"decision": "APPROVE", "reason": "NONE"},
                            "rules": [{"id": "R-BG", "priority": 10, "enabled": True, "text": "Unmatched phrasing taking 250ms."}],
                        },
                    ),
                )
                ack_dt = time.perf_counter() - t0
                assert r1.status_code == 200 and r1.json()["decision"] == "ACK"
                assert ack_dt < 0.2  # ACK returned at ~0.05s without waiting 0.25s

                # Step 4 awaits the background compile instead of dropping R-BG!
                r2 = await client.post("/decide", json=_transfer("H-BG-AWAIT", 2, amount=1000))
                b2 = r2.json()
                assert b2["decision"] == "HOLD"
                assert b2["matched_rules"] == ["R-BG"]
                assert b2["reason_codes"] == ["MULE_ACTIVITY"]

    asyncio.run(run())
