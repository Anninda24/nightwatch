"""Phase 6 tests: Night 0 end-to-end ASGI replay and 20x30 concurrency stress test."""

import asyncio
import json
import time
from pathlib import Path

import httpx

from app.main import app
from tools.replay import diff_response


def test_night_0_end_to_end_asgi():
    async def run():
        data = json.loads(Path("docs/Night_Watch_Night_0.json").read_text(encoding="utf-8"))
        deliveries = data["deliveries"]
        waves = data.get("waves", [])
        ooo_idx = 0
        diffs: list[str] = []

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            i = 0
            while i < len(deliveries):
                d = deliveries[i]
                if d["wave"] == "seq":
                    r = await client.post("/decide", json=d["event"])
                    diffs.extend(diff_response(i, d["event"]["seq"], d["status"], d["body"], r.status_code, r.json()))
                    i += 1
                else:
                    block_id = d.get("block")
                    group = []
                    while i < len(deliveries) and deliveries[i].get("wave") == "ooo" and deliveries[i].get("block") == block_id:
                        group.append((i, deliveries[i]))
                        i += 1
                    by_seq = {item["event"]["seq"]: (idx, item) for idx, item in group}
                    ordered = [by_seq[s] for s in waves[ooo_idx]["order"]]
                    ooo_idx += 1

                    async def _send(delay_s: float, idx_item):
                        if delay_s > 0:
                            await asyncio.sleep(delay_s)
                        resp = await client.post("/decide", json=idx_item[1]["event"])
                        return idx_item[0], idx_item[1], resp.status_code, resp.json()

                    results = await asyncio.gather(*[_send(pos * 0.02, item) for pos, item in enumerate(ordered)])
                    for idx, item, st, bd in sorted(results, key=lambda x: x[0]):
                        diffs.extend(diff_response(idx, item["event"]["seq"], item["status"], item["body"], st, bd))

        assert diffs == []

    asyncio.run(run())


def test_stress_20_sessions_30_concurrent_events():
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            t0 = time.perf_counter()

            # 1. Start 20 isolated sessions
            start_tasks = []
            for s in range(20):
                sid = f"STRESS-{s}"
                ev = {
                    "session_id": sid,
                    "seq": 1,
                    "type": "SESSION_START",
                    "ts": "2026-12-10T22:00:00+06:00",
                    "config": {
                        "night_start": "2026-12-10T22:00:00+06:00",
                        "night_end": "2026-12-11T04:00:00+06:00",
                        "hold_capacity_per_hour": 5,
                        "gap_timeout_ms": 1500,
                        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
                        "rules": {
                            "version": "R-1",
                            "default": {"decision": "APPROVE", "reason": "NONE"},
                            "rules": [
                                {
                                    "id": "R-BIG",
                                    "priority": 10,
                                    "enabled": True,
                                    "text": "If the amount is 50000 Taka or more, then decline it as an account takeover, and don't check any further rules.",
                                }
                            ],
                        },
                    },
                }
                start_tasks.append(client.post("/decide", json=ev))

            start_resps = await asyncio.gather(*start_tasks)
            assert all(r.status_code == 200 for r in start_resps)

            # 2. Send 30 concurrent transfers of 1000 each per session (600 total requests)
            cust = {
                "id": "C-1",
                "segment": "SALARIED",
                "age_band": "26-35",
                "account_age_days": 100,
                "last_active_days": 1,
                "avg_monthly_out": 10000,
                "home_geo": "Dhaka",
            }
            txn_tasks = []
            for s in range(20):
                sid = f"STRESS-{s}"
                for seq in range(2, 32):
                    ev = {
                        "session_id": sid,
                        "seq": seq,
                        "type": "TRANSFER",
                        "ts": f"2026-12-10T22:{seq:02d}:00+06:00",
                        "customer": cust,
                        "account_id": "A-1",
                        "amount": 1000,
                        "rail": "NPSB",
                        "device_id": "D-1",
                        "geo": "Dhaka",
                        "counterparty": {"account_id": "X-1", "bank": "EBL", "name": "Bob", "first_seen": None},
                    }
                    txn_tasks.append((s, client.post("/decide", json=ev)))

            resps = await asyncio.gather(*[t for _, t in txn_tasks])
            elapsed = time.perf_counter() - t0
            assert elapsed < 8.0, f"Stress test took {elapsed:.2f}s (>= 8s)"

            per_session_approved = [0] * 20
            for (s, _), r in zip(txn_tasks, resps):
                assert r.status_code == 200
                if r.json()["decision"] == "APPROVE":
                    per_session_approved[s] += 1

            # Each session had 10000 balance -> exactly 10 approvals of 1000 each
            assert per_session_approved == [10] * 20

    asyncio.run(run())
