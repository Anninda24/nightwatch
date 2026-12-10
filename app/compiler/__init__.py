"""Rule compiler orchestrator: deterministic parser + LLM + verifier + cache."""

from __future__ import annotations

import asyncio
import copy
import logging
from typing import Any

from app.compiler.cache import RuleCache
from app.compiler.llm import llm_compile, llm_verify
from app.compiler.parser import parse_rule

logger = logging.getLogger(__name__)

_DEFAULT_CACHE = RuleCache()
_MAX_CONCURRENCY = 20
_RULESET_DEADLINE_SEC = 5.0


def _canonical_rule(rule: dict[str, Any]) -> dict[str, Any]:
    """Normalize optional freeze=False so det and llm compare fairly."""
    out = copy.deepcopy(rule)
    then = out.get("then")
    if isinstance(then, dict) and then.get("freeze") is False:
        then.pop("freeze", None)
    return out


def _never_matching_body() -> dict[str, Any]:
    return {
        "when": {"any": []},
        "then": {"decision": "APPROVE", "reason": "NONE"},
        "stop": False,
    }


async def compile_rule(
    text: str,
    cache: RuleCache | None = None,
    verify_with_llm: bool = False,
) -> dict[str, Any] | None:
    """Compile a single rule text into {when, then, stop}, or None if uncompilable."""
    active_cache = cache if cache is not None else _DEFAULT_CACHE
    cached = active_cache.get(text)
    if cached is not None:
        return copy.deepcopy(cached)

    det = parse_rule(text)
    if det is not None and not verify_with_llm:
        active_cache.set(text, det)
        return copy.deepcopy(det)

    llm = await llm_compile(text)

    chosen: dict[str, Any] | None = None
    if det is not None and llm is not None:
        if _canonical_rule(det) == _canonical_rule(llm):
            chosen = det
        else:
            verified = await llm_verify(text, det, llm)
            chosen = verified if verified is not None else det
    elif det is not None:
        chosen = det
    elif llm is not None:
        chosen = llm
    else:
        logger.warning("Failed to compile rule text (treating as never-matching): %s", text)
        return None

    active_cache.set(text, chosen)
    return copy.deepcopy(chosen)


async def compile_ruleset(
    ruleset_dict: dict[str, Any],
    cache: RuleCache | None = None,
) -> dict[str, Any]:
    """Compile all enabled rules in a ruleset concurrently with semaphore(8) and ~5s deadline.

    Never raises; uncompilable rules are logged and compiled as never-matching.
    """
    active_cache = cache if cache is not None else _DEFAULT_CACHE
    sem = asyncio.Semaphore(_MAX_CONCURRENCY)
    raw_rules = ruleset_dict.get("rules", [])

    async def _compile_one(idx: int, rule: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        async with sem:
            compiled = await compile_rule(rule["text"], cache=active_cache)
            return idx, compiled

    tasks: dict[asyncio.Task[tuple[int, dict[str, Any] | None]], int] = {}
    for idx, rule in enumerate(raw_rules):
        if not rule.get("enabled", True):
            continue
        task = asyncio.create_task(_compile_one(idx, rule))
        tasks[task] = idx

    results: dict[int, dict[str, Any] | None] = {}
    pending_map: dict[int, asyncio.Task[tuple[int, dict[str, Any] | None]]] = {}
    if tasks:
        done, pending = await asyncio.wait(tasks.keys(), timeout=_RULESET_DEADLINE_SEC)
        for t in done:
            try:
                idx, compiled = t.result()
                results[idx] = compiled
            except Exception as exc:  # pragma: no cover - defensive
                idx = tasks[t]
                logger.warning("Rule compilation task error for %s: %s", raw_rules[idx].get("id"), exc)
                results[idx] = parse_rule(raw_rules[idx]["text"])

        for t in pending:
            idx = tasks[t]
            pending_map[idx] = t
            logger.info(
                "Rule %s still compiling at %.1fs ACK deadline; continuing in background",
                raw_rules[idx].get("id"),
                _RULESET_DEADLINE_SEC,
            )

    compiled_rules: list[dict[str, Any]] = []
    for idx, rule in enumerate(raw_rules):
        if not rule.get("enabled", True):
            compiled_rules.append({
                "id": rule["id"],
                "priority": rule["priority"],
                "enabled": False,
                "text": rule.get("text", ""),
            })
            continue

        if idx in pending_map:
            placeholder = parse_rule(rule["text"]) or _never_matching_body()
            compiled_rules.append({
                "id": rule["id"],
                "priority": rule["priority"],
                "enabled": True,
                "when": placeholder["when"],
                "then": placeholder["then"],
                "stop": placeholder["stop"],
                "_text": rule["text"],
            })
            continue

        body = results.get(idx)
        if body is None:
            logger.warning("Rule %s uncompilable; compiling as never-matching", rule.get("id"))
            body = _never_matching_body()

        compiled_rules.append({
            "id": rule["id"],
            "priority": rule["priority"],
            "enabled": True,
            "when": body["when"],
            "then": body["then"],
            "stop": body["stop"],
        })

    return {
        "version": ruleset_dict["version"],
        "default": copy.deepcopy(ruleset_dict["default"]),
        "rules": compiled_rules,
        "_pending": pending_map,
    }


async def ensure_ruleset_ready(compiled: dict[str, Any], timeout: float = 6.0) -> None:
    """Await any pending background rule compilations before evaluating step 4."""
    pending_map: dict[int, asyncio.Task[tuple[int, dict[str, Any] | None]]] | None = compiled.get("_pending")
    if not pending_map:
        return

    await asyncio.wait(pending_map.values(), timeout=timeout)
    rules = compiled["rules"]
    for idx, task in list(pending_map.items()):
        entry = rules[idx]
        text = entry.pop("_text", "")
        body: dict[str, Any] | None = None
        if task.done() and not task.cancelled():
            try:
                _, body = task.result()
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Background rule compile error for %s: %s", entry.get("id"), exc)
        else:
            task.cancel()
            logger.warning("Background rule compile timed out for %s; falling back", entry.get("id"))

        if body is None and text:
            body = parse_rule(text)
        if body is None:
            body = _never_matching_body()

        entry["when"] = body["when"]
        entry["then"] = body["then"]
        entry["stop"] = body["stop"]

    pending_map.clear()
