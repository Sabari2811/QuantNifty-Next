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
from zoneinfo import ZoneInfo

DEFAULT_LOOKBACK_SECONDS = float(os.getenv("CONFIRMATION_LOOKBACK_SECONDS", "60"))
# Second, longer window for the slow-break confirmation (0 disables it).
SLOW_BREAK_SECONDS = float(os.getenv("QUANTNIFTY_SLOW_BREAK_SECONDS", "300"))
# Coarse recordings: accept the immediately previous snapshot up to this age.
MAX_GAP_SECONDS = 15 * 60
IST = ZoneInfo("Asia/Kolkata")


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
        horizon = max(self.lookback + self.tolerance, MAX_GAP_SECONDS)
        while self._items and (stamp - self._items[0][0]).total_seconds() > horizon:
            self._items.popleft()

    def previous_for(self, snapshot: dict[str, Any], lookback: float | None = None) -> dict[str, Any] | None:
        """Snapshot to confirm against: the latest one at least ``lookback`` seconds old.

        Accepted when its age is within ``lookback + tolerance``. For coarser
        recordings (e.g. 5-minute bars) the immediately preceding snapshot is
        accepted when it is older than the lookback, as long as it is from the
        same IST day and not older than ``MAX_GAP_SECONDS``.
        """
        stamp = _ts(snapshot.get("timestamp"))
        if stamp is None:
            return None
        wanted = self.lookback if lookback is None else max(1.0, float(lookback))
        tolerance = self.tolerance if lookback is None else max(60.0, wanted)
        chosen: tuple[datetime, dict[str, Any]] | None = None
        newest_before: tuple[datetime, dict[str, Any]] | None = None
        for item_ts, item in self._items:
            age = (stamp - item_ts).total_seconds()
            if age <= 0:
                break
            newest_before = (item_ts, item)
            if age >= wanted:
                chosen = (item_ts, item)
        if chosen is None:
            return None
        age = (stamp - chosen[0]).total_seconds()
        if age <= wanted + tolerance:
            return chosen[1]
        same_day = chosen[0].astimezone(IST).date() == stamp.astimezone(IST).date()
        if newest_before is not None and chosen[1] is newest_before[1] and same_day and age <= MAX_GAP_SECONDS:
            return chosen[1]
        return None

    def slow_previous_for(self, snapshot: dict[str, Any], seconds: float = SLOW_BREAK_SECONDS) -> dict[str, Any] | None:
        """Snapshot for the slow-break window, or None when disabled or not old enough."""
        if seconds <= 0 or seconds <= self.lookback:
            return None
        return self.previous_for(snapshot, seconds)

    def writer_previous_for(self, snapshot: dict[str, Any], seconds: float | None = None) -> dict[str, Any] | None:
        """Reference snapshot for the writers-leaving check (OI change at a broken level)."""
        from quantnifty.trade_confirmation_engine import WRITER_CHECK_SECONDS

        wanted = WRITER_CHECK_SECONDS if seconds is None else float(seconds)
        if wanted <= 0:
            return None
        return self.previous_for(snapshot, wanted)

    def window(self, snapshot: dict[str, Any], seconds: float) -> list[dict[str, Any]]:
        """Earlier snapshots no older than ``seconds`` (oldest first), for the bounce/rejection check."""
        stamp = _ts(snapshot.get("timestamp"))
        if stamp is None or seconds <= 0:
            return []
        return [item for item_ts, item in self._items if 0 < (stamp - item_ts).total_seconds() <= seconds]

    def latest(self) -> dict[str, Any] | None:
        return self._items[-1][1] if self._items else None

    def __len__(self) -> int:
        return len(self._items)


DEFAULT_STALE_SECONDS = float(os.getenv("QUANTNIFTY_STALE_FEED_SECONDS", "120"))


def _fingerprint(snapshot: dict[str, Any]) -> tuple:
    rows = snapshot.get("option_chain") if isinstance(snapshot.get("option_chain"), list) else []
    legs = tuple(sorted((str(r.get("security_id") or f"{r.get('strike')}{r.get('side')}"), r.get("last_price"), r.get("oi"), r.get("volume")) for r in rows if isinstance(r, dict)))
    return (snapshot.get("spot"), legs)


class StaleFeedDetector:
    """Flag a provider feed that keeps returning the identical chain.

    The provider gives no exchange timestamp, so a frozen feed (holiday,
    outage, cached response) would otherwise look like a calm live market.
    When spot and every leg's price, OI and volume stay identical for
    ``stale_seconds`` the snapshot is marked ``provider_stale`` and input
    validation fails closed for new LIVE entries.
    """

    def __init__(self, stale_seconds: float = DEFAULT_STALE_SECONDS) -> None:
        self.stale_seconds = max(1.0, float(stale_seconds))
        self._fingerprint: tuple | None = None
        self._since: datetime | None = None

    def mark(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        stamp = _ts(snapshot.get("timestamp"))
        fingerprint = _fingerprint(snapshot)
        if stamp is None:
            return snapshot
        if fingerprint != self._fingerprint or self._since is None or stamp < self._since:
            self._fingerprint, self._since = fingerprint, stamp
        unchanged = (stamp - self._since).total_seconds()
        snapshot["provider_unchanged_seconds"] = round(unchanged, 1)
        snapshot["provider_stale"] = unchanged >= self.stale_seconds
        return snapshot
