"""SHA-256 rule compilation cache (in-memory with optional JSON persistence)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def hash_rule_text(text: str) -> str:
    """Return the SHA-256 hex digest of rule text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RuleCache:
    """In-memory rule cache keyed by sha256(text), with optional JSON persistence."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path: Path | None = Path(path) if path is not None else None
        self._store: dict[str, dict[str, Any]] = {}
        if self._path is not None and self._path.exists():
            try:
                with open(self._path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._store = data
            except (OSError, json.JSONDecodeError):
                self._store = {}

    def get(self, text: str) -> dict[str, Any] | None:
        return self._store.get(hash_rule_text(text))

    def set(self, text: str, compiled: dict[str, Any]) -> None:
        self._store[hash_rule_text(text)] = compiled
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "w", encoding="utf-8") as f:
                json.dump(self._store, f, ensure_ascii=False, indent=2)

    def clear(self) -> None:
        self._store.clear()

    def __len__(self) -> int:
        return len(self._store)
