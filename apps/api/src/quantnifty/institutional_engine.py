from __future__ import annotations

from typing import Any

from quantnifty.decision_validation import validate_decision, validate_snapshot
from quantnifty.research_brain import adaptive_exit_state, strategy_selector
from quantnifty.session_policy import session_decision_policy
from quantnifty.strike_selector import select_strikes
from quantnifty.trade_level_engine import derive_trade_levels
from quantnifty.level_reaction import STRATEGY as LEVEL_BOUNCE, level_reaction, level_reaction_signal
from quantnifty.vwap_trend import STRATEGY as VWAP_TREND, vwap_trend_signal
from quantnifty.trade_confirmation_engine import WRITER_CHECK_SECONDS, trade_confirmation, trade_confirmation_with_slow_break


# Dealer delta within this share of gross |delta| x OI is treated as NEUTRAL.
DEX_NEUTRAL_BAND = 0.05


def _f(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _pct(a: float, b: float) -> float:
    return (a - b) / abs(b) * 100.0 if b else 0.0


def gamma_flip_detector(data: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    spot = _f(data.get("spot")); flip = data.get("gamma_flip"); prev = previous or {}; prev_spot = _f(prev.get("spot")); prev_flip = prev.get("gamma_flip")
    distance = None if flip is None else spot - _f(flip); prev_distance = None if prev_flip is None else prev_spot - _f(prev_flip)
    regime = "POSITIVE_GAMMA" if distance is not None and distance > 0 else "NEGATIVE_GAMMA" if distance is not None else "UNKNOWN"
    crossed = bool(distance is not None and prev_distance is not None and distance * prev_distance < 0)
    return {"gamma_flip": flip, "distance_points": None if distance is None else round(distance, 2), "regime": regime, "crossed": crossed, "transition": "NEGATIVE_TO_POSITIVE" if crossed and distance > 0 else "POSITIVE_TO_NEGATIVE" if crossed else None}


def gamma_sign(regime: Any) -> str:
    """Normalise gamma regime labels to POSITIVE / NEGATIVE / UNKNOWN.

    ``gamma_flip_detector`` reports POSITIVE_GAMMA / NEGATIVE_GAMMA while the
    dealer engine reports POSITIVE / NEGATIVE. Gates compare through this helper
    so both spellings mean the same thing.
    """
    value = str(regime or "").upper()
    if value in {"POSITIVE", "POSITIVE_GAMMA"}:
        return "POSITIVE"
    if value in {"NEGATIVE", "NEGATIVE_GAMMA"}:
        return "NEGATIVE"
    return "UNKNOWN"


# Directional meaning of each OI flow label for the underlying, by option side.
# Call long build-up / short covering is bullish; for puts the same activity is bearish.
_FLOW_DIRECTION = {
    "CE": {"LONG_BUILDUP": "BULLISH", "SHORT_COVERING": "BULLISH", "SHORT_BUILDUP": "BEARISH", "LONG_UNWINDING": "BEARISH"},
    "PE": {"LONG_BUILDUP": "BEARISH", "SHORT_COVERING": "BEARISH", "SHORT_BUILDUP": "BULLISH", "LONG_UNWINDING": "BULLISH"},
}


def _flow_label(row: dict[str, Any]) -> str:
    oi = _f(row.get("oi")); prev_oi = _f(row.get("previous_oi")); price = _f(row.get("last_price")); prev_price = _f(row.get("previous_close")); doi = oi - prev_oi; dp = price - prev_price
    if abs(doi) < max(1.0, abs(oi) * .002): return "NEUTRAL"
    if dp > 0 and doi > 0: return "LONG_BUILDUP"
    if dp < 0 and doi > 0: return "SHORT_BUILDUP"
    if dp > 0 and doi < 0: return "SHORT_COVERING"
    if dp < 0 and doi < 0: return "LONG_UNWINDING"
    return "NEUTRAL"


def oi_flow_analyzer(data: dict[str, Any]) -> dict[str, Any]:
    counts = {}; notional = {}; by_side = {"CE": {}, "PE": {}}; directional = {"BULLISH": 0.0, "BEARISH": 0.0}
    for r in data.get("option_chain") or []:
        flow = _flow_label(r); counts[flow] = counts.get(flow, 0) + 1; side = str(r.get("side") or r.get("option_type") or "").upper(); doi = _f(r.get("oi")) - _f(r.get("previous_oi")); weight = abs(doi) * max(_f(r.get("last_price")), 1.0); notional[flow] = notional.get(flow, 0) + weight
        if side in by_side: by_side[side][flow] = by_side[side].get(flow, 0) + weight
        meaning = _FLOW_DIRECTION.get(side, {}).get(flow)
        if meaning: directional[meaning] += weight
    recorded = str(data.get("recorded_oi_flow_bias") or "").upper()
    if recorded in {"BULLISH", "BEARISH", "NEUTRAL"}: bias = recorded
    else:
        bull = directional["BULLISH"]; bear = directional["BEARISH"]; bias = "BULLISH" if bull > bear * 1.15 else "BEARISH" if bear > bull * 1.15 else "NEUTRAL"
    return {"dominant_flow": max(notional, key=notional.get) if notional else "NEUTRAL", "bias": bias, "counts": counts, "notional": {k: round(v, 2) for k, v in notional.items()}, "by_side": by_side, "directional_notional": {k: round(v, 2) for k, v in directional.items()}}


def volatility_engine(data: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    prev = previous or {}; iv = _f(data.get("atm_iv")); piv = _f(prev.get("atm_iv")); skew = data.get("iv_skew"); pskew = prev.get("iv_skew"); em = _f((data.get("expected_move") or {}).get("move")); pem = _f((prev.get("expected_move") or {}).get("move")); iv_change = _pct(iv, piv) if piv else 0; em_change = _pct(em, pem) if pem else 0; regime = "VOL_EXPANSION" if iv_change >= 8 or em_change >= 8 else "VOL_CONTRACTION" if iv_change <= -8 or em_change <= -8 else "VOL_STABLE"
    return {"regime": regime, "atm_iv": iv, "iv_change_pct": round(iv_change, 2), "iv_skew": skew, "skew_change": None if skew is None or pskew is None else round(_f(skew) - _f(pskew), 3), "expected_move": em, "expected_move_change_pct": round(em_change, 2)}


def dealer_position_engine(data: dict[str, Any], oi: dict[str, Any], volatility: dict[str, Any]) -> dict[str, Any]:
    gex = _f(data.get("gex")); dex = _f(data.get("dex")); vanna = _f(data.get("vanna_proxy")); flow = oi.get("bias", "NEUTRAL"); gamma_regime = "POSITIVE" if gex > 0 else "NEGATIVE" if gex < 0 else "NEUTRAL"; gross = _f(data.get("dex_gross")); band = gross * DEX_NEUTRAL_BAND if gross > 0 else 0.0; pressure = "BULLISH" if dex > band else "BEARISH" if dex < -band else "NEUTRAL"; alignment = "CONFIRMED" if flow == pressure and flow != "NEUTRAL" else "MIXED" if flow == "NEUTRAL" or pressure == "NEUTRAL" else "CONFLICTING"
    return {"gex": gex, "dex": dex, "vanna_proxy": vanna, "gamma_regime": gamma_regime, "delta_pressure": pressure, "oi_flow_bias": flow, "alignment": alignment, "volatility_regime": volatility.get("regime")}


def _mapping(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _canonical_evidence(data: dict[str, Any]) -> dict[str, Any]:
    probability = _mapping(data.get("probability")); technical = _mapping(data.get("technical")); ema = _mapping(technical.get("ema")); rsi = _mapping(technical.get("rsi")); vwap = _mapping(technical.get("vwap")); pcr = _mapping(data.get("pcr")); iv = _mapping(data.get("iv_skew_details")); institutional = _mapping(data.get("recorded_institutional_score"))
    return {"bullish_probability": _f(probability.get("bullish_probability")), "bearish_probability": _f(probability.get("bearish_probability")), "probability_confidence": _f(probability.get("confidence")), "ema_trend": str(ema.get("trend") or "").upper(), "rsi_state": str(rsi.get("state") or "").upper(), "vwap_position": str(vwap.get("position") or vwap.get("status") or "").upper(), "pcr_bias": str(pcr.get("bias") or "").upper(), "pcr_sentiment": str(pcr.get("sentiment") or "").upper(), "iv_bias": str(iv.get("iv_bias") or data.get("iv_bias") or data.get("recorded_iv_bias") or "").upper(), "institutional": institutional}


def institutional_signal(data: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    oi = oi_flow_analyzer(data); vol = volatility_engine(data, previous); gamma = gamma_flip_detector(data, previous); dealer = dealer_position_engine(data, oi, vol); ev = _canonical_evidence(data); raw = {"BULLISH": 0.0, "BEARISH": 0.0, "NEUTRAL": 0.0}; evidence = []; base = str(data.get("bias") or "NEUTRAL").upper()
    if base in raw and base != "NEUTRAL": raw[base] += 20; evidence.append(f"market structure {base}")
    if oi["bias"] in raw and oi["bias"] != "NEUTRAL": raw[oi["bias"]] += 20; evidence.append(f"OI flow {oi['bias']}")
    if dealer["delta_pressure"] in raw and dealer["delta_pressure"] != "NEUTRAL": raw[dealer["delta_pressure"]] += 15; evidence.append(f"dealer delta {dealer['delta_pressure']}")
    if dealer["alignment"] == "CONFIRMED" and oi["bias"] in raw: raw[oi["bias"]] += 10
    elif dealer["alignment"] == "CONFLICTING": raw["NEUTRAL"] += 10
    if ev["bullish_probability"] - ev["bearish_probability"] >= 20: raw["BULLISH"] += min(25, (ev["bullish_probability"] - 50) * .35); evidence.append("historical bullish probability")
    elif ev["bearish_probability"] - ev["bullish_probability"] >= 20: raw["BEARISH"] += min(25, (ev["bearish_probability"] - 50) * .35); evidence.append("historical bearish probability")
    if "BULLISH" in ev["ema_trend"]: raw["BULLISH"] += 10; evidence.append("EMA trend bullish")
    elif "BEARISH" in ev["ema_trend"]: raw["BEARISH"] += 10; evidence.append("EMA trend bearish")
    if ev["vwap_position"] == "ABOVE": raw["BULLISH"] += 5
    elif ev["vwap_position"] == "BELOW": raw["BEARISH"] += 5
    if ev["pcr_bias"] in {"BULLISH", "BEARISH"}: raw[ev["pcr_bias"]] += 5; evidence.append(f"PCR {ev['pcr_bias']}")
    if ev["iv_bias"] in {"BULLISH", "BEARISH"}: raw[ev["iv_bias"]] += 5
    if gamma_sign(gamma["regime"]) == "NEGATIVE" and base in {"BULLISH","BEARISH"}: raw[base] += 5
    winner = max((k for k in raw if k != "NEUTRAL"), key=lambda k: raw[k]); edge = raw[winner] - raw["NEUTRAL"]; confidence = min(99, max(0, 50 + edge * .55)); direction = winner if raw[winner] >= 50 and edge >= 15 else "NEUTRAL"
    if ev["probability_confidence"] >= 70 and abs(ev["bullish_probability"] - ev["bearish_probability"]) >= 35: direction = "BULLISH" if ev["bullish_probability"] > ev["bearish_probability"] else "BEARISH"; confidence = max(confidence, ev["probability_confidence"])
    result = {"direction": direction, "confidence": round(confidence, 1), "scores": {k: round(v, 1) for k, v in raw.items()}, "evidence": evidence, "gamma": gamma, "oi_flow": oi, "volatility": vol, "dealer": dealer, "historical_evidence": ev}
    result["context_alignment"] = _context_alignment(data, result)
    return result


def _context_alignment(data: dict[str, Any], signal: dict[str, Any]) -> dict[str, Any]:
    """Measure independent context agreement before allowing a directional entry.

    The brain may still form a directional thesis, but a thesis that conflicts
    with broader context must wait for confirmation. This targets the observed
    gamma-transition/positive-gamma failure mode without hard-coding one trade.
    """
    direction = str(signal.get("direction") or "NEUTRAL").upper()
    if direction not in {"BULLISH", "BEARISH"}:
        return {"direction": direction, "aligned": 0, "conflicting": 0, "signals": {}, "status": "NO_DIRECTION"}
    oi = signal.get("oi_flow") if isinstance(signal.get("oi_flow"), dict) else {}
    dealer = signal.get("dealer") if isinstance(signal.get("dealer"), dict) else {}
    gamma = signal.get("gamma") if isinstance(signal.get("gamma"), dict) else {}
    market_bias = str(data.get("bias") or "NEUTRAL").upper()
    oi_bias = str(oi.get("bias") or "NEUTRAL").upper()
    delta_pressure = str(dealer.get("delta_pressure") or "NEUTRAL").upper()
    gamma_regime = gamma_sign(gamma.get("regime"))
    signals = {"market_bias": market_bias, "oi_flow": oi_bias, "dealer_delta": delta_pressure, "gamma_regime": gamma_regime}
    aligned = sum(1 for value in (market_bias, oi_bias, delta_pressure) if value == direction)
    conflicting = sum(1 for value in (market_bias, oi_bias, delta_pressure) if value in {"BULLISH", "BEARISH"} and value != direction)
    if gamma_regime == "POSITIVE":
        conflicting += 1
    state = str(((data.get("intelligence") or {}).get("market_state") or {}).get("state") or "").upper()
    transition = state in {"GAMMA_TRANSITION", "POSITIVE_GAMMA_RANGE"} or gamma_regime == "POSITIVE"
    required = 2 if transition else 1
    status = "CONFLICT" if conflicting >= 2 and transition else "ALIGNED" if aligned >= required else "WEAK"
    return {"direction": direction, "aligned": aligned, "conflicting": conflicting, "signals": signals, "transition_context": transition, "required_aligned": required, "status": status}


def _adaptive_signal(data: dict[str, Any], previous: dict[str, Any] | None, signal: dict[str, Any], mode: str = "LIVE") -> dict[str, Any]:
    runtime_data = dict(data); runtime_data["_learning_runtime"] = mode.upper() == "LIVE"
    selection = strategy_selector(runtime_data, previous); preferred = str(selection.get("preferred_direction") or "NEUTRAL").upper(); direction = str(signal.get("direction") or "NEUTRAL").upper(); confidence = _f(signal.get("confidence"))
    if preferred in {"BULLISH", "BEARISH"}:
        if direction == "NEUTRAL": direction = preferred; confidence = max(confidence, _f(selection.get("confidence")))
        elif direction != preferred: direction = "NEUTRAL"
    context = signal.get("context_alignment") if isinstance(signal.get("context_alignment"), dict) else _context_alignment(data, signal)
    selected_strategy = str(selection.get("selected_strategy") or "standby").lower()
    reason = selection["reason"]
    if context.get("status") == "CONFLICT" and selected_strategy not in {"cas_reentry"}:
        direction = "NEUTRAL"
        selected_strategy = "transition"
        reason = "context conflict: wait for directional confirmation"
    adaptive = dict(signal)
    adaptive["direction"] = direction
    adaptive["confidence"] = round(confidence, 1)
    adaptive["context_alignment"] = context
    adaptive["adaptive"] = {"regime": selection["regime"], "selected_strategy": selected_strategy, "preferred_direction": preferred, "readiness_pct": selection["confidence"], "reason": reason, "risk_profile": selection.get("risk_profile", "NORMAL"), "learning": selection.get("learning", {})}
    return adaptive


def risk_engine(data: dict[str, Any], signal: dict[str, Any], strategy: str = "directional", mode: str = "LIVE") -> dict[str, Any]:
    strategy = str(strategy or "directional").lower(); state = ((data.get("intelligence") or {}).get("market_state") or {}).get("state") or ""; input_validation = validate_snapshot(data, mode); context = signal.get("context_alignment") if isinstance(signal.get("context_alignment"), dict) else _context_alignment(data, signal); level_bounce = strategy == "adaptive" and str((signal.get("adaptive") or {}).get("selected_strategy") or "").lower() == LEVEL_BOUNCE and isinstance(data.get("_level_reaction"), dict); trend_entry = strategy == "adaptive" and str((signal.get("adaptive") or {}).get("selected_strategy") or "").lower() == VWAP_TREND and isinstance(data.get("_vwap_trend"), dict)
    confirmation = dict(data["_level_reaction"]) if level_bounce else dict(data["_vwap_trend"]) if trend_entry else trade_confirmation_with_slow_break(data, data.get("_previous_snapshot") if isinstance(data.get("_previous_snapshot"), dict) else None, data.get("_slow_previous_snapshot") if isinstance(data.get("_slow_previous_snapshot"), dict) else None, signal, strategy if strategy != "adaptive" else str((signal.get("adaptive") or {}).get("selected_strategy") or "standby"), writer_reference=data.get("_writer_previous_snapshot") if isinstance(data.get("_writer_previous_snapshot"), dict) else None, writer_check=bool(data.get("_writer_check")) and WRITER_CHECK_SECONDS > 0); gates = {"direction": signal.get("direction") in {"BULLISH","BEARISH"}, "confidence": _f(signal.get("confidence")) >= 60, "liquidity": _f(data.get("liquidity_score")) >= 50, "market_state": state not in {"LIQUIDITY_RISK","COMPRESSION"}, "data_integrity": input_validation["valid"]}
    # Learned guard: in transition/positive-gamma conditions, two or more independent
    # opposing context signals invalidate a directional entry until confirmation arrives.
    # A bounce/rejection is taken against the broad context on purpose; its OI
    # evidence at the wall strike (level_reaction gates) replaces this check.
    # A VWAP trend entry is price-led on purpose: it may disagree with the OI context.
    gates["context_alignment"] = level_bounce or trend_entry or not (signal.get("direction") in {"BULLISH", "BEARISH"} and context.get("transition_context") and int(context.get("conflicting") or 0) >= 2)
    gates["trade_confirmation"] = bool(confirmation.get("take_trade"))
    selected = None
    if strategy == "gamma_blast": gates["gamma_regime"] = gamma_sign(signal.get("gamma", {}).get("regime")) == "NEGATIVE"; gates["volatility"] = signal.get("volatility", {}).get("regime") == "VOL_EXPANSION"
    elif strategy == "adaptive":
        selected = ((signal.get("adaptive") or {}).get("selected_strategy") or "standby").lower()
        if selected == "gamma_blast": gates["gamma_regime"] = gamma_sign(signal.get("gamma", {}).get("regime")) == "NEGATIVE"; gates["volatility"] = signal.get("volatility", {}).get("regime") == "VOL_EXPANSION"
        elif selected == "transition": gates["gamma_transition"] = ((signal.get("adaptive") or {}).get("regime") == "GAMMA_TRANSITION")
        elif selected in {"range","breakout_watch","standby"}: gates["strategy_entry"] = False
        elif selected == "cas_reentry": gates["cas_reentry"] = True
        elif selected == LEVEL_BOUNCE: gates["level_reaction"] = bool(confirmation.get("take_trade"))
        elif selected == VWAP_TREND: gates["vwap_trend"] = bool(confirmation.get("take_trade"))
    reasons = [k for k, ok in gates.items() if not ok]
    return {"strategy": strategy, "mode": mode.upper(), "selected_strategy": selected, "gates": gates, "approved": not reasons, "reasons": reasons, "max_risk_pct": .5 if strategy == "gamma_blast" or selected in {"gamma_blast","early_accumulation"} else 1.0, "context_alignment": context, "confirmation": confirmation}



def execution_plan(data: dict[str, Any], signal: dict[str, Any], risk: dict[str, Any]) -> dict[str, Any]:
    approved = bool(risk.get("approved"))
    direction = str(signal.get("direction") or "NEUTRAL").upper()
    adaptive = signal.get("adaptive") or {}
    selected_strategy = str(adaptive.get("selected_strategy") or risk.get("selected_strategy") or "").lower()
    selections = data.get("strike_selection") or []
    selections = selections.get("candidates") or selections.get("strikes") or [] if isinstance(selections, dict) else selections
    chosen = None
    if selections:
        wanted = "CE" if direction == "BULLISH" else "PE" if direction == "BEARISH" else ""
        if wanted:
            # Directional option selection is strict: never fall back to the opposite side.
            chosen = next(
                (item for item in selections
                 if str(item.get("side") or item.get("option_type") or "").upper() == wanted),
                None,
            )
        else:
            chosen = selections[0]

    levels = derive_trade_levels(data, direction) if direction in {"BULLISH", "BEARISH"} else {
        "source": "UNAVAILABLE", "support": None, "resistance": None,
        "stop_spot": None, "target_spot": None, "stop_points": None,
        "target_points": None, "risk_reward": None,
    }
    if selected_strategy == VWAP_TREND and isinstance(signal.get("vwap_trend"), dict) and direction in {"BULLISH", "BEARISH"}:
        # Fixed spot risk from the trend rule (research: 75-point stop, 3x target).
        trend = signal["vwap_trend"]; spot = _f(data.get("spot")); stop_points = _f(trend.get("stop_points")); target_points = _f(trend.get("target_points"))
        if spot > 0 and stop_points > 0 and target_points > 0:
            sign = 1.0 if direction == "BULLISH" else -1.0
            levels = {**levels, "source": "VWAP_TREND_FIXED_RISK", "stop_points": round(stop_points, 2), "target_points": round(target_points, 2), "risk_reward": round(target_points / stop_points, 2), "stop_spot": round(spot - sign * stop_points, 2), "target_spot": round(spot + sign * target_points, 2)}
    entry = "WAIT_FOR_TRIGGER" if approved else None
    entry_mode = "STANDARD_CONFIRMATION"
    if selected_strategy == "early_accumulation":
        entry = "EARLY_ACCUMULATION_CONFIRMATION"
        entry_mode = "ACCUMULATION_THEN_BREAKOUT_CONFIRMATION"
    if selected_strategy == "cas_reentry":
        entry = "CAS_CONFIRMED_REENTRY"
        entry_mode = "CAS_REENTRY_CONFIRMATION"

    exit_policy = {
        "mode": "ADAPTIVE_EXHAUSTION_TRAIL",
        "initial_stop_pct": .5 if selected_strategy == "early_accumulation" else 1.25,
        "target_rr": 2.0,
        "profit_action": "TRAIL_ON_EXHAUSTION",
        "exit_signals": ["volume_decay", "gamma_reversal", "pressure_failure"],
    }
    return {
        "status": "APPROVED_READ_ONLY" if approved else "BLOCKED",
        "execution_enabled": False,
        "direction": direction,
        "instrument": chosen,
        "entry": entry,
        "entry_mode": entry_mode,
        "stop_points": levels.get("stop_points") if approved else None,
        "target_points": levels.get("target_points") if approved else None,
        "risk_reward": levels.get("risk_reward") if approved else None,
        "stop_spot": levels.get("stop_spot") if approved else None,
        "target_spot": levels.get("target_spot") if approved else None,
        "trade_levels": levels,
        "exit_policy": exit_policy,
        "order_action": "DISABLED",
        "note": "Plan only. No broker order can be submitted by this engine.",
    }


def _decision_strike_selection(data: dict[str, Any], signal: dict[str, Any], requested: str) -> Any:
    """Shortlist contracts for the FINAL direction, not the analytics bias.

    The snapshot's own ``strike_selection`` was built from the first-stage
    analytics bias; when the final direction differs (or the bias is NEUTRAL)
    it holds no contract on the needed side, which silently blocked entries.
    Recorded snapshots without an option chain keep their recorded selection.
    """
    direction = str(signal.get("direction") or "NEUTRAL").upper()
    rows = [r for r in (data.get("option_chain") or []) if isinstance(r, dict)]
    spot = _f(data.get("spot"))
    if direction not in {"BULLISH", "BEARISH"} or not rows or spot <= 0:
        return data.get("strike_selection")
    selected = str((signal.get("adaptive") or {}).get("selected_strategy") or requested or "").lower()
    gamma_blast = selected == "gamma_blast" or requested == "gamma_blast"
    expected = _f((data.get("expected_move") or {}).get("move")) or None
    normalised = [dict(r, side=str(r.get("side") or r.get("option_type") or "").upper()) for r in rows]
    return select_strikes(spot, normalised, direction, gamma_blast=gamma_blast, expected_move=expected)


def final_decision(data: dict[str, Any], previous: dict[str, Any] | None = None, strategy: str = "directional", mode: str = "LIVE") -> dict[str, Any]:
    requested = str(strategy or "directional").strip().lower()
    if requested not in {"directional","gamma_blast","adaptive"}: raise ValueError("strategy must be directional, gamma_blast, or adaptive")
    input_validation = validate_snapshot(data, mode)
    session = session_decision_policy(data, previous)
    signal = institutional_signal(data, previous)
    if requested == "adaptive":
        if session["phase"] == "CAS_REENTRY":
            cas = session["cas"]; signal = dict(signal); signal["direction"] = cas["direction"] if cas["valid"] else "NEUTRAL"; signal["confidence"] = max(_f(signal.get("confidence")), cas["confidence"]) if cas["valid"] else _f(signal.get("confidence")); signal["adaptive"] = {"regime": "CAS_REENTRY", "selected_strategy": "cas_reentry" if cas["valid"] else "standby", "preferred_direction": cas["direction"], "readiness_pct": cas["confidence"], "reason": session["reason"], "risk_profile": "CAS_CONTROLLED", "learning": {"cas_source": cas.get("source"), "cash_strategy": cas.get("strategy")}}
        elif session["phase"] == "NORMAL_ADAPTIVE":
            signal = _adaptive_signal(data, previous, signal, mode)
        else:
            signal = dict(signal); signal["direction"] = "NEUTRAL"; signal["adaptive"] = {"regime": session["phase"], "selected_strategy": "standby", "preferred_direction": "NEUTRAL", "readiness_pct": 0.0, "reason": session["reason"], "risk_profile": "CLOSED"}
    decision_input = dict(data); decision_input["_previous_snapshot"] = previous
    decision_input["strike_selection"] = _decision_strike_selection(data, signal, requested)
    risk = risk_engine(decision_input, signal, requested, mode)
    if requested == "adaptive" and session["phase"] == "NORMAL_ADAPTIVE" and not risk["approved"]:
        # Separate entry: a wall that holds (bounce/rejection), only when the
        # break path did not approve a trade. Never a flip on a mere touch.
        reaction = level_reaction(data, data.get("_level_window"), previous)
        if reaction.get("take_trade"):
            bounce_signal = level_reaction_signal(signal, reaction)
            bounce_input = dict(data); bounce_input["_previous_snapshot"] = previous; bounce_input["_level_reaction"] = reaction
            bounce_input["strike_selection"] = _decision_strike_selection(data, bounce_signal, requested)
            bounce_risk = risk_engine(bounce_input, bounce_signal, requested, mode)
            if bounce_risk["approved"]:
                signal, risk, decision_input = bounce_signal, bounce_risk, bounce_input
            else:
                risk["level_reaction"] = {**bounce_signal["level_reaction"], "blocked_by": bounce_risk.get("reasons") or []}
        else:
            risk["level_reaction"] = {k: reaction.get(k) for k in ("status", "reasons")}
    trend = data.get("_vwap_trend") if isinstance(data.get("_vwap_trend"), dict) else None
    if requested == "adaptive" and session["phase"] == "NORMAL_ADAPTIVE" and not risk["approved"] and trend is not None:
        # Separate entry: trend day, price held a rising (falling) futures VWAP and
        # a pullback to it held. Price-led, so it can disagree with the OI bias.
        if trend.get("take_trade"):
            trend_signal = vwap_trend_signal(signal, trend)
            trend_input = dict(data); trend_input["_previous_snapshot"] = previous
            trend_input["strike_selection"] = _decision_strike_selection(data, trend_signal, requested)
            trend_risk = risk_engine(trend_input, trend_signal, requested, mode)
            if trend_risk["approved"]:
                signal, risk, decision_input = trend_signal, trend_risk, trend_input
            else:
                risk["vwap_trend"] = {**trend_signal["vwap_trend"], "blocked_by": trend_risk.get("reasons") or []}
        else:
            risk["vwap_trend"] = {k: trend.get(k) for k in ("status", "reasons", "trend_side", "vwap", "vwap_slope")}
    risk["session"] = session
    plan = execution_plan(decision_input, signal, risk)
    result = {"signal": signal, "risk": risk, "execution_plan": plan, "strategy": requested, "status": "TRADE_CANDIDATE" if risk["approved"] else "NO_TRADE", "authoritative": "FINAL_DECISION", "trading": "DISABLED", "mode": mode.upper(), "session": session}
    validation = validate_decision(data, result, mode)
    if not input_validation["valid"] and risk["approved"]:
        raise RuntimeError("decision validation failed closed: invalid input was approved")
    result["validation"] = validation
    if not validation["valid"]:
        result["status"] = "NO_TRADE"
        result["risk"] = dict(risk, approved=False, reasons=list(dict.fromkeys([*risk.get("reasons", []), "decision_validation"])))
        result["execution_plan"] = execution_plan(decision_input, result["signal"], result["risk"])
    return result


def replay_signal_stack(snapshots: list[dict[str, Any]], mode: str = "REPLAY", strategy: str = "directional") -> dict[str, Any]:
    results = []; previous = None
    for snap in snapshots:
        result = final_decision(snap, previous, strategy, mode); results.append({"timestamp": snap.get("timestamp"), "spot": snap.get("spot"), "decision": result}); previous = snap
    candidates = sum(r["decision"]["status"] == "TRADE_CANDIDATE" for r in results)
    valid = sum(bool(r["decision"].get("validation", {}).get("valid")) for r in results)
    return {"count": len(results), "trade_candidates": candidates, "no_trade": len(results) - candidates, "valid_decisions": valid, "invalid_decisions": len(results) - valid, "results": results, "signal_neutral": False, "orders_placed": 0, "strategy": strategy}
