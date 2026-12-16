"""Reliable "OI change" for the option chain.

The INDstocks option chain's ``previous_oi`` is not yesterday's closing OI.
Verified on 15 and 16 Dec 2026 (after hours and at 09:36 IST): it trails
``oi`` by a few dozen contracts on every strike, i.e. it is the OI from a
moment ago. 26000 CE closed 15 Dec at 6.47M OI and stood at 8.06M on
16 Dec morning while ``oi - previous_oi`` was 25. Every consumer that reads
``oi - previous_oi`` as the day's OI change (PCR flow, OI-flow bias, dealer
alignment, buildup labels, research scoring) was therefore reading tick noise.

This module rebases ``previous_oi`` on the first snapshot of the trading
session, so ``oi - previous_oi`` becomes "OI change since the session
opened". The provider's value is kept as ``provider_previous_oi``.
"""
from __future__ import annotations

from typing import Any, Iterable

BASELINE_SOURCE = "SESSION_OPEN"


def _key(row: dict[str, Any]) -> tuple[float, str, str]:
    side = str(row.get("side") or row.get("option_type") or "").upper()
    return float(row.get("strike") or 0), side, str(row.get("expiry") or "")


def rebase_rows(rows: Iterable[dict[str, Any]], baseline: dict[tuple[float, str, str], float]) -> list[dict[str, Any]]:
    """Copy rows with previous_oi replaced by the session-open OI of the same contract.

    A contract missing from the baseline (a strike that entered the window
    later) gets previous_oi = oi, i.e. no change, rather than a fake one.
    """
    out = []
    for row in rows:
        new = dict(row)
        if "provider_previous_oi" not in new:
            new["provider_previous_oi"] = row.get("previous_oi")
        new["previous_oi"] = baseline.get(_key(row), float(row.get("oi") or 0))
        out.append(new)
    return out


class SessionOIBaseline:
    """Per trading day, the OI of each contract in the first snapshot seen."""

    def __init__(self) -> None:
        self.day: str | None = None
        self.timestamp: str | None = None
        self.oi: dict[tuple[float, str, str], float] = {}

    def seed(self, day: str, rows: Iterable[dict[str, Any]], timestamp: str | None = None) -> None:
        self.day, self.timestamp = day, timestamp
        self.oi = {_key(r): float(r.get("oi") or 0) for r in rows}

    def apply(self, day: str, rows: list[dict[str, Any]], timestamp: str | None = None) -> list[dict[str, Any]]:
        if self.day != day:
            self.seed(day, rows, timestamp)
        else:
            # Strikes that scrolled into the window after the open start from their first sighting.
            for r in rows:
                self.oi.setdefault(_key(r), float(r.get("oi") or 0))
        return rebase_rows(rows, self.oi)

    def describe(self) -> dict[str, Any]:
        return {"source": BASELINE_SOURCE, "day": self.day, "timestamp": self.timestamp, "contracts": len(self.oi)}
