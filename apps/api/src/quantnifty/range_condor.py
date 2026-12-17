"""Expiry-day iron condor: a hedged paper trade for range days.

Research (17-Dec-2026, real 1-minute prices of the Dec 22 weekly options on 14
sessions): with 5-19 days to expiry an intraday condor earned about Rs 0 before
costs, because option decay mostly happens overnight, and 4 legs cost about
Rs 350-400 per round trip. On expiry day decay during the session is fast, so
this book only trades then. It is an experiment to record evidence, paper only.

Rules (all on the current snapshot and earlier ones; no look-ahead):
  * only on the option expiry day, between CONDOR_START and CONDOR_LAST_ENTRY IST;
  * the first hour (09:15 to CONDOR_START) moved at most CONDOR_MAX_OPEN_RANGE points;
  * short call at the higher of (spot + CONDOR_MIN_DISTANCE) and the CE wall above
    spot, short put at the lower of (spot - CONDOR_MIN_DISTANCE) and the PE wall
    below spot, both on 50-point strikes, wings CONDOR_WING points further out;
  * sell at the bid, buy at the ask (1 lot each leg);
  * exit at CONDOR_TAKE_PROFIT of the credit, when the loss reaches
    CONDOR_STOP_LOSS x the credit, when spot is CONDOR_BREAK_POINTS beyond a
    short strike, or at 15:15.
The most it can lose is (wing - credit) x lot, because the wings are bought.
It runs beside the directional trade and is recorded under its own kind
(``range_outcomes``), so it never touches the directional caps or locks.
"""
from __future__ import annotations

import math
import os
from datetime import datetime, time as dtime
from typing import Any
from zoneinfo import ZoneInfo

from quantnifty.learning_store import load_events, record_range_outcome, trading_day
from quantnifty.live_paper_manager import DEFAULT_NIFTY_LOT_SIZE

IST = ZoneInfo("Asia/Kolkata")
STRATEGY = "expiry_iron_condor"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_time(name: str, default: str) -> dtime:
    for raw in (os.getenv(name, default), default):
        try:
            hour, minute = str(raw).split(":", 1)
            return dtime(int(hour), int(minute))
        except (ValueError, TypeError):
            continue
    return dtime(10, 15)


# QUANTNIFTY_CONDOR_ENABLED=0 switches the book off. QUANTNIFTY_CONDOR_EXPIRY_ONLY=0
# lets it trade every day (the tests said that loses after costs at 5+ days to expiry).
CONDOR_ENABLED = os.getenv("QUANTNIFTY_CONDOR_ENABLED", "1").strip() not in {"0", "false", "False", "no"}
CONDOR_EXPIRY_ONLY = os.getenv("QUANTNIFTY_CONDOR_EXPIRY_ONLY", "1").strip() not in {"0", "false", "False", "no"}
CONDOR_START = _env_time("QUANTNIFTY_CONDOR_START", "10:15")
CONDOR_LAST_ENTRY = _env_time("QUANTNIFTY_CONDOR_LAST_ENTRY", "14:00")
CONDOR_EXIT = _env_time("QUANTNIFTY_CONDOR_EXIT", "15:15")
CONDOR_MAX_OPEN_RANGE = _env_float("QUANTNIFTY_CONDOR_MAX_OPEN_RANGE", 150.0)
CONDOR_MIN_DISTANCE = _env_float("QUANTNIFTY_CONDOR_MIN_DISTANCE", 100.0)
CONDOR_WING = _env_float("QUANTNIFTY_CONDOR_WING", 100.0)
CONDOR_TAKE_PROFIT = _env_float("QUANTNIFTY_CONDOR_TAKE_PROFIT", 0.5)
CONDOR_STOP_LOSS = _env_float("QUANTNIFTY_CONDOR_STOP_LOSS", 1.0)
CONDOR_BREAK_POINTS = _env_float("QUANTNIFTY_CONDOR_BREAK_POINTS", 20.0)
CONDOR_MAX_PER_DAY = int(_env_float("QUANTNIFTY_CONDOR_MAX_PER_DAY", 1))
# Same cost model as the paper replay: 5 bps slippage + Rs 40 per leg per side.
CONDOR_FIXED_COST = _env_float("QUANTNIFTY_CONDOR_FIXED_COST", 40.0)
CONDOR_SLIPPAGE_BPS = _env_float("QUANTNIFTY_CONDOR_SLIPPAGE_BPS", 5.0)


def _f(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _ist(value: Any) -> datetime | None:
    try:
        raw = str(value or "").strip()
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None
    except ValueError:
        return None
    if stamp is None:
        return None
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=IST)).astimezone(IST)


def _row(snapshot: dict[str, Any], strike: float, side: str) -> dict[str, Any] | None:
    for row in snapshot.get("option_chain") or []:
        if isinstance(row, dict) and str(row.get("side") or row.get("option_type") or "").upper() == side and abs(_f(row.get("strike")) - strike) < 0.001:
            return row
    return None


def _fill(row: dict[str, Any] | None, action: str) -> float:
    if not row:
        return 0.0
    bid, ask, last = _f(row.get("bid")), _f(row.get("ask")), _f(row.get("last_price"))
    if action == "BUY":
        return ask if ask > 0 else last
    return bid if bid > 0 else last


def _leg_cost(price: float, quantity: int) -> float:
    return price * quantity * CONDOR_SLIPPAGE_BPS / 10000.0 + CONDOR_FIXED_COST


def condor_strikes(spot: float, support: Any = None, resistance: Any = None) -> list[tuple[float, str, int]]:
    """Legs as (strike, side, +1 bought / -1 sold)."""
    short_call = math.ceil((spot + CONDOR_MIN_DISTANCE) / 50.0) * 50.0
    short_put = math.floor((spot - CONDOR_MIN_DISTANCE) / 50.0) * 50.0
    wall_call, wall_put = _f(resistance), _f(support)
    if wall_call > short_call:
        short_call = math.ceil(wall_call / 50.0) * 50.0
    if 0 < wall_put < short_put:
        short_put = math.floor(wall_put / 50.0) * 50.0
    return [(short_call, "CE", -1), (short_call + CONDOR_WING, "CE", 1), (short_put, "PE", -1), (short_put - CONDOR_WING, "PE", 1)]


class RangeCondorBook:
    """One hedged condor at a time, at most CONDOR_MAX_PER_DAY per day."""

    def __init__(self) -> None:
        self.day: str | None = None
        self.open_high = 0.0
        self.open_low = 0.0
        self.trades_today = 0
        self.active: dict[str, Any] | None = None
        self.last: dict[str, Any] = {"status": "IDLE"}
        self._recover()

    def _recover(self) -> None:
        latest: dict[str, dict[str, Any]] = {}
        for event in load_events("range_outcomes"):
            trade = event.get("trade") if isinstance(event, dict) else None
            if not isinstance(trade, dict) or not trade.get("trade_id"):
                continue
            latest[str(trade["trade_id"])] = trade
        open_trades = [t for t in latest.values() if t.get("lifecycle") == "OPEN"]
        if open_trades:
            self.active = max(open_trades, key=lambda t: str(t.get("entry_timestamp") or ""))

    def _new_day(self, day: str) -> None:
        self.day = day
        self.open_high = 0.0
        self.open_low = 0.0
        closed = {str(e.get("trade", {}).get("trade_id")) for e in load_events("range_outcomes", day) if isinstance(e.get("trade"), dict)}
        self.trades_today = len([c for c in closed if c and c != "None"])

    def _mark(self, snapshot: dict[str, Any]) -> tuple[float, float, list[float]] | None:
        trade = self.active or {}
        close_value = 0.0
        prices: list[float] = []
        for leg in trade.get("legs") or []:
            row = _row(snapshot, _f(leg.get("strike")), str(leg.get("side")))
            # Closing: buy back what was sold (ask), sell what was bought (bid).
            price = _fill(row, "BUY" if int(leg.get("qty_sign") or 0) < 0 else "SELL")
            if price <= 0:
                return None
            prices.append(price)
            close_value += -price if int(leg.get("qty_sign") or 0) < 0 else price
        credit = _f(trade.get("credit"))
        return (credit + close_value) * int(trade.get("quantity") or DEFAULT_NIFTY_LOT_SIZE), close_value, prices

    def process(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        if not CONDOR_ENABLED:
            self.last = {"status": "DISABLED", "strategy": STRATEGY}
            return self.last
        stamp = _ist(snapshot.get("timestamp"))
        spot = _f(snapshot.get("spot"))
        if stamp is None or spot <= 0:
            return self.last
        day = stamp.date().isoformat()
        if day != self.day:
            self._new_day(day)
        now = stamp.time()
        if now < CONDOR_START:
            self.open_high = max(self.open_high, spot)
            self.open_low = min(self.open_low, spot) if self.open_low > 0 else spot
        if self.active is not None:
            self.last = self._manage(snapshot, stamp, spot)
            return self.last
        self.last = self._try_open(snapshot, stamp, spot)
        return self.last

    def _manage(self, snapshot: dict[str, Any], stamp: datetime, spot: float) -> dict[str, Any]:
        trade = self.active or {}
        mark = self._mark(snapshot)
        if mark is None:
            return {"status": "OPEN", "strategy": STRATEGY, "trade": trade, "note": "QUOTE_MISSING_FOR_A_LEG"}
        pnl, _, prices = mark
        credit_value = _f(trade.get("credit")) * int(trade.get("quantity") or DEFAULT_NIFTY_LOT_SIZE)
        short_call, short_put = _f(trade.get("short_call")), _f(trade.get("short_put"))
        reason = None
        same_day = trading_day(str(trade.get("entry_timestamp"))) == stamp.date().isoformat()
        if not same_day:
            reason = "OVERNIGHT_GUARD"
        elif credit_value > 0 and pnl >= CONDOR_TAKE_PROFIT * credit_value:
            reason = "CONDOR_TAKE_PROFIT"
        elif credit_value > 0 and pnl <= -CONDOR_STOP_LOSS * credit_value:
            reason = "CONDOR_STOP_LOSS"
        elif spot >= short_call + CONDOR_BREAK_POINTS:
            reason = "RANGE_BREAK_UP"
        elif spot <= short_put - CONDOR_BREAK_POINTS:
            reason = "RANGE_BREAK_DOWN"
        elif stamp.time() >= CONDOR_EXIT:
            reason = "SESSION_CLOSE"
        view = {**trade, "mark_timestamp": str(snapshot.get("timestamp")), "current_spot": spot, "unrealized_pnl": round(pnl, 2)}
        if reason is None:
            return {"status": "OPEN", "strategy": STRATEGY, "trade": view}
        quantity = int(trade.get("quantity") or DEFAULT_NIFTY_LOT_SIZE)
        costs = sum(_leg_cost(p, quantity) for p in trade.get("entry_prices") or []) + sum(_leg_cost(p, quantity) for p in prices)
        closed = {**view, "lifecycle": "CLOSED", "exit_timestamp": str(snapshot.get("timestamp")), "exit_spot": spot, "exit_prices": prices, "exit_reason": reason,
                  "gross_pnl": round(pnl, 2), "costs": round(costs, 2), "net_pnl": round(pnl - costs, 2)}
        closed.pop("unrealized_pnl", None)
        record_range_outcome(closed)
        self.active = None
        return {"status": "CLOSED", "strategy": STRATEGY, "trade": closed}

    def _try_open(self, snapshot: dict[str, Any], stamp: datetime, spot: float) -> dict[str, Any]:
        day = stamp.date().isoformat()
        expiry = str(snapshot.get("expiry") or "")[:10]
        gates = {
            "expiry_day": (expiry == day) or not CONDOR_EXPIRY_ONLY,
            "entry_window": CONDOR_START <= stamp.time() <= CONDOR_LAST_ENTRY,
            "first_hour_seen": self.open_high > 0 and self.open_low > 0,
            "quiet_first_hour": self.open_high > 0 and (self.open_high - self.open_low) <= CONDOR_MAX_OPEN_RANGE,
            "daily_limit": CONDOR_MAX_PER_DAY <= 0 or self.trades_today < CONDOR_MAX_PER_DAY,
        }
        result: dict[str, Any] = {"status": "WAITING", "strategy": STRATEGY, "gates": gates, "first_hour_range": round(self.open_high - self.open_low, 2) if self.open_high else None}
        if not all(gates.values()):
            result["reasons"] = [k.upper() for k, ok in gates.items() if not ok]
            return result
        legs = condor_strikes(spot, snapshot.get("support"), snapshot.get("resistance"))
        prices: list[float] = []
        credit = 0.0
        for strike, side, sign in legs:
            price = _fill(_row(snapshot, strike, side), "SELL" if sign < 0 else "BUY")
            if price <= 0:
                return {**result, "status": "WAITING", "reasons": [f"NO_QUOTE_{int(strike)}{side}"]}
            prices.append(price)
            credit += price if sign < 0 else -price
        if credit <= 0:
            return {**result, "status": "WAITING", "reasons": ["NO_NET_CREDIT"]}
        quantity = DEFAULT_NIFTY_LOT_SIZE
        self.trades_today += 1
        trade = {
            "trade_id": f"condor-{stamp.strftime('%Y%m%d-%H%M%S')}", "strategy": STRATEGY, "lifecycle": "OPEN", "day": day,
            "entry_timestamp": str(snapshot.get("timestamp")), "entry_spot": spot, "expiry": expiry, "quantity": quantity,
            "legs": [{"strike": k, "side": s, "qty_sign": q, "action": "SELL" if q < 0 else "BUY"} for k, s, q in legs],
            "entry_prices": prices, "credit": round(credit, 2), "short_call": legs[0][0], "short_put": legs[2][0],
            "max_loss": round((CONDOR_WING - credit) * quantity, 2), "max_profit": round(credit * quantity, 2),
            "first_hour_range": round(self.open_high - self.open_low, 2), "orders_placed": 0,
        }
        record_range_outcome(trade)
        self.active = trade
        return {"status": "OPENED", "strategy": STRATEGY, "trade": trade}


__all__ = ["RangeCondorBook", "condor_strikes", "STRATEGY"]
