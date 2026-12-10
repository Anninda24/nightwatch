"""Per-session ordering, gap timer, deduplication, and state management."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.validate import ValidationError, validate_session_and_accounts

SCHEMA_KEYS_BY_TYPE: dict[str, tuple[str, ...]] = {
    "SESSION_START": ("session_id", "seq", "type", "ts", "config"),
    "SESSION_END": ("session_id", "seq", "type", "ts"),
    "RULES_UPDATE": ("session_id", "seq", "type", "ts", "rules"),
    "LOGIN": ("session_id", "seq", "type", "ts", "customer", "device_id", "geo", "success"),
    "SIM_SWAP": ("session_id", "seq", "type", "ts", "customer"),
    "DEVICE_CHANGE": ("session_id", "seq", "type", "ts", "customer", "old_device_id", "new_device_id"),
    "PASSWORD_RESET": ("session_id", "seq", "type", "ts", "customer", "device_id", "method"),
    "BENEFICIARY_ADD": ("session_id", "seq", "type", "ts", "customer", "beneficiary"),
    "TRANSFER": ("session_id", "seq", "type", "ts", "customer", "account_id", "amount", "rail", "device_id", "geo", "counterparty", "memo"),
    "MFS_CASHOUT": ("session_id", "seq", "type", "ts", "customer", "account_id", "amount", "agent_id", "geo", "memo"),
    "CARD_TXN": ("session_id", "seq", "type", "ts", "customer", "account_id", "amount", "card_id", "merchant", "entry_mode"),
    "BILL_PAY": ("session_id", "seq", "type", "ts", "customer", "account_id", "amount", "biller_category"),
    "SALARY_CREDIT": ("session_id", "seq", "type", "ts", "customer", "account_id", "amount", "source"),
    "REMITTANCE_IN": ("session_id", "seq", "type", "ts", "customer", "account_id", "amount", "source_country"),
    "ANALYST_VERDICT": ("session_id", "seq", "type", "ts", "ref_seq", "verdict"),
}


def compute_payload_hash(event: dict[str, Any]) -> str:
    """Canonical SHA-256 hash excluding received_at and unlisted extra fields."""
    keys = SCHEMA_KEYS_BY_TYPE.get(event.get("type", ""), ())
    canonical = {k: event[k] for k in keys if k in event}
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class PendingEvent:
    event: dict[str, Any]
    payload_hash: str
    future: asyncio.Future[tuple[int, dict[str, Any]]]


@dataclass
class StoredResult:
    payload_hash: str
    status: int
    body: dict[str, Any]


@dataclass
class OpenHold:
    seq: int
    account_id: str
    amount: int
    rail: str | None = None
    counterparty_account_id: str | None = None


@dataclass
class Session:
    session_id: str
    next_seq: int = 1
    buffer: dict[int, PendingEvent] = field(default_factory=dict)
    processed: dict[int, StoredResult] = field(default_factory=dict)
    given_up: set[int] = field(default_factory=set)
    history: list[dict[str, Any]] = field(default_factory=list)
    events_by_seq: dict[int, dict[str, Any]] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    account_ids: set[str] = field(default_factory=set)
    ledger: dict[str, int] = field(default_factory=dict)
    holds: dict[int, OpenHold] = field(default_factory=dict)
    frozen: set[str] = field(default_factory=set)
    fraud_payees: set[str] = field(default_factory=set)
    beneficiaries: dict[tuple[str, str], float] = field(default_factory=dict)
    hold_usage: dict[tuple[str, int], int] = field(default_factory=dict)
    ruleset: Any = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    gap_timer: asyncio.TimerHandle | None = None
    gap_target_seq: int | None = None


EventProcessor = Callable[[Session, dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]]

ACK_BODY = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


async def default_ack_processor(session: Session, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Placeholder processor used before Phase 3/4/5 engine is wired in."""
    if event["type"] == "SESSION_START":
        cfg = event["config"]
        session.config = cfg
        session.account_ids = {a["account_id"] for a in cfg["accounts"]}
        session.ledger = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
    return 200, ACK_BODY


class SessionManager:
    """Manages isolated per-session state and strict seq ordering."""

    def __init__(self, processor: EventProcessor = default_ack_processor) -> None:
        self.sessions: dict[str, Session] = {}
        self.processor = processor

    def _get_or_create_session(self, event: dict[str, Any]) -> Session:
        sid = event["session_id"]
        session = self.sessions.get(sid)
        if session is None:
            if event["type"] != "SESSION_START":
                raise ValidationError(400, "UNKNOWN_SESSION")
            cfg = event["config"]
            session = Session(
                session_id=sid,
                config=cfg,
                account_ids={a["account_id"] for a in cfg["accounts"]},
                ledger={a["account_id"]: a["balance"] for a in cfg["accounts"]},
            )
            self.sessions[sid] = session
        return session

    async def handle_event(self, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        session = self._get_or_create_session(event)
        validate_session_and_accounts(event, session.account_ids)

        seq = event["seq"]
        payload_hash = compute_payload_hash(event)

        async with session.lock:
            if seq in session.processed:
                stored = session.processed[seq]
                if stored.payload_hash != payload_hash:
                    raise ValidationError(409, "PAYLOAD_MISMATCH")
                return stored.status, stored.body

            if seq in session.buffer:
                pending = session.buffer[seq]
                if pending.payload_hash != payload_hash:
                    raise ValidationError(409, "PAYLOAD_MISMATCH")
                fut = pending.future
            elif seq in session.given_up or seq < session.next_seq:
                raise ValidationError(409, "STALE_SEQ")
            else:
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                session.buffer[seq] = PendingEvent(event=event, payload_hash=payload_hash, future=fut)
                await self._drain_locked(session)

        return await fut

    def _cancel_gap_timer(self, session: Session) -> None:
        if session.gap_timer is not None:
            session.gap_timer.cancel()
            session.gap_timer = None
            session.gap_target_seq = None

    def _arm_gap_timer(self, session: Session) -> None:
        if session.gap_timer is not None and session.gap_target_seq == session.next_seq:
            return
        self._cancel_gap_timer(session)
        timeout_ms = session.config.get("gap_timeout_ms", 1500)
        delay = max(0.0, timeout_ms / 1000.0)
        target = session.next_seq
        loop = asyncio.get_running_loop()

        def _fire() -> None:
            asyncio.create_task(self._on_gap_timeout(session, target))

        session.gap_target_seq = target
        session.gap_timer = loop.call_later(delay, _fire)

    async def _on_gap_timeout(self, session: Session, expected_next_seq: int) -> None:
        async with session.lock:
            if session.next_seq != expected_next_seq or not session.buffer:
                return
            lowest = min(session.buffer)
            for s in range(session.next_seq, lowest):
                session.given_up.add(s)
            session.next_seq = lowest
            self._cancel_gap_timer(session)
            await self._drain_locked(session)

    async def _drain_locked(self, session: Session) -> None:
        while session.next_seq in session.buffer:
            self._cancel_gap_timer(session)
            seq = session.next_seq
            pending = session.buffer.pop(seq)
            try:
                status, body = await self.processor(session, pending.event)
            except Exception as exc:
                if not pending.future.done():
                    pending.future.set_exception(exc)
                raise
            session.processed[seq] = StoredResult(
                payload_hash=pending.payload_hash,
                status=status,
                body=body,
            )
            session.events_by_seq[seq] = pending.event
            session.history.append(pending.event)
            session.next_seq += 1
            if not pending.future.done():
                pending.future.set_result((status, body))

        if session.buffer:
            self._arm_gap_timer(session)
