from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from quantnifty.learning_store import load_events, trading_day
from quantnifty.market_session import market_session_state
from quantnifty.paper_control import kill_switch_state

IST = ZoneInfo("Asia/Kolkata")
REENTRY_COOLDOWN_MINUTES = 5
MIN_REENTRY_DISPLACEMENT_POINTS = 8.0
# No daily or per-direction trade cap by default (sabari, 18-Dec-2026): every
# entry must still pass the strategy rules, the cooldown and the one-position lock.
# Set QUANTNIFTY_MAX_DAILY_TRADES / QUANTNIFTY_MAX_TRADES_PER_DIRECTION to bring a cap back.
MAX_DAILY_TRADES = 0
MAX_MOMENTUM_TRADES_PER_DIRECTION = 0
# Normal (non-CAS) entries are allowed until this IST time. It was 15:14; moved to
# 15:20 so a late trend continuation (18-Dec-2026: NIFTY broke 25,800 at 15:16)
# can still be taken. Normal positions now close at 15:25 (paper_trade_tracker).
_cutoff = (os.getenv("QUANTNIFTY_NORMAL_ENTRY_CUTOFF") or "15:20").strip()
try:
    NORMAL_ENTRY_CUTOFF_HOUR, NORMAL_ENTRY_CUTOFF_MINUTE = (int(part) for part in _cutoff.split(":", 1))
except ValueError:
    NORMAL_ENTRY_CUTOFF_HOUR, NORMAL_ENTRY_CUTOFF_MINUTE = 15, 20
CASH_SESSION_START_HOUR = 15
CASH_SESSION_START_MINUTE = 15
CASH_ENTRY_CUTOFF_HOUR = 15
CASH_ENTRY_CUTOFF_MINUTE = 27
MOMENTUM_STRATEGIES = {
    "directional",
    "adaptive",
    "gamma_blast",
    "early_accumulation",
    "negative_gamma_expansion",
    "cas_reentry",
    "breakout_watch",
    "gamma_transition",
    "level_bounce",
}


def _limit(env_name: str, default: int) -> int:
    """Daily trade caps, overridable per run. 0 or a negative value means no cap."""
    raw = os.getenv(env_name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def max_daily_trades() -> int:
    return _limit("QUANTNIFTY_MAX_DAILY_TRADES", MAX_DAILY_TRADES)


def max_trades_per_direction() -> int:
    return _limit("QUANTNIFTY_MAX_TRADES_PER_DIRECTION", MAX_MOMENTUM_TRADES_PER_DIRECTION)


def _f(value: Any) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value == value and value not in (float("inf"), float("-inf")) else None


def _ts(value: Any) -> datetime | None:
    try:
        raw = str(value or "").strip()
        if not raw:
            return None
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _strategy_name(strategy: Any, data: dict[str, Any]) -> str:
    value = str(strategy or data.get("strategy") or "").strip().lower()
    if value:
        return value
    intelligence = data.get("intelligence") if isinstance(data.get("intelligence"), dict) else {}
    adaptive = intelligence.get("adaptive") if isinstance(intelligence.get("adaptive"), dict) else {}
    return str(adaptive.get("selected_strategy") or "").strip().lower()


def _lifecycle(day: str) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    latest: dict[str, dict[str, Any]] = {}
    closed: dict[str, dict[str, Any]] = {}
    for event in load_events("outcomes", day):
        outcome = event.get("outcome") if isinstance(event, dict) else None
        if not isinstance(outcome, dict):
            continue
        trade_id = str(outcome.get("trade_id") or "")
        if not trade_id:
            continue
        status = str(outcome.get("status") or outcome.get("lifecycle") or "").upper()
        if status == "OPEN":
            latest[trade_id] = outcome
        elif status == "CLOSED":
            latest.pop(trade_id, None)
            previous = closed.get(trade_id)
            stamp = str(outcome.get("exit_timestamp") or outcome.get("timestamp") or "")
            previous_stamp = str((previous or {}).get("exit_timestamp") or (previous or {}).get("timestamp") or "")
            if previous is None or stamp >= previous_stamp:
                closed[trade_id] = outcome
    return latest, closed


def _direction_counts(closed: dict[str, dict[str, Any]]) -> dict[str, int]:
    counts = {"BULLISH": 0, "BEARISH": 0}
    for row in closed.values():
        direction = str(row.get("direction") or "").upper()
        if direction in counts:
            counts[direction] += 1
    return counts


def evaluate_paper_entry(data: dict[str, Any], direction: str, mode: str = "LIVE", strategy: str | None = None) -> dict[str, Any]:
    """Return a durable deterministic paper-entry lifecycle decision.

    Normal session: 09:20-15:20 IST (QUANTNIFTY_NORMAL_ENTRY_CUTOFF). Normal
    positions are closed at 15:25. Cash-session strategy: 15:15-15:27
    IST for entries, with forced exit by 15:29. There is no daily or
    per-direction trade cap unless one is set through the environment.
    """
    if str(mode or "LIVE").upper() != "LIVE":
        return {"applied": False, "action": "PASS", "allowed": True, "reason": "NON_LIVE_MODE"}

    direction = str(direction or "NEUTRAL").upper()
    if direction not in {"BULLISH", "BEARISH"}:
        return {"applied": True, "action": "NO_TRADE", "allowed": False, "reason": "NO_DIRECTIONAL_SIGNAL"}

    timestamp = _ts(data.get("timestamp"))
    day = trading_day(data.get("timestamp"))
    if timestamp is None or not day:
        return {"applied": True, "action": "NO_TRADE", "allowed": False, "reason": "TIMESTAMP_REQUIRED_FOR_PAPER_ENTRY"}

    kill_switch = kill_switch_state(day)
    if bool(kill_switch.get("active")):
        return {
            "applied": True,
            "action": "NO_TRADE",
            "allowed": False,
            "reason": "PAPER_KILL_SWITCH_ACTIVE",
            "kill_switch": kill_switch,
        }

    local_time = timestamp.astimezone(IST).time()
    session = market_session_state(timestamp.astimezone(timezone.utc))
    if not bool(session.get("open")):
        return {"applied": True, "action": "NO_TRADE", "allowed": False, "reason": "MARKET_SESSION_CLOSED", "market_session": session}

    strategy_name = _strategy_name(strategy, data)
    cash_window = (local_time.hour, local_time.minute) >= (CASH_SESSION_START_HOUR, CASH_SESSION_START_MINUTE)
    cutoff_label = f"{NORMAL_ENTRY_CUTOFF_HOUR:02d}:{NORMAL_ENTRY_CUTOFF_MINUTE:02d} IST"
    past_normal_cutoff = (local_time.hour, local_time.minute) >= (NORMAL_ENTRY_CUTOFF_HOUR, NORMAL_ENTRY_CUTOFF_MINUTE)
    if cash_window and strategy_name != "cas_reentry":
        if past_normal_cutoff:
            return {"applied": True, "action": "NO_TRADE", "allowed": False, "reason": "NORMAL_ENTRY_CUTOFF", "cutoff": cutoff_label}
    elif cash_window:
        if (local_time.hour, local_time.minute) >= (CASH_ENTRY_CUTOFF_HOUR, CASH_ENTRY_CUTOFF_MINUTE):
            return {"applied": True, "action": "NO_TRADE", "allowed": False, "reason": "CASH_ENTRY_CUTOFF", "cutoff": "15:27 IST"}
    elif strategy_name == "cas_reentry":
        return {"applied": True, "action": "NO_TRADE", "allowed": False, "reason": "CASH_SESSION_NOT_STARTED", "cash_session_start": "15:15 IST"}
    elif past_normal_cutoff:
        return {"applied": True, "action": "NO_TRADE", "allowed": False, "reason": "NORMAL_ENTRY_CUTOFF", "cutoff": cutoff_label}

    active, closed = _lifecycle(day)
    if active:
        newest = max(active.values(), key=lambda row: str(row.get("entry_timestamp") or row.get("timestamp") or ""))
        return {
            "applied": True,
            "action": "HOLD_ACTIVE_TRADE",
            "allowed": False,
            "reason": "ACTIVE_TRADE_LOCK",
            "active_trade_id": newest.get("trade_id"),
            "active_direction": newest.get("direction"),
            "active_strategy": newest.get("strategy"),
            "active_entry_timestamp": newest.get("entry_timestamp"),
            "active_trade_count": len(active),
            "daily_trade_count": len(closed),
            "max_daily_trades": max_daily_trades(),
        }

    trade_count = len(closed)
    direction_counts = _direction_counts(closed)
    daily_cap = max_daily_trades()
    direction_cap = max_trades_per_direction()
    if daily_cap > 0 and trade_count >= daily_cap:
        return {"applied": True, "action": "NO_TRADE", "allowed": False, "reason": "DAILY_TRADE_LIMIT", "daily_trade_count": trade_count, "max_daily_trades": daily_cap, "direction_counts": direction_counts}

    momentum = strategy_name in MOMENTUM_STRATEGIES or not strategy_name
    direction_count = direction_counts[direction]
    both_direction_slots_used = direction_counts["BULLISH"] >= 1 and direction_counts["BEARISH"] >= 1
    if momentum and direction_cap > 0 and direction_count >= direction_cap and not (trade_count == 2 and both_direction_slots_used):
        return {"applied": True, "action": "NO_TRADE", "allowed": False, "reason": f"{direction}_MOMENTUM_TRADE_LIMIT", "daily_trade_count": trade_count, "directional_trade_count": direction_count, "max_directional_trades": direction_cap, "direction_counts": direction_counts, "third_trade_available": both_direction_slots_used and trade_count == 2}

    if not closed:
        return {"applied": True, "action": "TAKE_TRADE", "allowed": True, "reason": "NO_PRIOR_TRADE_TODAY", "daily_trade_count": 0, "max_daily_trades": max_daily_trades(), "direction_counts": direction_counts}

    latest = max(closed.values(), key=lambda row: str(row.get("exit_timestamp") or row.get("timestamp") or ""))
    exit_ts = _ts(latest.get("exit_timestamp") or latest.get("timestamp"))
    if exit_ts is None:
        return {"applied": True, "action": "NO_TRADE", "allowed": False, "reason": "LAST_EXIT_TIMESTAMP_REQUIRED"}

    elapsed_seconds = max(0.0, (timestamp - exit_ts).total_seconds())
    cooldown_seconds = REENTRY_COOLDOWN_MINUTES * 60.0
    if elapsed_seconds < cooldown_seconds:
        return {"applied": True, "action": "WAIT_CONFIRMATION", "allowed": False, "reason": "REENTRY_COOLDOWN", "last_trade_id": latest.get("trade_id"), "last_direction": latest.get("direction"), "elapsed_seconds": round(elapsed_seconds, 1), "remaining_seconds": round(cooldown_seconds - elapsed_seconds, 1), "cooldown_minutes": REENTRY_COOLDOWN_MINUTES, "daily_trade_count": trade_count, "direction_counts": direction_counts}

    last_direction = str(latest.get("direction") or "NEUTRAL").upper()
    if direction != last_direction:
        return {"applied": True, "action": "TAKE_TRADE", "allowed": True, "reason": "DIRECTION_CHANGE_AFTER_COOLDOWN", "last_trade_id": latest.get("trade_id"), "daily_trade_count": trade_count, "direction_counts": direction_counts, "third_trade": trade_count == 2 and both_direction_slots_used}

    exit_spot = _f(latest.get("exit_spot")); spot = _f(data.get("spot")); directional_displacement = None
    if exit_spot is not None and spot is not None:
        directional_displacement = spot - exit_spot if direction == "BULLISH" else exit_spot - spot

    intelligence = data.get("intelligence") if isinstance(data.get("intelligence"), dict) else {}
    market_state = (intelligence.get("market_state") or {}) if isinstance(intelligence.get("market_state"), dict) else {}
    state = str(market_state.get("state") or "").upper()
    trend_state = state == ("TREND_UP" if direction == "BULLISH" else "TREND_DOWN")
    events = intelligence.get("events") if isinstance(intelligence.get("events"), list) else []
    event_types = {str((event or {}).get("type") or "").upper() for event in events if isinstance(event, dict)}
    structural_event = bool(event_types & {"GAMMA_ACCELERATION", "EXPECTED_MOVE_EXPANSION", "GAMMA_FLIP_CROSS", "MARKET_STATE_CHANGE", "BREAKOUT_CONFIRMED"})
    displacement_ok = directional_displacement is not None and directional_displacement >= MIN_REENTRY_DISPLACEMENT_POINTS
    structural_ok = trend_state and structural_event

    if displacement_ok or structural_ok:
        return {"applied": True, "action": "TAKE_TRADE", "allowed": True, "reason": "NEW_STRUCTURAL_EVIDENCE", "last_trade_id": latest.get("trade_id"), "directional_displacement_points": round(directional_displacement, 2) if directional_displacement is not None else None, "structural_confirmation": structural_ok, "daily_trade_count": trade_count, "direction_counts": direction_counts, "third_trade": trade_count == 2 and both_direction_slots_used}

    return {"applied": True, "action": "WAIT_CONFIRMATION", "allowed": False, "reason": "REENTRY_STRUCTURE_REQUIRED", "last_trade_id": latest.get("trade_id"), "last_direction": last_direction, "directional_displacement_points": round(directional_displacement, 2) if directional_displacement is not None else None, "minimum_displacement_points": MIN_REENTRY_DISPLACEMENT_POINTS, "trend_state": trend_state, "structural_event": structural_event, "daily_trade_count": trade_count, "direction_counts": direction_counts}


__all__ = ["evaluate_paper_entry", "REENTRY_COOLDOWN_MINUTES", "MIN_REENTRY_DISPLACEMENT_POINTS", "MAX_DAILY_TRADES", "MAX_MOMENTUM_TRADES_PER_DIRECTION", "NORMAL_ENTRY_CUTOFF_HOUR", "NORMAL_ENTRY_CUTOFF_MINUTE", "CASH_SESSION_START_HOUR", "CASH_SESSION_START_MINUTE", "CASH_ENTRY_CUTOFF_HOUR", "CASH_ENTRY_CUTOFF_MINUTE", "MOMENTUM_STRATEGIES", "max_daily_trades", "max_trades_per_direction"]
