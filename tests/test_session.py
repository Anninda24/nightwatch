"""Phase 2 tests for per-session ordering, gap timer, deduplication, and stale seq."""

import asyncio
import copy

import pytest

from app.session import Session, SessionManager
from app.validate import ValidationError


def _session_start(sid: str = "S-1", gap_timeout_ms: int = 80):
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": gap_timeout_ms,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
            "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
        },
    }


def _sim_swap(sid: str, seq: int, received_at: str = "2026-12-10T22:05:00+06:00"):
    return {
        "session_id": sid,
        "seq": seq,
        "type": "SIM_SWAP",
        "ts": f"2026-12-10T22:0{seq}:00+06:00",
        "received_at": received_at,
        "customer": {
            "id": "C-1",
            "segment": "SALARIED",
            "age_band": "26-35",
            "account_age_days": 100,
            "last_active_days": 1,
            "avg_monthly_out": 5000,
            "home_geo": "Dhaka",
        },
    }


def test_ooo_pair_processes_in_seq_order():
    async def run():
        order: list[int] = []

        async def proc(session: Session, event: dict):
            order.append(event["seq"])
            return 200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": [], "seq_echo": event["seq"]}

        mgr = SessionManager(processor=proc)
        await mgr.handle_event(_session_start())

        t3 = asyncio.create_task(mgr.handle_event(_sim_swap("S-1", 3)))
        await asyncio.sleep(0.02)
        assert order == [1]  # seq 3 is waiting for seq 2

        t2 = asyncio.create_task(mgr.handle_event(_sim_swap("S-1", 2)))
        r2, r3 = await asyncio.gather(t2, t3)
        assert order == [1, 2, 3]
        assert r2[1]["seq_echo"] == 2
        assert r3[1]["seq_echo"] == 3

    asyncio.run(run())


def test_dropped_seq_gap_timeout_and_stale():
    async def run():
        order: list[int] = []

        async def proc(session: Session, event: dict):
            order.append(event["seq"])
            return 200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}

        mgr = SessionManager(processor=proc)
        await mgr.handle_event(_session_start(gap_timeout_ms=60))

        # Send seq 3 without seq 2; should proceed after ~60ms
        st, _ = await mgr.handle_event(_sim_swap("S-1", 3))
        assert st == 200
        assert order == [1, 3]
        assert 2 in mgr.sessions["S-1"].given_up

        # Late seq 2 arrives -> 409 STALE_SEQ
        with pytest.raises(ValidationError) as exc:
            await mgr.handle_event(_sim_swap("S-1", 2))
        assert exc.value.status == 409 and exc.value.code == "STALE_SEQ"

    asyncio.run(run())


def test_duplicate_returns_cached_even_after_rules_update_and_ignores_received_at():
    async def run():
        counter = 0

        async def proc(session: Session, event: dict):
            nonlocal counter
            counter += 1
            return 200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": [], "call": counter}

        mgr = SessionManager(processor=proc)
        await mgr.handle_event(_session_start())

        ev2 = _sim_swap("S-1", 2, received_at="2026-12-10T22:02:01+06:00")
        st1, body1 = await mgr.handle_event(ev2)

        # RULES_UPDATE at seq 3
        await mgr.handle_event({
            "session_id": "S-1",
            "seq": 3,
            "type": "RULES_UPDATE",
            "ts": "2026-12-10T22:03:00+06:00",
            "rules": {"version": "R-2", "default": {"decision": "HOLD", "reason": "NONE"}, "rules": []},
        })

        # Duplicate seq 2 with different received_at and extra field
        ev2_dup = copy.deepcopy(ev2)
        ev2_dup["received_at"] = "2026-12-10T22:09:59+06:00"
        ev2_dup["extra_ignored"] = 123
        st2, body2 = await mgr.handle_event(ev2_dup)
        assert st1 == st2 == 200
        assert body1 == body2
        assert counter == 3  # proc was NOT called again

        # Mismatched payload for seq 2 -> 409 PAYLOAD_MISMATCH
        ev2_bad = copy.deepcopy(ev2)
        ev2_bad["ts"] = "2026-12-10T22:02:30+06:00"
        with pytest.raises(ValidationError) as exc:
            await mgr.handle_event(ev2_bad)
        assert exc.value.status == 409 and exc.value.code == "PAYLOAD_MISMATCH"

    asyncio.run(run())


def test_duplicate_while_buffered_awaits_same_future():
    async def run():
        calls = 0

        async def proc(session: Session, event: dict):
            nonlocal calls
            calls += 1
            return 200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}

        mgr = SessionManager(processor=proc)
        await mgr.handle_event(_session_start())

        ev3 = _sim_swap("S-1", 3)
        ev3_dup = copy.deepcopy(ev3)
        ev3_dup["received_at"] = "2026-12-10T22:05:30+06:00"

        t3a = asyncio.create_task(mgr.handle_event(ev3))
        await asyncio.sleep(0.01)
        t3b = asyncio.create_task(mgr.handle_event(ev3_dup))
        await asyncio.sleep(0.01)

        # Mismatch while buffered
        ev3_bad = copy.deepcopy(ev3)
        ev3_bad["ts"] = "2026-12-10T22:03:59+06:00"
        with pytest.raises(ValidationError) as exc:
            await mgr.handle_event(ev3_bad)
        assert exc.value.status == 409 and exc.value.code == "PAYLOAD_MISMATCH"

        # Now send seq 2 so both t3a and t3b resolve
        await mgr.handle_event(_sim_swap("S-1", 2))
        r3a, r3b = await asyncio.gather(t3a, t3b)
        assert r3a == r3b
        assert calls == 3  # 1, 2, 3 once each

    asyncio.run(run())
