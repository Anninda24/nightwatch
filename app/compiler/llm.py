"""Provider-agnostic async LLM compiler and verifier via httpx."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from typing import Any

import httpx

from app.compiler.keyword_table import (
    BUILTIN_FACTS,
    DECISIONS,
    EVENT_FIELDS,
    EVENT_TYPES,
    FEATURES,
    OPERATORS,
    REASONS,
)
from app.compiler.validate import validate_compiled_rule

logger = logging.getLogger(__name__)

_HARD_TIMEOUT_SEC = 4.0


def _build_keyword_table_prompt() -> str:
    lines: list[str] = ["## KEYWORD TABLE", "### Event Types"]
    for k, desc in EVENT_TYPES.items():
        lines.append(f"- {k}: {desc}")
    lines.append("\n### Event Fields (event.*)")
    for k, desc in EVENT_FIELDS.items():
        lines.append(f"- {k}: {desc}")
    lines.append("\n### Built-in Facts")
    for k, info in BUILTIN_FACTS.items():
        lines.append(f"- {k} ({info['type']}): {info['meaning']}")
    lines.append("\n### Features (f.*)")
    for name, f in FEATURES.items():
        lines.append(
            f"- {name}: kind={f['kind']}, types={f['types']}, key={f['key']}, "
            f"window_min={f['window_min']}, include_current={f['include_current']}, "
            f"field={f['field']}, filter={f['filter']}, empty={f['empty']}"
        )
    return "\n".join(lines)


SYSTEM_PROMPT = (
    "You are the Night Watch rule compiler. Convert an English fraud rule into exact JSON.\n"
    "Output ONLY a single JSON object matching this schema:\n"
    '{"when": <condition>, "then": {"decision": "APPROVE|HOLD|DECLINE", '
    '"reason": "ACCOUNT_TAKEOVER|MULE_ACTIVITY|SOCIAL_ENGINEERING_SCAM|CARD_TESTING|DORMANT_REACTIVATION|NONE", '
    '"freeze": <bool, optional, only true on DECLINE>}, "stop": <bool>}\n\n'
    f"Valid operators: {sorted(OPERATORS)}\n"
    f"Valid decisions: {sorted(DECISIONS)}\n"
    f"Valid reasons: {sorted(REASONS)}\n\n"
    "Condition forms:\n"
    '- Leaf: {"fact": "<keyword>", "op": "<op>", "value": <val>}\n'
    '- All: {"all": [<cond>, ...]}\n'
    '- Any: {"any": [<cond>, ...]}\n'
    '- Not: {"not": <cond>}\n\n'
    "Conventions:\n"
    "- gte: 'X or more', 'at least X'; lte: 'X or less', 'no more than X'; gt: 'more than X'; lt: 'less than X'.\n"
    "- neq: 'is not equal to', 'is something other than'; in/not_in: 'is one of'/'is none of'; contains_any: 'contains any of these, ignoring case'.\n"
    "- is_missing: 'is missing or null' (value: null). not: 'it is not the case that ...'.\n"
    "- A concept the keyword table does not define MUST be compiled as a leaf on a fact named `unknown.<slug>` (it evaluates as missing).\n\n"
    + _build_keyword_table_prompt()
    + "\n\n## WORKED EXAMPLES (from Rule Language §1.7)\n"
    'Example 1 (R-1 R-ATO-02):\nText: "If the customer\'s SIM was swapped 60 minutes ago or less, and it\'s a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don\'t check any further rules."\n'
    'JSON: {"when": {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}, {"fact": "counterparty.is_new", "op": "eq", "value": true}, {"any": [{"fact": "event.amount", "op": "gte", "value": 50000}, {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]}, "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true}, "stop": true}\n\n'
    'Example 2 (R-2 R-ATO-02):\nText: "Decline it as an account takeover and freeze the account when three things come together: the customer\'s latest SIM swap was 60 minutes ago or less, it\'s a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don\'t check any further rules."\n'
    'JSON: {"when": {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}, {"fact": "counterparty.is_new", "op": "eq", "value": true}, {"any": [{"fact": "event.amount", "op": "gte", "value": 50000}, {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]}, "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true}, "stop": true}\n\n'
    'Example 3 (R-2 R-ATO-03):\nText: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."\n'
    'JSON: {"when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2}, {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]}, "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"}, "stop": false}\n'
)


def _get_config() -> tuple[str, list[str], str]:
    provider = os.environ.get("LLM_PROVIDER", "gemini").strip().lower()
    raw_keys: list[str] = []
    for env_name in ("LLM_API_KEY", "LLM_API_KEY_2", "LLM_API_KEYS"):
        val = os.environ.get(env_name, "").strip()
        if val:
            for part in val.split(","):
                k = part.strip()
                if k and k not in raw_keys:
                    raw_keys.append(k)
    model = os.environ.get("LLM_MODEL", "").strip()
    if not model:
        if provider == "gemini":
            model = "gemini-3.5-flash-lite"
        elif provider == "anthropic":
            model = "claude-3-5-haiku-latest"
        else:
            model = "gpt-4o-mini"
    return provider, raw_keys, model


def _extract_json(raw_text: str) -> dict[str, Any] | None:
    s = raw_text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


async def _call_provider(
    provider: str, api_keys: list[str], model: str, user_prompt: str
) -> dict[str, Any] | None:
    if not api_keys:
        return None
    max_attempts = 3
    async with httpx.AsyncClient(trust_env=False, timeout=_HARD_TIMEOUT_SEC) as client:
        for attempt in range(max_attempts):
            api_key = api_keys[attempt % len(api_keys)]
            try:
                if provider == "gemini":
                    url = (
                        f"https://generativelanguage.googleapis.com/v1beta/models/"
                        f"{model}:generateContent?key={api_key}"
                    )
                    payload = {
                        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                        "generationConfig": {
                            "temperature": 0,
                            "responseMimeType": "application/json",
                        },
                    }
                    resp = await client.post(url, json=payload)
                elif provider == "anthropic":
                    url = "https://api.anthropic.com/v1/messages"
                    headers = {
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    }
                    payload = {
                        "model": model,
                        "max_tokens": 1024,
                        "temperature": 0,
                        "system": SYSTEM_PROMPT,
                        "messages": [{"role": "user", "content": user_prompt}],
                    }
                    resp = await client.post(url, headers=headers, json=payload)
                elif provider == "openai":
                    url = "https://api.openai.com/v1/chat/completions"
                    headers = {
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    }
                    payload = {
                        "model": model,
                        "temperature": 0,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": user_prompt},
                        ],
                    }
                    resp = await client.post(url, headers=headers, json=payload)
                else:
                    logger.warning("Unknown LLM_PROVIDER: %s", provider)
                    return None

                if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                    delay = (0.25 * (2 ** attempt)) + random.uniform(0.0, 0.15)
                    logger.warning("LLM HTTP %s (attempt %d), retrying in %.2fs", resp.status_code, attempt + 1, delay)
                    await asyncio.sleep(delay)
                    continue
                if resp.status_code != 200:
                    logger.warning("LLM HTTP %s: %s", resp.status_code, resp.text[:200])
                    return None

                data = resp.json()
                if provider == "gemini":
                    text_out = data["candidates"][0]["content"]["parts"][0]["text"]
                elif provider == "anthropic":
                    text_out = data["content"][0]["text"]
                else:
                    text_out = data["choices"][0]["message"]["content"]
                return _extract_json(text_out)
            except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
                logger.warning(
                    "LLM call error (attempt %d): %s: %s",
                    attempt + 1,
                    type(exc).__name__,
                    exc,
                )
                if attempt < max_attempts - 1:
                    delay = (0.25 * (2 ** attempt)) + random.uniform(0.0, 0.15)
                    await asyncio.sleep(delay)
                    continue
                return None
    return None


async def llm_compile(text: str) -> dict[str, Any] | None:
    """Compile a rule text using the configured LLM. Returns None if no key or invalid."""
    provider, api_keys, model = _get_config()
    if not api_keys:
        return None
    user_prompt = f"Compile this rule into JSON:\n{text}"
    res = await _call_provider(provider, api_keys, model, user_prompt)
    if res is not None and validate_compiled_rule(res):
        return res
    return None


async def llm_verify(
    text: str, cand_a: dict[str, Any], cand_b: dict[str, Any]
) -> dict[str, Any] | None:
    """Ask the LLM to verify between two candidate compilations or return a corrected rule."""
    provider, api_keys, model = _get_config()
    if not api_keys:
        return None
    user_prompt = (
        f"Rule text:\n{text}\n\n"
        f"Candidate A:\n{json.dumps(cand_a, ensure_ascii=False)}\n\n"
        f"Candidate B:\n{json.dumps(cand_b, ensure_ascii=False)}\n\n"
        "Choose the candidate that matches the rule text exactly, or return a corrected JSON rule."
    )
    res = await _call_provider(provider, api_keys, model, user_prompt)
    if res is not None and validate_compiled_rule(res):
        return res
    return None
