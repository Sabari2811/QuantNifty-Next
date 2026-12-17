"""Bounce / rejection entries at OI walls.

The break strategy enters only when spot breaks a support/resistance wall. A
wall that *holds* is a different setup: price tags the wall, turns, and the
option chain at that strike confirms that writers are defending it. This module
recognises that setup as its own entry (strategy ``level_bounce``). It is not a
flip on every touch: Nifty pokes 10-20 points through walls all the time, so
every condition below must hold together.

Bullish bounce at the support (PE) wall W:
  1. within the lookback window spot came down to W and tagged it: earlier in
     the window spot was at least BOUNCE_APPROACH_POINTS above W, then the
     lowest spot is between W - BOUNCE_MAX_POKE and W + BOUNCE_TAG_POINTS (a
     slide that starts at the wall and keeps going is a break, not a bounce);
  2. spot is now at least BOUNCE_MIN_MOVE points above W (and not more than
     BOUNCE_MAX_EXTENSION, so a stale bounce is never chased);
  3. OI at W since the tag: fresh PE writing or CE unwinding, and the PE side
     out-built the CE side (PE change minus CE change is positive);
  4. the CE at W is participating against the confirmation lookback snapshot:
     premium up, or volume up 1% / 1,000 contracts.
A bearish rejection at the resistance (CE) wall mirrors every rule.

Only data already in the current and earlier snapshots is used (no look-ahead).
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Iterable


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


# 0 disables bounce/rejection entries.
BOUNCE_WINDOW_SECONDS = _env_float("QUANTNIFTY_BOUNCE_WINDOW_SECONDS", 600.0)
BOUNCE_MIN_MOVE = _env_float("QUANTNIFTY_BOUNCE_MIN_MOVE", 25.0)
BOUNCE_MAX_EXTENSION = _env_float("QUANTNIFTY_BOUNCE_MAX_EXTENSION", 60.0)
BOUNCE_TAG_POINTS = _env_float("QUANTNIFTY_BOUNCE_TAG_POINTS", 10.0)
BOUNCE_MAX_POKE = _env_float("QUANTNIFTY_BOUNCE_MAX_POKE", 20.0)
BOUNCE_APPROACH_POINTS = _env_float("QUANTNIFTY_BOUNCE_APPROACH_POINTS", 15.0)
BOUNCE_MIN_OI_CHANGE_PCT = _env_float("QUANTNIFTY_BOUNCE_MIN_OI_CHANGE_PCT", 1.0)
BOUNCE_MIN_OI_CHANGE_CONTRACTS = _env_float("QUANTNIFTY_BOUNCE_MIN_OI_CHANGE_CONTRACTS", 1300.0)  # 20 lots of 65

STRATEGY = "level_bounce"


def _f(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _ts(value: Any) -> datetime | None:
    try:
        raw = str(value or "").strip()
        return datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None
    except ValueError:
        return None


def _leg(snapshot: dict[str, Any] | None, strike: float, side: str) -> dict[str, Any] | None:
    for row in (snapshot or {}).get("option_chain") or []:
        if not isinstance(row, dict):
            continue
        row_side = str(row.get("side") or row.get("option_type") or "").upper()
        if row_side == side and abs(_f(row.get("strike")) - strike) < 0.001:
            return row
    return None


def _oi_threshold(base: float) -> float:
    return max(base * BOUNCE_MIN_OI_CHANGE_PCT / 100.0, BOUNCE_MIN_OI_CHANGE_CONTRACTS)


def _evaluate(direction: str, snapshot: dict[str, Any], window: list[dict[str, Any]], previous: dict[str, Any] | None) -> dict[str, Any]:
    spot = _f(snapshot.get("spot"))
    wall = _f(snapshot.get("support") if direction == "BULLISH" else snapshot.get("resistance"))
    kind = "BOUNCE" if direction == "BULLISH" else "REJECTION"
    result: dict[str, Any] = {"direction": direction, "kind": kind, "level": wall or None, "spot": round(spot, 2), "take_trade": False, "gates": {}, "reasons": []}
    if wall <= 0 or spot <= 0:
        result["reasons"] = ["WALL_UNAVAILABLE"]
        return result

    sign = 1.0 if direction == "BULLISH" else -1.0
    move = (spot - wall) * sign
    priced = [s for s in window if _f(s.get("spot")) > 0]
    if not priced:
        result["reasons"] = ["NO_LOOKBACK_WINDOW"]
        return result
    # The extreme toward the wall (lowest spot for a bounce, highest for a rejection).
    # On ties keep the latest snapshot, so OI is measured from the most recent touch.
    tag_index = 0
    for index in range(1, len(priced)):
        if _f(priced[index].get("spot")) * sign <= _f(priced[tag_index].get("spot")) * sign:
            tag_index = index
    tag = priced[tag_index]
    approached = any((_f(item.get("spot")) - wall) * sign >= BOUNCE_APPROACH_POINTS for item in priced[:tag_index])
    tag_spot = _f(tag.get("spot"))
    # Positive = still on the wall's safe side; negative = poked through.
    tag_distance = (tag_spot - wall) * sign
    tagged = -BOUNCE_MAX_POKE <= tag_distance <= BOUNCE_TAG_POINTS
    moved_away = move >= BOUNCE_MIN_MOVE
    not_extended = move <= BOUNCE_MAX_EXTENSION

    writer_side, other_side = ("PE", "CE") if direction == "BULLISH" else ("CE", "PE")
    writer_now, writer_tag = _leg(snapshot, wall, writer_side), _leg(tag, wall, writer_side)
    other_now, other_tag = _leg(snapshot, wall, other_side), _leg(tag, wall, other_side)
    writer_change = _f((writer_now or {}).get("oi")) - _f((writer_tag or {}).get("oi")) if writer_now and writer_tag else 0.0
    other_change = _f((other_now or {}).get("oi")) - _f((other_tag or {}).get("oi")) if other_now and other_tag else 0.0
    fresh_writing = bool(writer_now and writer_tag) and writer_change >= _oi_threshold(_f(writer_tag.get("oi")))
    unwinding = bool(other_now and other_tag) and -other_change >= _oi_threshold(_f(other_tag.get("oi")))
    oi_confirmed = (fresh_writing or unwinding) and writer_change - other_change > 0

    # The option that profits from the turn (CE for a bounce, PE for a rejection) at the wall strike.
    trade_side = other_side
    leg_now, leg_prev = _leg(snapshot, wall, trade_side), _leg(previous, wall, trade_side)
    premium_now, premium_prev = _f((leg_now or {}).get("last_price")), _f((leg_prev or {}).get("last_price"))
    volume_now, volume_prev = _f((leg_now or {}).get("volume")), _f((leg_prev or {}).get("volume"))
    premium_rising = premium_now > 0 and premium_prev > 0 and premium_now > premium_prev
    volume_rising = volume_prev > 0 and volume_now > volume_prev and ((volume_now - volume_prev) / volume_prev * 100.0 >= 1.0 or volume_now - volume_prev >= 1000.0)
    participation = premium_rising or volume_rising

    gates = {"approached_wall": approached, "wall_tagged": tagged, "moved_away": moved_away, "not_extended": not_extended, "oi_at_wall": oi_confirmed, "option_participation": participation}
    reasons = [name.upper() for name, ok in gates.items() if not ok]
    take = not reasons
    result.update({
        "take_trade": take,
        "status": "TAKE_TRADE" if take else "SETUP" if approached and tagged and moved_away else "NONE",
        "gates": gates,
        "reasons": reasons,
        "move_from_level": round(move, 2),
        "tag_spot": round(tag_spot, 2),
        "tag_timestamp": tag.get("timestamp"),
        "tag_distance": round(tag_distance, 2),
        f"{writer_side.lower()}_oi_change": round(writer_change, 1),
        f"{other_side.lower()}_oi_change": round(other_change, 1),
        "fresh_writing": fresh_writing,
        "unwinding": unwinding,
        "premium_rising": premium_rising,
        "volume_rising": volume_rising,
        "option_side": trade_side,
    })
    return result


def level_reaction(snapshot: dict[str, Any], window: Iterable[dict[str, Any]] | None, previous: dict[str, Any] | None) -> dict[str, Any]:
    """Return the bounce/rejection verdict for this snapshot.

    ``window`` is the list of earlier snapshots in the bounce lookback (oldest
    first, excluding the current one). ``previous`` is the confirmation lookback
    snapshot used for premium/volume participation.
    """
    base = {"strategy": STRATEGY, "method": "WALL_TAG_THEN_TURN_WITH_OI_CONFIRMATION", "take_trade": False, "confirmed": False}
    if BOUNCE_WINDOW_SECONDS <= 0:
        return {**base, "status": "DISABLED", "reasons": ["BOUNCE_DISABLED"]}
    now = _ts(snapshot.get("timestamp"))
    items = [s for s in (window or []) if isinstance(s, dict)]
    if now is not None:
        items = [s for s in items if (stamp := _ts(s.get("timestamp"))) is not None and 0 < (now - stamp).total_seconds() <= BOUNCE_WINDOW_SECONDS]
    if not items:
        return {**base, "status": "NO_WINDOW", "reasons": ["NO_LOOKBACK_WINDOW"]}
    bullish = _evaluate("BULLISH", snapshot, items, previous)
    bearish = _evaluate("BEARISH", snapshot, items, previous)
    chosen = bullish if bullish["take_trade"] else bearish if bearish["take_trade"] else None
    if chosen is None:
        return {**base, "status": "NONE", "direction": "NEUTRAL", "reasons": ["NO_CONFIRMED_BOUNCE_OR_REJECTION"], "bullish": bullish, "bearish": bearish}
    # Confidence is rule-derived: 60 when every required gate passes, +5 when
    # both OI legs confirm, +5 when both premium and volume confirm.
    confidence = 60.0 + (5.0 if chosen["fresh_writing"] and chosen["unwinding"] else 0.0) + (5.0 if chosen["premium_rising"] and chosen["volume_rising"] else 0.0)
    return {**base, **chosen, "status": "TAKE_TRADE", "confirmed": True, "confidence": confidence, "window_snapshots": len(items)}


def level_reaction_signal(signal: dict[str, Any], reaction: dict[str, Any]) -> dict[str, Any]:
    """Signal used for a bounce/rejection entry. The broad signal's direction is kept as raw_direction."""
    out = dict(signal)
    raw_direction = str(signal.get("direction") or "NEUTRAL").upper()
    direction = str(reaction.get("direction") or "NEUTRAL").upper()
    out["direction"] = direction
    out["confidence"] = round(_f(reaction.get("confidence")), 1)
    adaptive = dict(signal.get("adaptive") or {})
    adaptive.update({
        "selected_strategy": STRATEGY,
        "preferred_direction": direction,
        "reason": f"{reaction.get('kind', 'BOUNCE').lower()} at {reaction.get('level')} wall confirmed by OI at the strike",
        "raw_direction": raw_direction,
    })
    out["adaptive"] = adaptive
    out["level_reaction"] = {k: v for k, v in reaction.items() if k not in {"bullish", "bearish"}}
    out["level_reaction"]["raw_direction"] = raw_direction
    return out


__all__ = ["level_reaction", "level_reaction_signal", "STRATEGY", "BOUNCE_WINDOW_SECONDS"]
