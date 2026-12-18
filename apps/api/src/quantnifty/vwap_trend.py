"""Trend-day entry: buy the pullback to the NIFTY futures VWAP.

The break and bounce entries read the option chain. On a slow grind (17-Dec-2026:
+145 points while OI flow kept reading bearish) neither fires. This entry uses
price only, so it can trade with the move even when the OI bias disagrees.

Rule (bullish; bearish mirrors it), evaluated on completed 1-minute futures bars:
  1. the last VWAP_TREND_BARS bars all closed above the day's VWAP;
  2. VWAP rose at least VWAP_SLOPE_MIN points over those bars;
  3. the signal bar dipped to within VWAP_TOUCH_POINTS of VWAP and closed green
     above it (a pullback that held);
  4. between VWAP_START and VWAP_LAST_ENTRY (IST).
The trade risks VWAP_STOP_POINTS Nifty points and targets VWAP_TARGET_RR x that,
or the session close.

Research (54 sessions of 1-minute futures, Sep 30 - Dec 17 2026, delta-0.5 option
proxy with costs): 75-point stop and 3x target gave 24 trades, 33% winners,
about +Rs 5,000 net. Stops of 20-30 points lost money. A time-average of spot
instead of the volume-weighted price was not robust, so this needs futures volume.

Only bars completed before the current snapshot are used (no look-ahead).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
STRATEGY = "vwap_trend"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_time(name: str, default: str) -> dtime:
    raw = os.getenv(name, default)
    try:
        hour, minute = raw.split(":", 1)
        return dtime(int(hour), int(minute))
    except (ValueError, TypeError):
        hour, minute = default.split(":", 1)
        return dtime(int(hour), int(minute))


# QUANTNIFTY_VWAP_TREND_BARS=0 disables the entry.
VWAP_TREND_BARS = int(_env_float("QUANTNIFTY_VWAP_TREND_BARS", 30))
VWAP_SLOPE_MIN = _env_float("QUANTNIFTY_VWAP_SLOPE_MIN", 5.0)
VWAP_TOUCH_POINTS = _env_float("QUANTNIFTY_VWAP_TOUCH_POINTS", 10.0)
VWAP_STOP_POINTS = _env_float("QUANTNIFTY_VWAP_STOP_POINTS", 75.0)
VWAP_TARGET_RR = _env_float("QUANTNIFTY_VWAP_TARGET_RR", 3.0)
VWAP_START = _env_time("QUANTNIFTY_VWAP_START", "09:45")
VWAP_LAST_ENTRY = _env_time("QUANTNIFTY_VWAP_LAST_ENTRY", "14:45")
# Trend continuation (18-Dec-2026): on a slow grind the futures never pull back to
# VWAP, so the pullback entry above never fires. Instead buy a fresh breakout of the
# last TREND_BREAKOUT_BARS minutes' high after a pullback of at least
# TREND_BREAKOUT_MIN_PULLBACK points that held above a rising VWAP (a higher low).
# QUANTNIFTY_TREND_BREAKOUT=0 disables it.
TREND_BREAKOUT_ENABLED = os.getenv("QUANTNIFTY_TREND_BREAKOUT", "1").strip() not in {"0", "false", "no", "off"}
TREND_BREAKOUT_SLOPE_BARS = int(_env_float("QUANTNIFTY_TREND_BREAKOUT_SLOPE_BARS", 60))
TREND_BREAKOUT_MIN_PULLBACK = _env_float("QUANTNIFTY_TREND_BREAKOUT_MIN_PULLBACK", 15.0)
TREND_BREAKOUT_MIN_STOP = _env_float("QUANTNIFTY_TREND_BREAKOUT_MIN_STOP", 30.0)
TREND_BREAKOUT_MAX_STOP = _env_float("QUANTNIFTY_TREND_BREAKOUT_MAX_STOP", 75.0)
TREND_BREAKOUT_RR = _env_float("QUANTNIFTY_TREND_BREAKOUT_RR", 2.0)
TREND_LAST_ENTRY = _env_time("QUANTNIFTY_TREND_LAST_ENTRY", "15:10")
# Futures contract to read (e.g. NFO_58875). Empty = resolve the nearest NIFTY future.
FUTURES_SCRIP = os.getenv("QUANTNIFTY_FUTURES_SCRIP", "").strip()


def _f(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=IST)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), IST)
    try:
        raw = str(value or "").strip()
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None
    except ValueError:
        return None
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed


@dataclass
class Bar:
    minute: datetime  # bar start, IST
    open: float
    close: float
    volume: float
    vwap: float = 0.0  # day VWAP after this bar

    @property
    def high(self) -> float:
        return max(self.open, self.close)

    @property
    def low(self) -> float:
        return min(self.open, self.close)


@dataclass
class FuturesVWAP:
    """Day VWAP and 1-minute bars of the NIFTY future.

    Fed either with ticks (last price + cumulative day volume, as the INDstocks
    quote returns them) or with historical 1-minute candles. High/low use the
    bar's open/close because provider 1-minute wicks carry 80-100 point prints.
    """

    day: str | None = None
    bars: list[Bar] = field(default_factory=list)
    _pv: float = 0.0
    _vol: float = 0.0
    _last_cum: float | None = None
    _open_bar: Bar | None = None
    _open_pv: float = 0.0
    _open_vol: float = 0.0

    def _reset(self, day: str) -> None:
        self.day = day; self.bars = []; self._pv = 0.0; self._vol = 0.0; self._last_cum = None
        self._open_bar = None; self._open_pv = 0.0; self._open_vol = 0.0

    def _close_open_bar(self) -> None:
        bar = self._open_bar
        if bar is None:
            return
        self._pv += self._open_pv; self._vol += self._open_vol
        bar.vwap = self._pv / self._vol if self._vol > 0 else bar.close
        self.bars.append(bar)
        self._open_bar = None; self._open_pv = 0.0; self._open_vol = 0.0

    def add_candle(self, start: Any, open_: float, close: float, volume: float) -> None:
        """A completed historical 1-minute candle (start time)."""
        stamp = _ts(start)
        if stamp is None or close <= 0:
            return
        stamp = stamp.astimezone(IST).replace(second=0, microsecond=0)
        day = stamp.date().isoformat()
        if day != self.day:
            self._reset(day)
        if self.bars and stamp <= self.bars[-1].minute:
            return
        self._close_open_bar()
        typical = (max(open_, close) + min(open_, close) + close) / 3.0
        vol = max(0.0, float(volume or 0))
        self._pv += typical * vol; self._vol += vol
        self.bars.append(Bar(stamp, float(open_), float(close), vol, self._pv / self._vol if self._vol > 0 else float(close)))

    def add_tick(self, timestamp: Any, price: float, cumulative_volume: float | None) -> None:
        """A live quote. Volume between ticks is weighted at the tick's price."""
        stamp = _ts(timestamp)
        price = _f(price)
        if stamp is None or price <= 0:
            return
        stamp = stamp.astimezone(IST)
        day = stamp.date().isoformat()
        if day != self.day:
            self._reset(day)
        minute = stamp.replace(second=0, microsecond=0)
        if self.bars and minute <= self.bars[-1].minute:
            # Already covered by a seeded candle; only track cumulative volume.
            if cumulative_volume is not None:
                self._last_cum = _f(cumulative_volume)
            return
        if self._open_bar is not None and minute > self._open_bar.minute:
            self._close_open_bar()
        delta = 0.0
        if cumulative_volume is not None:
            cum = _f(cumulative_volume)
            if self._last_cum is not None and cum >= self._last_cum:
                delta = cum - self._last_cum
            self._last_cum = cum
        if self._open_bar is None:
            self._open_bar = Bar(minute, price, price, 0.0)
        self._open_bar.close = price
        self._open_bar.volume += delta
        self._open_pv += price * delta; self._open_vol += delta

    def completed_before(self, timestamp: Any) -> list[Bar]:
        """Bars that finished before ``timestamp`` (start + 1 minute <= timestamp)."""
        stamp = _ts(timestamp)
        if stamp is None:
            return []
        stamp = stamp.astimezone(IST)
        out = [b for b in self.bars if (b.minute.timestamp() + 60) <= stamp.timestamp()]
        if self._open_bar is not None and self._open_bar.minute.timestamp() + 60 <= stamp.timestamp():
            # The open bar has ended but no later tick closed it yet.
            vol = self._vol + self._open_vol
            pv = self._pv + self._open_pv
            bar = Bar(self._open_bar.minute, self._open_bar.open, self._open_bar.close, self._open_bar.volume, pv / vol if vol > 0 else self._open_bar.close)
            out.append(bar)
        return out

    @property
    def vwap(self) -> float | None:
        vol = self._vol + self._open_vol
        return (self._pv + self._open_pv) / vol if vol > 0 else None


def _trend_breakout(bars: list[Bar], above: bool, below: bool) -> tuple[str, float] | None:
    """Fresh breakout of the trend window after a held pullback: (direction, stop points)."""
    if not TREND_BREAKOUT_ENABLED or len(bars) < max(VWAP_TREND_BARS, TREND_BREAKOUT_SLOPE_BARS) + 1:
        return None
    signal = bars[-1]
    window = bars[-VWAP_TREND_BARS - 1:-1]
    slope = signal.vwap - bars[-TREND_BREAKOUT_SLOPE_BARS - 1].vwap
    if above and slope >= VWAP_SLOPE_MIN:
        highs = [b.high for b in window]
        top = max(highs)
        held_low = min(b.low for b in window[highs.index(top):])
        if signal.close > top and signal.close > signal.open and top - held_low >= TREND_BREAKOUT_MIN_PULLBACK:
            return "BULLISH", min(TREND_BREAKOUT_MAX_STOP, max(TREND_BREAKOUT_MIN_STOP, signal.close - held_low + 5.0))
    if below and -slope >= VWAP_SLOPE_MIN:
        lows = [b.low for b in window]
        bottom = min(lows)
        held_high = max(b.high for b in window[lows.index(bottom):])
        if signal.close < bottom and signal.close < signal.open and held_high - bottom >= TREND_BREAKOUT_MIN_PULLBACK:
            return "BEARISH", min(TREND_BREAKOUT_MAX_STOP, max(TREND_BREAKOUT_MIN_STOP, held_high - signal.close + 5.0))
    return None


def vwap_trend(bars: list[Bar], timestamp: Any, spot: float | None = None) -> dict[str, Any]:
    """Verdict for the pullback entry on the latest completed bar.

    The verdict holds only for snapshots inside the minute after the signal bar,
    so a signal is never acted on late.
    """
    base: dict[str, Any] = {"strategy": STRATEGY, "method": "FUTURES_VWAP_PULLBACK", "take_trade": False, "direction": "NEUTRAL"}
    if VWAP_TREND_BARS <= 0:
        return {**base, "status": "DISABLED", "reasons": ["VWAP_TREND_DISABLED"]}
    stamp = _ts(timestamp)
    if stamp is None:
        return {**base, "status": "NO_DATA", "reasons": ["NO_TIMESTAMP"]}
    stamp = stamp.astimezone(IST)
    if len(bars) < VWAP_TREND_BARS + 1:
        return {**base, "status": "WARMING_UP", "reasons": ["NOT_ENOUGH_BARS"], "bars": len(bars)}
    signal = bars[-1]
    trend = bars[-VWAP_TREND_BARS - 1:-1]
    age = stamp.timestamp() - (signal.minute.timestamp() + 60)
    fresh = 0 <= age < 60
    in_window = VWAP_START <= signal.minute.time() <= VWAP_LAST_ENTRY
    # Consecutive bars, no gap (a restart without a seed cannot fake a trend).
    contiguous = (signal.minute.timestamp() - trend[0].minute.timestamp()) <= (VWAP_TREND_BARS + 2) * 60
    slope = signal.vwap - trend[0].vwap
    above = all(b.close > b.vwap for b in trend)
    below = all(b.close < b.vwap for b in trend)
    bull = above and slope >= VWAP_SLOPE_MIN and signal.low <= signal.vwap + VWAP_TOUCH_POINTS and signal.close > signal.vwap and signal.close > signal.open
    bear = below and -slope >= VWAP_SLOPE_MIN and signal.high >= signal.vwap - VWAP_TOUCH_POINTS and signal.close < signal.vwap and signal.close < signal.open
    direction = "BULLISH" if bull else "BEARISH" if bear else "NEUTRAL"
    method = base["method"]
    stop_points = VWAP_STOP_POINTS
    target_points = VWAP_STOP_POINTS * VWAP_TARGET_RR
    if direction == "NEUTRAL":
        breakout = _trend_breakout(bars, above, below)
        if breakout is not None:
            direction, stop_points = breakout
            target_points = stop_points * TREND_BREAKOUT_RR
            method = "FUTURES_VWAP_TREND_BREAKOUT"
            in_window = VWAP_START <= signal.minute.time() <= TREND_LAST_ENTRY
    gates = {"fresh_signal_bar": fresh, "entry_window": in_window, "contiguous_bars": contiguous, "trend_and_pullback": direction != "NEUTRAL"}
    reasons = [name.upper() for name, ok in gates.items() if not ok]
    take = not reasons
    trend_side = "ABOVE" if above else "BELOW" if below else "MIXED"
    result = {
        **base,
        "method": method,
        "take_trade": take,
        "status": "TAKE_TRADE" if take else "NONE",
        "direction": direction,
        "gates": gates,
        "reasons": reasons,
        "signal_bar": signal.minute.isoformat(),
        "futures_close": round(signal.close, 2),
        "vwap": round(signal.vwap, 2),
        "vwap_slope": round(slope, 2),
        "trend_side": trend_side,
        "stop_points": round(stop_points, 2),
        "target_points": round(target_points, 2),
        "confidence": 65.0 if take else 0.0,
    }
    if spot:
        result["spot"] = round(float(spot), 2)
    return result


def vwap_trend_signal(signal: dict[str, Any], verdict: dict[str, Any]) -> dict[str, Any]:
    """Signal for a VWAP trend entry. The broad (OI-led) direction is kept as raw_direction."""
    out = dict(signal)
    raw_direction = str(signal.get("direction") or "NEUTRAL").upper()
    direction = str(verdict.get("direction") or "NEUTRAL").upper()
    out["direction"] = direction
    out["confidence"] = round(_f(verdict.get("confidence")), 1)
    adaptive = dict(signal.get("adaptive") or {})
    adaptive.update({
        "selected_strategy": STRATEGY,
        "preferred_direction": direction,
        "reason": f"futures held {'above' if direction == 'BULLISH' else 'below'} a {'rising' if direction == 'BULLISH' else 'falling'} VWAP for {VWAP_TREND_BARS} min and the pullback held; price overrides the OI bias ({raw_direction})",
        "raw_direction": raw_direction,
    })
    out["adaptive"] = adaptive
    out["vwap_trend"] = {**verdict, "raw_direction": raw_direction}
    return out


def tracker_from_candles(candles: Iterable[dict[str, Any]]) -> FuturesVWAP:
    """Build a tracker from INDstocks historical candles ({ts (s), o, c, v})."""
    tracker = FuturesVWAP()
    for candle in sorted((c for c in candles if isinstance(c, dict)), key=lambda c: _f(c.get("ts"))):
        tracker.add_candle(_f(candle.get("ts")), _f(candle.get("o")), _f(candle.get("c")), _f(candle.get("v")))
    return tracker


__all__ = ["Bar", "FuturesVWAP", "vwap_trend", "vwap_trend_signal", "tracker_from_candles", "STRATEGY", "FUTURES_SCRIP"]
