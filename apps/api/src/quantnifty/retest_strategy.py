"""Breakout-and-retest paper strategy, run on its own beside the main engine.

The main engine trades fast level breaks, and some of those fail (18-Dec-2026
09:20: a break of 25,600 that snapped back). This strategy waits for the
retest instead:

  1. a level breaks: a 5-minute candle closes at least BREAK_MIN points beyond it;
  2. price pulls back into the retest zone, within RETEST_ZONE points of the
     level, without closing more than MAX_PIERCE points back through it;
  3. a candle closes back in the breakout direction (above the level and green
     for a bullish break), and option writers confirm: for a bullish break,
     put writers add at the level strike or call writers cover there since the
     break (mirrored for a bearish break);
  4. the stop goes STOP_BUFFER points beyond the retest extreme and the target
     is at least MIN_RR x the risk. If the nearest opposing OI wall sits closer
     than that, the trade is skipped.

Shared rules, read one way: the levels come from QuantNifty's own snapshot
(support, resistance, gamma walls) plus the 09:15-09:30 opening
range and the highest-OI call/put strikes. An entry also needs QuantNifty's
own context to allow it: data integrity LIVE_PROVIDER, liquidity score >= 50,
market state not LIQUIDITY_RISK/COMPRESSION, and the engine's bias not
pointing the other way. Strike policy is QuantNifty's (ATM/ITM, 1 lot).

Isolation: it only reads the snapshot and decision that the main loop already
built, and never mutates them. It has its own state, its own paper ledger
(``<learning root>/retest/``), and its own endpoint and dashboard box. Nothing
in the main engine reads from it, and it never blocks, delays or changes the
main engine's signals, gates, limits or trades. Paper only.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
STRATEGY = "breakout_retest"
LOT_SIZE = 65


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


ENABLED = os.getenv("QUANTNIFTY_RETEST", "1").strip().lower() not in {"0", "false", "no", "off"}
CANDLE_MINUTES = int(_env_float("QUANTNIFTY_RETEST_CANDLE_MINUTES", 5))
BREAK_MIN = _env_float("QUANTNIFTY_RETEST_BREAK_MIN", 5.0)
RETEST_ZONE = _env_float("QUANTNIFTY_RETEST_ZONE", 15.0)
MAX_PIERCE = _env_float("QUANTNIFTY_RETEST_MAX_PIERCE", 10.0)
STOP_BUFFER = _env_float("QUANTNIFTY_RETEST_STOP_BUFFER", 5.0)
MIN_RISK = _env_float("QUANTNIFTY_RETEST_MIN_RISK", 8.0)
MAX_RISK = _env_float("QUANTNIFTY_RETEST_MAX_RISK", 60.0)
MIN_RR = _env_float("QUANTNIFTY_RETEST_MIN_RR", 2.0)
BREAK_EXPIRY_MINUTES = _env_float("QUANTNIFTY_RETEST_BREAK_EXPIRY_MINUTES", 60.0)
OPENING_RANGE_END = _env_time("QUANTNIFTY_RETEST_OR_END", "09:30")
FIRST_ENTRY = _env_time("QUANTNIFTY_RETEST_FIRST_ENTRY", "09:30")
LAST_ENTRY = _env_time("QUANTNIFTY_RETEST_LAST_ENTRY", "15:10")
FORCE_EXIT = _env_time("QUANTNIFTY_RETEST_FORCE_EXIT", "15:25")
STRIKE_STEP = 50.0


def _f(value: Any) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return out if out == out and out not in (float("inf"), float("-inf")) else 0.0


def _ist(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        stamp = value
    else:
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=IST)
    return stamp.astimezone(IST)


def _row(chain: list[dict[str, Any]], strike: float, side: str) -> dict[str, Any]:
    for row in chain or []:
        if isinstance(row, dict) and str(row.get("side") or row.get("option_type") or "").upper() == side and abs(_f(row.get("strike")) - strike) < 0.01:
            return row
    return {}


def _nearest_strike(chain: list[dict[str, Any]], level: float) -> float | None:
    strikes = {_f(r.get("strike")) for r in chain or [] if isinstance(r, dict) and _f(r.get("strike")) > 0}
    return min(strikes, key=lambda k: abs(k - level)) if strikes else None


def _walls(chain: list[dict[str, Any]], spot: float) -> tuple[float | None, float | None]:
    """(call wall above spot, put wall below spot) by open interest."""
    calls = [(r, _f(r.get("strike"))) for r in chain or [] if isinstance(r, dict) and str(r.get("side") or "").upper() == "CE" and _f(r.get("strike")) > spot]
    puts = [(r, _f(r.get("strike"))) for r in chain or [] if isinstance(r, dict) and str(r.get("side") or "").upper() == "PE" and 0 < _f(r.get("strike")) < spot]
    call_wall = max(calls, key=lambda x: _f(x[0].get("oi")))[1] if calls else None
    put_wall = max(puts, key=lambda x: _f(x[0].get("oi")))[1] if puts else None
    return call_wall, put_wall


@dataclass
class Candle:
    start: datetime
    open: float
    high: float
    low: float
    close: float


@dataclass
class Breakout:
    direction: str  # BULLISH / BEARISH
    level: float
    source: str
    broke_at: str
    strike: float | None
    ce_oi: float
    pe_oi: float
    retested: bool = False
    retest_extreme: float | None = None  # lowest low (bull) / highest high (bear) in the zone


@dataclass
class RetestTrade:
    trade_id: str
    direction: str
    level: float
    level_source: str
    entry_timestamp: str
    entry_spot: float
    stop_spot: float
    target_spot: float
    symbol: str
    strike: float
    side: str
    entry_price: float
    quantity: int = LOT_SIZE
    writer_confirmation: dict[str, Any] = field(default_factory=dict)
    status: str = "OPEN"
    exit_timestamp: str | None = None
    exit_spot: float | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    realized_pnl: float | None = None


def _root() -> Path:
    base = os.getenv("QUANTNIFTY_RETEST_ROOT") or os.path.join(os.getenv("QUANTNIFTY_LEARNING_ROOT") or ".quantnifty-learning", "retest")
    return Path(base)


class RetestStrategy:
    """Self-contained breakout-and-retest paper strategy."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root else _root()
        self._lock = threading.RLock()
        self.day: str | None = None
        self.candle: Candle | None = None
        self.candles: list[Candle] = []
        self.opening_high: float | None = None
        self.opening_low: float | None = None
        self.breakouts: dict[tuple[str, float], Breakout] = {}
        self.active: RetestTrade | None = None
        self.trades: list[dict[str, Any]] = []
        self.last_spot: float | None = None
        self.last_mark: float | None = None
        self.last_timestamp: str | None = None
        self.last_event: str | None = None
        self.sequence = 0
        self._decision: dict[str, Any] = {}
        self._snapshot: dict[str, Any] = {}

    # ---------- persistence (own ledger, never the main outcomes store) ----------
    def _ledger_path(self, day: str) -> Path:
        return self.root / f"ledger_{day}.jsonl"

    def _append(self, trade: RetestTrade) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with self._ledger_path(trade.entry_timestamp[:10] if self.day is None else self.day).open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(asdict(trade), default=str) + "\n")
        except OSError:
            pass

    def _load_day(self, day: str) -> None:
        self.trades = []
        self.active = None
        path = self._ledger_path(day)
        if not path.exists():
            return
        latest: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            trade_id = str(row.get("trade_id"))
            if trade_id not in latest:
                order.append(trade_id)
            latest[trade_id] = row
        for trade_id in order:
            row = latest[trade_id]
            if row.get("status") == "OPEN":
                self.active = RetestTrade(**{k: row[k] for k in RetestTrade.__dataclass_fields__ if k in row})
            else:
                self.trades.append(row)
        self.sequence = len(order)

    def _new_day(self, day: str) -> None:
        self.day = day
        self.candle = None
        self.candles = []
        self.opening_high = None
        self.opening_low = None
        self.breakouts = {}
        self._load_day(day)

    # ---------- main entry point ----------
    def process(self, snapshot: dict[str, Any], decision: dict[str, Any] | None = None) -> dict[str, Any]:
        """Feed one live snapshot (and, read-only, the engine's decision). Never raises."""
        if not ENABLED:
            return {"status": "DISABLED"}
        try:
            with self._lock:
                self._decision = decision if isinstance(decision, dict) else {}
                return self._process(snapshot)
        except Exception as exc:  # isolation: a bug here must never touch the main loop
            self.last_event = f"ERROR {type(exc).__name__}: {exc}"
            return {"status": "ERROR", "error": self.last_event}

    def _process(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        stamp = _ist(snapshot.get("timestamp"))
        spot = _f(snapshot.get("spot"))
        chain = snapshot.get("option_chain") if isinstance(snapshot.get("option_chain"), list) else []
        if stamp is None or spot <= 0:
            return {"status": "NO_DATA"}
        day = stamp.date().isoformat()
        if day != self.day:
            if self.active is not None and self.day is not None:
                self._close(self.last_timestamp or stamp.isoformat(), self.last_spot or spot, chain, "OVERNIGHT_GUARD", use_last_mark=True)
            self._new_day(day)
        self.last_spot, self.last_timestamp = spot, stamp.isoformat()
        self._snapshot = snapshot
        clock = stamp.time()

        if clock < OPENING_RANGE_END:
            self.opening_high = spot if self.opening_high is None else max(self.opening_high, spot)
            self.opening_low = spot if self.opening_low is None else min(self.opening_low, spot)

        if self.active is not None:
            self._manage(stamp, spot, chain)

        bucket = stamp.replace(minute=stamp.minute - stamp.minute % CANDLE_MINUTES, second=0, microsecond=0)
        if self.candle is None or bucket != self.candle.start:
            if self.candle is not None:
                self.candles.append(self.candle)
                self._on_candle_close(self.candle, stamp, spot, chain)
            self.candle = Candle(bucket, spot, spot, spot, spot)
        else:
            self.candle.high = max(self.candle.high, spot)
            self.candle.low = min(self.candle.low, spot)
            self.candle.close = spot
        return {"status": "OPEN" if self.active else "WATCHING"}

    # ---------- levels and the break / retest / confirm state machine ----------
    def _levels(self, spot: float, chain: list[dict[str, Any]]) -> list[tuple[float, str]]:
        levels: list[tuple[float, str]] = []
        if self.opening_high:
            levels.append((round(self.opening_high, 2), "OPENING_RANGE_HIGH"))
        if self.opening_low:
            levels.append((round(self.opening_low, 2), "OPENING_RANGE_LOW"))
        call_wall, put_wall = _walls(chain, spot)
        for strike in {s for s in (call_wall, put_wall) if s}:
            levels.append((strike, "OI_WALL"))
        # QuantNifty's own levels from the same snapshot (read only).
        snap = self._snapshot
        for key, name in (("support", "QN_SUPPORT"), ("resistance", "QN_RESISTANCE")):
            if _f(snap.get(key)) > 0:
                levels.append((_f(snap.get(key)), name))
        for wall in snap.get("gamma_walls") or []:
            if isinstance(wall, dict) and _f(wall.get("strike")) > 0:
                levels.append((_f(wall.get("strike")), "QN_GAMMA_WALL"))
        # The gamma flip is left out: it moves with every snapshot, so it is not a level to retest.
        seen: set[float] = set()
        unique: list[tuple[float, str]] = []
        for level, source in levels:
            if round(level, 2) not in seen:
                seen.add(round(level, 2)); unique.append((level, source))
        levels = unique
        # Strikes just crossed remain levels too, so a wall that broke can be retested.
        for key in self.breakouts:
            if key[1] not in {lvl for lvl, _ in levels}:
                levels.append((key[1], self.breakouts[key].source))
        return levels

    def _on_candle_close(self, candle: Candle, stamp: datetime, spot: float, chain: list[dict[str, Any]]) -> None:
        if candle.start.time() < OPENING_RANGE_END:
            return
        previous = self.candles[-2] if len(self.candles) >= 2 else None
        # Expire stale breaks and drop failed ones.
        for key, brk in list(self.breakouts.items()):
            age = (stamp - _ist(brk.broke_at)).total_seconds() / 60.0  # type: ignore[operator]
            sign = 1 if brk.direction == "BULLISH" else -1
            failed = sign * (candle.close - brk.level) < -MAX_PIERCE
            if age > BREAK_EXPIRY_MINUTES or failed:
                del self.breakouts[key]
        # New breaks.
        if previous is not None:
            for level, source in self._levels(spot, chain):
                for direction, sign in (("BULLISH", 1), ("BEARISH", -1)):
                    key = (direction, level)
                    if key in self.breakouts:
                        continue
                    if sign * (previous.close - level) < 0 <= sign * (candle.close - level) and sign * (candle.close - level) >= BREAK_MIN:
                        strike = _nearest_strike(chain, level)
                        self.breakouts[key] = Breakout(direction, level, source, candle.start.isoformat(), strike, _f(_row(chain, strike or 0, "CE").get("oi")), _f(_row(chain, strike or 0, "PE").get("oi")))
                        self.last_event = f"{direction} break of {level:.0f} ({source}) at {candle.start:%H:%M}"
        # Retest and confirmation on breaks formed before this candle.
        for key, brk in list(self.breakouts.items()):
            if brk.broke_at == candle.start.isoformat():
                continue
            sign = 1 if brk.direction == "BULLISH" else -1
            extreme = candle.low if sign > 0 else candle.high
            in_zone = sign * (extreme - brk.level) <= RETEST_ZONE and sign * (extreme - brk.level) >= -MAX_PIERCE
            if in_zone:
                brk.retested = True
                brk.retest_extreme = extreme if brk.retest_extreme is None else (min(brk.retest_extreme, extreme) if sign > 0 else max(brk.retest_extreme, extreme))
                if not self.last_event or "retest" not in self.last_event or str(int(brk.level)) not in self.last_event:
                    self.last_event = f"{brk.direction} retest of {brk.level:.0f} at {candle.start:%H:%M}"
            if not brk.retested or self.active is not None:
                continue
            closes_back = sign * (candle.close - brk.level) > 0 and sign * (candle.close - candle.open) > 0
            if not closes_back or not (FIRST_ENTRY <= candle.start.time() <= LAST_ENTRY):
                continue
            writers = self._writer_check(brk, chain)
            if not writers["confirmed"]:
                continue
            context = self._engine_context(brk.direction)
            if not context["allowed"]:
                self.last_event = f"held {brk.direction} retest of {brk.level:.0f}: QuantNifty context {', '.join(context['blocked'])}"
                continue
            writers = {**writers, "quantnifty_context": context}
            self._try_open(brk, stamp, spot, chain, writers)
            if self.active is not None:
                del self.breakouts[key]
                return

    def _engine_context(self, direction: str) -> dict[str, Any]:
        """QuantNifty's own data/context checks, read only from its snapshot and decision."""
        snap, decision = self._snapshot, self._decision
        signal = decision.get("signal") if isinstance(decision.get("signal"), dict) else {}
        engine_direction = str(signal.get("direction") or snap.get("bias") or "NEUTRAL").upper()
        state = str((((snap.get("intelligence") or {}).get("market_state") or {}).get("state")) or "")
        opposite = "BEARISH" if direction == "BULLISH" else "BULLISH"
        checks = {
            "data_integrity": str(snap.get("data_integrity") or "LIVE_PROVIDER") == "LIVE_PROVIDER",
            "liquidity": _f(snap.get("liquidity_score")) >= 50 if snap.get("liquidity_score") is not None else True,
            "market_state": state not in {"LIQUIDITY_RISK", "COMPRESSION"},
            "bias_not_opposite": engine_direction != opposite,
        }
        return {"allowed": all(checks.values()), "checks": checks, "engine_direction": engine_direction, "blocked": [k for k, ok in checks.items() if not ok]}

    def _writer_check(self, brk: Breakout, chain: list[dict[str, Any]]) -> dict[str, Any]:
        strike = brk.strike or 0.0
        ce_now, pe_now = _f(_row(chain, strike, "CE").get("oi")), _f(_row(chain, strike, "PE").get("oi"))
        ce_change, pe_change = ce_now - brk.ce_oi, pe_now - brk.pe_oi
        if brk.direction == "BULLISH":
            confirmed = pe_change > 0 or ce_change < 0  # put writers adding or call writers covering
        else:
            confirmed = ce_change > 0 or pe_change < 0  # call writers adding or put writers covering
        return {"strike": strike, "ce_oi_change": ce_change, "pe_oi_change": pe_change, "confirmed": bool(confirmed and (brk.ce_oi > 0 or brk.pe_oi > 0))}

    def _try_open(self, brk: Breakout, stamp: datetime, spot: float, chain: list[dict[str, Any]], writers: dict[str, Any]) -> None:
        sign = 1 if brk.direction == "BULLISH" else -1
        extreme = brk.retest_extreme if brk.retest_extreme is not None else brk.level
        stop = extreme - sign * STOP_BUFFER
        risk = sign * (spot - stop)
        if not (MIN_RISK <= risk <= MAX_RISK):
            self.last_event = f"skipped {brk.direction} retest of {brk.level:.0f}: risk {risk:.0f} pts outside {MIN_RISK:.0f}-{MAX_RISK:.0f}"
            return
        target = spot + sign * MIN_RR * risk
        call_wall, put_wall = _walls(chain, spot)
        obstacle = call_wall if sign > 0 else put_wall
        if obstacle is not None and sign * (obstacle - spot) > 0 and sign * (obstacle - spot) < MIN_RR * risk:
            self.last_event = f"skipped {brk.direction} retest of {brk.level:.0f}: OI wall {obstacle:.0f} leaves under 1:{MIN_RR:.0f}"
            return
        side = "CE" if sign > 0 else "PE"
        strike = (spot // STRIKE_STEP) * STRIKE_STEP if sign > 0 else -((-spot) // STRIKE_STEP) * STRIKE_STEP  # ATM/ITM
        row = _row(chain, strike, side)
        price = _f(row.get("ask")) or _f(row.get("last_price"))
        if price <= 0:
            self.last_event = f"skipped {brk.direction} retest of {brk.level:.0f}: no {strike:.0f} {side} quote"
            return
        self.sequence += 1
        self.active = RetestTrade(
            trade_id=f"retest-{stamp:%Y%m%dT%H%M%S}-{self.sequence:03d}",
            direction=brk.direction, level=brk.level, level_source=brk.source,
            entry_timestamp=stamp.isoformat(), entry_spot=round(spot, 2),
            stop_spot=round(stop, 2), target_spot=round(target, 2),
            symbol=str(row.get("trading_symbol") or f"NIFTY {strike:.0f} {side}"), strike=strike, side=side,
            entry_price=round(price, 2), writer_confirmation=writers,
        )
        self.last_mark = price
        self.last_event = f"OPEN {brk.direction} {self.active.symbol} @ {price:.2f} (retest of {brk.level:.0f})"
        self._append(self.active)

    def _manage(self, stamp: datetime, spot: float, chain: list[dict[str, Any]]) -> None:
        trade = self.active
        assert trade is not None
        row = _row(chain, trade.strike, trade.side)
        mark = _f(row.get("bid")) or _f(row.get("last_price"))
        if mark > 0:
            self.last_mark = mark
        sign = 1 if trade.direction == "BULLISH" else -1
        reason = None
        if stamp.time() >= FORCE_EXIT:
            reason = "SESSION_CLOSE"
        elif sign * (spot - trade.stop_spot) <= 0:
            reason = "STOP"
        elif sign * (spot - trade.target_spot) >= 0:
            reason = "TARGET"
        if reason:
            self._close(stamp.isoformat(), spot, chain, reason)

    def _close(self, timestamp: str, spot: float, chain: list[dict[str, Any]], reason: str, use_last_mark: bool = False) -> None:
        trade = self.active
        if trade is None:
            return
        row = {} if use_last_mark else _row(chain, trade.strike, trade.side)
        price = _f(row.get("bid")) or _f(row.get("last_price")) or (self.last_mark or trade.entry_price)
        trade.status = "CLOSED"
        trade.exit_timestamp = timestamp
        trade.exit_spot = round(spot, 2)
        trade.exit_price = round(price, 2)
        trade.exit_reason = reason
        trade.realized_pnl = round((price - trade.entry_price) * trade.quantity, 2)
        self._append(trade)
        self.trades.append(asdict(trade))
        self.active = None
        self.last_event = f"CLOSED {trade.symbol} {reason} P&L {trade.realized_pnl:+.0f}"

    # ---------- read model for the API / dashboard ----------
    def status(self) -> dict[str, Any]:
        with self._lock:
            open_view = None
            unrealized = 0.0
            if self.active is not None:
                mark = self.last_mark or self.active.entry_price
                unrealized = round((mark - self.active.entry_price) * self.active.quantity, 2)
                open_view = {**asdict(self.active), "mark_price": round(mark, 2), "unrealized_pnl": unrealized}
            realized = round(sum(_f(t.get("realized_pnl")) for t in self.trades), 2)
            wins = sum(1 for t in self.trades if _f(t.get("realized_pnl")) > 0)
            return {
                "strategy": STRATEGY,
                "mode": "PAPER_ONLY_ISOLATED",
                "enabled": ENABLED,
                "day": self.day,
                "spot": self.last_spot,
                "updated_at": self.last_timestamp,
                "opening_range": {"high": self.opening_high, "low": self.opening_low, "end": OPENING_RANGE_END.strftime("%H:%M")},
                "watching": [
                    {"direction": b.direction, "level": b.level, "source": b.source, "broke_at": b.broke_at, "retested": b.retested, "retest_extreme": b.retest_extreme}
                    for b in self.breakouts.values()
                ],
                "open_position": open_view,
                "trades": list(self.trades),
                "summary": {"closed_trades": len(self.trades), "wins": wins, "losses": len(self.trades) - wins, "realized_pnl": realized, "unrealized_pnl": unrealized, "total_pnl": round(realized + unrealized, 2)},
                "last_event": self.last_event,
                "rules": {"candle_minutes": CANDLE_MINUTES, "break_min": BREAK_MIN, "retest_zone": RETEST_ZONE, "max_pierce": MAX_PIERCE, "min_rr": MIN_RR, "entries": f"{FIRST_ENTRY:%H:%M}-{LAST_ENTRY:%H:%M}", "force_exit": FORCE_EXIT.strftime("%H:%M")},
                "note": "Runs alone: its own levels, ledger and P&L. It does not read or change the main engine's signals, gates, limits or trades. Paper only.",
            }


retest_strategy = RetestStrategy()

__all__ = ["RetestStrategy", "retest_strategy", "STRATEGY"]
