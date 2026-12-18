from __future__ import annotations

import os
from typing import Any


DIRECTIONS = {"BULLISH", "BEARISH"}
# Writers adding this much OI at the broken strike means the level is defended.
WRITER_DEFENSE_PCT = 10.0

# Writers-leaving check for level breaks. A real breakdown of a put-wall support
# shows the put writers at that strike cutting their OI; a fake one shows them
# still adding (defending it) while price pokes through. Mirror for a breakout
# of a call-wall resistance. The OI change is measured against the snapshot
# WRITER_CHECK_SECONDS earlier (0 disables the check).
WRITER_CHECK_SECONDS = float(os.getenv("QUANTNIFTY_WRITER_CHECK_SECONDS", "600"))
WRITER_EXIT_PCT = float(os.getenv("QUANTNIFTY_WRITER_EXIT_PCT", "2"))


def _f(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _direction(value: Any) -> str:
    return str(value or "").strip().upper()


def _row_key(row: dict[str, Any]) -> tuple[str, float, str]:
    return (
        str(row.get("security_id") or ""),
        _f(row.get("strike")),
        _direction(row.get("side") or row.get("option_type")),
    )


def _find_leg(snapshot: dict[str, Any], current: dict[str, Any]) -> dict[str, Any] | None:
    key = _row_key(current)
    for row in snapshot.get("option_chain") or []:
        if isinstance(row, dict) and _row_key(row) == key:
            return row
    return None


def _option_response(
    snapshot: dict[str, Any],
    previous: dict[str, Any] | None,
    direction: str,
) -> tuple[bool, float | None]:
    selections = snapshot.get("strike_selection") or []
    if isinstance(selections, dict):
        selections = selections.get("candidates") or selections.get("strikes") or []
    wanted = "CE" if direction == "BULLISH" else "PE"
    candidate = next(
        (
            row for row in selections
            if isinstance(row, dict)
            and _direction(row.get("side") or row.get("option_type")) == wanted
        ),
        None,
    )
    if not candidate or not isinstance(previous, dict):
        return False, None
    current = _find_leg(snapshot, candidate)
    if not current:
        return False, None
    previous_leg = _find_leg(previous, candidate)
    if not previous_leg:
        return False, None
    current_price = _f(current.get("last_price"))
    previous_price = _f(previous_leg.get("last_price"))
    if current_price <= 0 or previous_price <= 0:
        return False, None
    change_pct = (current_price - previous_price) / previous_price * 100.0
    return (change_pct > 0.0), round(change_pct, 3)


def writer_defense_pct() -> float:
    """OI build-up (%) at the broken strike that marks the level as defended.

    0 or a negative value turns the check off.
    """
    raw = os.getenv("QUANTNIFTY_WRITER_DEFENSE_PCT")
    try:
        return float(raw) if raw is not None and raw.strip() else WRITER_DEFENSE_PCT
    except ValueError:
        return WRITER_DEFENSE_PCT


def _strike_row(snapshot: dict[str, Any] | None, strike: float, side: str) -> dict[str, Any]:
    for row in (snapshot or {}).get("option_chain") or []:
        if not isinstance(row, dict):
            continue
        row_side = str(row.get("side") or row.get("option_type") or "").upper()
        if row_side == side and abs(_f(row.get("strike")) - strike) < 0.01:
            return row
    return {}


def _writer_defense(
    snapshot: dict[str, Any],
    previous: dict[str, Any] | None,
    direction: str,
    level: float,
) -> dict[str, Any]:
    """Are option writers defending the level that price just broke?

    A real breakdown sees put writers at the broken support cover or stand
    aside. Rising OI on its own is ambiguous: OI up with premium up is long
    build-up (buyers, which confirms the break). OI up while that option's
    premium does NOT rise, even though price is trading through the level in
    its favour, is short build-up: writers selling into the move and defending
    the level, so the break is likely false. The same applies to call writers
    on a bullish breakout.
    """
    threshold = writer_defense_pct()
    side = "PE" if direction == "BEARISH" else "CE"
    result: dict[str, Any] = {"side": side, "strike": None, "oi_change_pct": None, "threshold_pct": threshold, "defending": False}
    if threshold <= 0 or level <= 0:
        return result
    strikes = sorted({
        _f(row.get("strike"))
        for row in (snapshot.get("option_chain") or [])
        if isinstance(row, dict) and _f(row.get("strike")) > 0
    })
    if not strikes:
        return result
    strike = min(strikes, key=lambda k: abs(k - level))
    current_row = _strike_row(snapshot, strike, side)
    previous_row = _strike_row(previous, strike, side)
    current_oi, previous_oi = _f(current_row.get("oi")), _f(previous_row.get("oi"))
    current_premium, previous_premium = _f(current_row.get("last_price")), _f(previous_row.get("last_price"))
    result["strike"] = strike
    if previous_oi <= 0 or current_oi <= 0 or previous_premium <= 0 or current_premium <= 0:
        return result
    change_pct = (current_oi - previous_oi) / previous_oi * 100.0
    premium_change_pct = (current_premium - previous_premium) / previous_premium * 100.0
    result["oi_change_pct"] = round(change_pct, 3)
    result["premium_change_pct"] = round(premium_change_pct, 3)
    result["defending"] = change_pct >= threshold and premium_change_pct <= 0.0
    return result


def trade_confirmation(
    snapshot: dict[str, Any],
    previous: dict[str, Any] | None,
    signal: dict[str, Any],
    strategy: str,
) -> dict[str, Any]:
    direction = _direction(signal.get("direction"))
    strategy = str(strategy or "").strip().lower()
    spot = _f(snapshot.get("spot"))
    prev_spot = _f((previous or {}).get("spot"))
    expected_move = _f((snapshot.get("expected_move") or {}).get("move"))

    if direction not in DIRECTIONS:
        return {
            "status": "NO_DIRECTION",
            "confirmed": False,
            "take_trade": False,
            "direction": direction,
            "strategy": strategy,
            "score": 0,
            "required": 4,
            "gates": {},
            "reasons": ["direction_required"],
        }

    if strategy in {"standby", "range"}:
        return {
            "status": "NOT_APPLICABLE",
            "confirmed": False,
            "take_trade": False,
            "direction": direction,
            "strategy": strategy,
            "score": 0,
            "required": 4,
            "gates": {"strategy_entry": False},
            "reasons": ["strategy_does_not_open_directional_trade"],
        }

    if strategy == "cas_reentry":
        return {
            "status": "CONFIRMED",
            "confirmed": True,
            "take_trade": True,
            "direction": direction,
            "strategy": strategy,
            "score": 100,
            "required": 0,
            "gates": {"cas_confirmation": True},
            "reasons": ["existing_cas_confirmation_is_authoritative"],
        }

    if not previous or spot <= 0 or prev_spot <= 0:
        return {
            "status": "SETUP",
            "confirmed": False,
            "take_trade": False,
            "direction": direction,
            "strategy": strategy,
            "score": 0,
            "required": 4,
            "gates": {"previous_snapshot": False},
            "reasons": ["previous_snapshot_required"],
        }

    move_points = abs(spot - prev_spot)
    min_displacement = max(8.0, min(25.0, expected_move * 0.07 if expected_move > 0 else 12.0))
    displacement = move_points >= min_displacement

    # Freeze the trigger level from the previous snapshot. Using the current
    # support/resistance can let the level move with price and manufacture a
    # break after the fact.
    previous_support = _f((previous or {}).get("support"))
    previous_resistance = _f((previous or {}).get("resistance"))
    if direction == "BULLISH":
        level = previous_resistance
        level_break = level > 0 and prev_spot < level and spot >= level
    else:
        level = previous_support
        level_break = level > 0 and prev_spot > level and spot <= level

    previous_bias = _direction(previous.get("bias"))
    current_bias = _direction(snapshot.get("bias"))
    persistence = current_bias == direction and previous_bias == direction

    pre = snapshot.get("intelligence") if isinstance(snapshot.get("intelligence"), dict) else {}
    oi = signal.get("oi_flow") if isinstance(signal.get("oi_flow"), dict) else {}
    dealer = signal.get("dealer") if isinstance(signal.get("dealer"), dict) else {}
    flow_confirmed = _direction(oi.get("bias")) == direction
    dealer_confirmed = _direction(dealer.get("delta_pressure")) == direction and _direction(dealer.get("alignment")) == "CONFIRMED"

    # Option-chain volume is cumulative. Compare the selected directional
    # contract instead of summing the whole chain across a short poll interval.
    selections = snapshot.get("strike_selection") or []
    if isinstance(selections, dict):
        selections = selections.get("candidates") or selections.get("strikes") or []
    wanted = "CE" if direction == "BULLISH" else "PE"
    volume_candidate = next(
        (
            row for row in selections
            if isinstance(row, dict)
            and _direction(row.get("side") or row.get("option_type")) == wanted
        ),
        None,
    )
    current_leg = _find_leg(snapshot, volume_candidate) if isinstance(volume_candidate, dict) else None
    previous_leg = _find_leg(previous, volume_candidate) if isinstance(volume_candidate, dict) else None
    previous_volume = _f((previous_leg or {}).get("volume"))
    current_volume = _f((current_leg or {}).get("volume"))
    volume_change = (
        (current_volume - previous_volume) / previous_volume * 100.0
        if previous_volume > 0
        else 0.0
    )
    # A meaningful selected-contract increase is sufficient for volume
    # participation. Premium response remains an independent alternative.
    volume_confirmed = (
        current_volume > previous_volume
        and (volume_change >= 1.0 or current_volume - previous_volume >= 1000.0)
    )

    premium_confirmed, premium_change = _option_response(snapshot, previous, direction)

    supporting = sum(
        1 for value in (displacement, persistence, volume_confirmed, flow_confirmed, dealer_confirmed, premium_confirmed)
        if value
    )
    # A directional trade is never released from a setup solely because the
    # thesis is strong. A real price-level break AND the minimum displacement
    # are mandatory; three additional independent confirmations are required.
    # This keeps the status/reasons contract coherent: INSUFFICIENT_DISPLACEMENT
    # can never coexist with TAKE_TRADE.
    confirmed = level_break and displacement and supporting >= 4
    writer_defense = _writer_defense(snapshot, previous, direction, level) if level_break else {"defending": False}
    writers_clear = not writer_defense.get("defending")
    take_trade = (
        confirmed
        and persistence
        and (volume_confirmed or premium_confirmed)
        and (flow_confirmed or dealer_confirmed)
        and writers_clear
    )

    reasons: list[str] = []
    if not level_break:
        reasons.append("KEY_LEVEL_NOT_BROKEN")
    if not displacement:
        reasons.append("INSUFFICIENT_DISPLACEMENT")
    if not persistence:
        reasons.append("DIRECTION_NOT_PERSISTENT")
    if not volume_confirmed:
        reasons.append("VOLUME_NOT_EXPANDED")
    if not flow_confirmed:
        reasons.append("OI_FLOW_NOT_CONFIRMED")
    if not dealer_confirmed:
        reasons.append("DEALER_PRESSURE_NOT_CONFIRMED")
    if not premium_confirmed:
        reasons.append("OPTION_PREMIUM_NOT_RESPONDING")
    if not writers_clear:
        reasons.append("BROKEN_LEVEL_WRITERS_DEFENDING")

    status = "TAKE_TRADE" if take_trade else "CONFIRMED" if confirmed else "SETUP"
    return {
        "status": status,
        "confirmed": confirmed,
        "take_trade": take_trade,
        "direction": direction,
        "strategy": strategy,
        "score": supporting,
        "required": 4,
        "gates": {
            "key_level_break": level_break,
            "displacement": displacement,
            "direction_persistence": persistence,
            "volume_expansion": volume_confirmed,
            "oi_flow": flow_confirmed,
            "dealer_pressure": dealer_confirmed,
            "option_premium_response": premium_confirmed,
            "writers_not_defending": writers_clear,
        },
        "writer_defense": writer_defense,
        "level": round(level, 2) if level > 0 else None,
        "spot": round(spot, 4),
        "previous_spot": round(prev_spot, 4),
        "move_points": round(move_points, 4),
        "minimum_displacement_points": round(min_displacement, 4),
        "volume_change_pct": round(volume_change, 3),
        "option_premium_change_pct": premium_change,
        "reasons": reasons,
        "method": "LEVEL_BREAK_PLUS_INDEPENDENT_CONFIRMATIONS",
    }


def _strike_oi(snapshot: dict[str, Any] | None, side: str, strike: float) -> float | None:
    rows = (snapshot or {}).get("option_chain") or (snapshot or {}).get("rows") or []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("side") or row.get("option_type") or "").upper() == side and _f(row.get("strike")) == strike:
            oi = _f(row.get("oi"))
            return oi if oi > 0 else None
    return None


def writers_leaving(
    snapshot: dict[str, Any],
    reference: dict[str, Any] | None,
    direction: str,
    level: float | None,
    min_exit_pct: float = WRITER_EXIT_PCT,
) -> dict[str, Any]:
    """Are the writers who defended the broken level leaving it?

    Bearish break of support: put OI at the support strike must have fallen by at
    least ``min_exit_pct`` since ``reference``. Bullish break of resistance: call
    OI at that strike must have fallen. Fails closed without a reference snapshot.
    """
    direction = _direction(direction)
    level = _f(level)
    defender = "PE" if direction == "BEARISH" else "CE"
    other = "CE" if defender == "PE" else "PE"
    out: dict[str, Any] = {"level": level or None, "defender_side": defender, "min_exit_pct": min_exit_pct}
    if direction not in DIRECTIONS or level <= 0:
        return {**out, "passed": False, "reason": "NO_LEVEL"}
    if not isinstance(reference, dict):
        return {**out, "passed": False, "reason": "WRITER_HISTORY_REQUIRED"}
    now, then = _strike_oi(snapshot, defender, level), _strike_oi(reference, defender, level)
    other_now, other_then = _strike_oi(snapshot, other, level), _strike_oi(reference, other, level)
    change = round((now - then) / then * 100.0, 2) if now is not None and then else None
    other_change = round((other_now - other_then) / other_then * 100.0, 2) if other_now is not None and other_then else None
    out.update(defender_oi_change_pct=change, other_side_oi_change_pct=other_change, reference_timestamp=reference.get("timestamp"))
    if change is None:
        return {**out, "passed": False, "reason": "WRITER_OI_UNAVAILABLE"}
    if change > -min_exit_pct:
        return {**out, "passed": False, "reason": "WRITERS_STILL_DEFENDING_LEVEL"}
    return {**out, "passed": True, "reason": "WRITERS_LEAVING_LEVEL"}


def trade_confirmation_with_slow_break(
    snapshot: dict[str, Any],
    previous: dict[str, Any] | None,
    slow_previous: dict[str, Any] | None,
    signal: dict[str, Any],
    strategy: str,
    writer_reference: dict[str, Any] | None = None,
    writer_check: bool = False,
) -> dict[str, Any]:
    """Fast or slow level-break confirmation, then (when ``writer_check``) the
    writers-leaving check at the broken level against ``writer_reference``."""
    result = _fast_or_slow(snapshot, previous, slow_previous, signal, strategy)
    if not writer_check or not result.get("take_trade"):
        return result
    check = writers_leaving(snapshot, writer_reference, result.get("direction"), result.get("level"))
    result["writer_check"] = check
    if not check["passed"]:
        result["take_trade"] = False
        result["status"] = "CONFIRMED"
        result["reasons"] = list(result.get("reasons") or []) + [check["reason"]]
    return result


def _fast_or_slow(
    snapshot: dict[str, Any],
    previous: dict[str, Any] | None,
    slow_previous: dict[str, Any] | None,
    signal: dict[str, Any],
    strategy: str,
) -> dict[str, Any]:
    """Fast confirmation first; if it does not take the trade, try a slow break.

    The slow break runs the very same checks (level break, minimum displacement,
    persistence, volume or premium, OI flow or dealer) against a snapshot from a
    longer lookback, so a steady grind through a level over a few minutes can
    qualify even when no single minute moved far enough. Nothing is relaxed:
    only the comparison window is longer.
    """
    fast = trade_confirmation(snapshot, previous, signal, strategy)
    fast["window"] = "FAST"
    if fast.get("take_trade") or not isinstance(slow_previous, dict) or slow_previous is previous:
        return fast
    if fast.get("status") in {"NO_DIRECTION", "NOT_APPLICABLE"} or fast.get("strategy") == "cas_reentry":
        return fast
    slow = trade_confirmation(snapshot, slow_previous, signal, strategy)
    if slow.get("take_trade") and not (slow.get("gates") or {}).get("dealer_pressure"):
        # A slow grind through a level that the fast window rejected needs
        # dealer pressure behind it; without it the break is too often a
        # liquidity sweep that snaps back (e.g. 18-Dec-2026 09:20 25,600 PE).
        slow["take_trade"] = False
        slow["status"] = "CONFIRMED"
        slow["reasons"] = list(slow.get("reasons") or []) + ["SLOW_BREAK_REQUIRES_DEALER_PRESSURE"]
    if slow.get("take_trade"):
        slow["window"] = "SLOW"
        slow["method"] = "SLOW_BREAK_PLUS_INDEPENDENT_CONFIRMATIONS"
        slow["fast_window_reasons"] = fast.get("reasons") or []
        return slow
    fast["slow_window"] = {
        "status": slow.get("status"),
        "score": slow.get("score"),
        "gates": slow.get("gates"),
        "move_points": slow.get("move_points"),
        "previous_spot": slow.get("previous_spot"),
        "reasons": slow.get("reasons") or [],
    }
    return fast
