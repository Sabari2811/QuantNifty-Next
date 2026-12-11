"""Time-based lookback for trade confirmation.

Confirmation V2 compares the current snapshot with a *previous* one. Using the
immediately preceding poll made the result depend on the poll interval (an
8-25 point move in 2 seconds is rare) and on whoever last triggered a fetch.
This buffer instead returns the snapshot closest to a fixed lookback age, and
nothing at all when no snapshot of a suitable age exists (fail closed).
"""
from __future__ import annotations

import os
from collections import deque
from datetime import datetime
from typing import Any

DEFAULT_LOOKBACK_SECONDS = float(os.getenv("CONFIRMATION_LOOKBACK_SECONDS", "60"))


def _ts(value: Any) -> datetime | None:
    try:
        raw = str(value or "").strip()
        return datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None
    except ValueError:
        return None


class SnapshotHistory:
    def __init__(self, lookback_seconds: float = DEFAULT_LOOKBACK_SECONDS, tolerance_seconds: float | None = None, max_items: int = 2000) -> None:
        self.lookback = max(1.0, float(lookback_seconds))
        # A snapshot older than lookback + tolerance is too stale to compare with.
        self.tolerance = float(tolerance_seconds) if tolerance_seconds is not None else max(60.0, self.lookback)
        self._items: deque[tuple[datetime, dict[str, Any]]] = deque(maxlen=max_items)

    def add(self, snapshot: dict[str, Any]) -> None:
        stamp = _ts(snapshot.get("timestamp"))
        if stamp is None:
            return
        if self._items and stamp <= self._items[-1][0]:
            return
        self._items.append((stamp, snapshot))
        horizon = self.lookback + self.tolerance
        while self._items and (stamp - self._items[0][0]).total_seconds() > horizon:
            self._items.popleft()

    def previous_for(self, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        """Latest stored snapshot at least ``lookback`` seconds older than ``snapshot``."""
        stamp = _ts(snapshot.get("timestamp"))
        if stamp is None:
            return None
        chosen = None
        for item_ts, item in self._items:
            age = (stamp - item_ts).total_seconds()
            if age < self.lookback:
                break
            if age <= self.lookback + self.tolerance:
                chosen = item
        return chosen

    def latest(self) -> dict[str, Any] | None:
        return self._items[-1][1] if self._items else None

    def __len__(self) -> int:
        return len(self._items)
