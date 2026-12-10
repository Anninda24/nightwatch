"""Replay Night 0 deliveries against a Night Watch server and diff every field."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx


def diff_response(idx: int, seq: int, expected_status: int, expected_body: dict[str, Any], actual_status: int, actual_body: Any) -> list[str]:
    """Compare status and graded response fields, returning human-readable diffs."""
    diffs: list[str] = []
    if actual_status != expected_status:
        diffs.append(f"delivery[{idx}] seq={seq}: status expected {expected_status}, got {actual_status} ({actual_body})")
        return diffs

    if not isinstance(actual_body, dict):
        diffs.append(f"delivery[{idx}] seq={seq}: expected JSON object body, got {type(actual_body).__name__}")
        return diffs

    if expected_status != 200:
        if actual_body.get("error") != expected_body.get("error"):
            diffs.append(f"delivery[{idx}] seq={seq}: error expected {expected_body.get('error')!r}, got {actual_body.get('error')!r}")
        return diffs

    for key in ("decision", "reason_codes", "matched_rules", "actions"):
        if actual_body.get(key) != expected_body.get(key):
            diffs.append(f"delivery[{idx}] seq={seq}: {key} expected {expected_body.get(key)!r}, got {actual_body.get(key)!r}")

    if "balance_after" in expected_body:
        if actual_body.get("balance_after") != expected_body.get("balance_after"):
            diffs.append(
                f"delivery[{idx}] seq={seq}: balance_after expected {expected_body.get('balance_after')!r}, got {actual_body.get('balance_after')!r}"
            )

    if "facts" in expected_body:
        exp_facts = expected_body["facts"]
        act_facts = actual_body.get("facts")
        if not isinstance(act_facts, dict):
            diffs.append(f"delivery[{idx}] seq={seq}: facts expected dict, got {act_facts!r}")
        else:
            for fk, fv in exp_facts.items():
                if fk not in act_facts:
                    diffs.append(f"delivery[{idx}] seq={seq}: facts[{fk!r}] missing (expected {fv!r})")
                elif act_facts[fk] != fv or type(act_facts[fk]) is not type(fv):
                    diffs.append(f"delivery[{idx}] seq={seq}: facts[{fk!r}] expected {fv!r}, got {act_facts[fk]!r}")
            for fk in act_facts:
                if fk not in exp_facts:
                    diffs.append(f"delivery[{idx}] seq={seq}: unexpected facts[{fk!r}]={act_facts[fk]!r}")

    return diffs


async def send_delivery(client: httpx.AsyncClient, url: str, delivery: dict[str, Any]) -> tuple[int, Any]:
    resp = await client.post(f"{url.rstrip('/')}/decide", json=delivery["event"])
    try:
        body = resp.json()
    except Exception:
        body = resp.text
    return resp.status_code, body


async def replay_file(path: Path, url: str) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]
    waves = data.get("waves", [])
    ooo_wave_idx = 0
    all_diffs: list[str] = []

    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d.get("wave") == "seq":
                status, body = await send_delivery(client, url, d)
                all_diffs.extend(diff_response(i, d["event"]["seq"], d["status"], d["body"], status, body))
                i += 1
            elif d.get("wave") == "ooo":
                block_id = d.get("block")
                group: list[tuple[int, dict[str, Any]]] = []
                while i < len(deliveries) and deliveries[i].get("wave") == "ooo" and deliveries[i].get("block") == block_id:
                    group.append((i, deliveries[i]))
                    i += 1

                # Order concurrently according to waves[ooo_wave_idx].order if present
                by_seq = {item["event"]["seq"]: (idx, item) for idx, item in group}
                if ooo_wave_idx < len(waves) and "order" in waves[ooo_wave_idx]:
                    ordered = [by_seq[s] for s in waves[ooo_wave_idx]["order"] if s in by_seq]
                    ooo_wave_idx += 1
                else:
                    ordered = group

                async def _delayed(delay_s: float, idx_item: tuple[int, dict[str, Any]]) -> tuple[int, dict[str, Any], int, Any]:
                    if delay_s > 0:
                        await asyncio.sleep(delay_s)
                    st, bd = await send_delivery(client, url, idx_item[1])
                    return idx_item[0], idx_item[1], st, bd

                tasks = [_delayed(pos * 0.03, idx_item) for pos, idx_item in enumerate(ordered)]
                results = await asyncio.gather(*tasks)
                for idx, item, status, body in sorted(results, key=lambda r: r[0]):
                    all_diffs.extend(diff_response(idx, item["event"]["seq"], item["status"], item["body"], status, body))
            else:
                raise ValueError(f"Unknown wave kind: {d.get('wave')!r}")

    if all_diffs:
        print(f"FAILED: {len(all_diffs)} mismatch(es) on {path.name}:")
        for line in all_diffs:
            print(f"  - {line}")
        return 1

    print(f"PASSED: All {len(deliveries)} deliveries in {path.name} matched!")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay Night 0 against Night Watch API")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="Base URL of Night Watch service")
    parser.add_argument("--file", default="docs/Night_Watch_Night_0.json", help="Path to Night JSON file")
    args = parser.parse_args()
    rc = asyncio.run(replay_file(Path(args.file), args.url))
    sys.exit(rc)


if __name__ == "__main__":
    main()
