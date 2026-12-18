"""Replay recorded snapshots through the *live* paper-trading rules.

The classic backtest (backtest.run_backtest) is a research model: fill at the
next bar, spot-percentage exits and no daily caps. This replay instead runs the
exact live pipeline on each snapshot in time order:

    decide_tick (same confirmation lookback as live)
    -> LivePaperManager.process (one lot, 65 by default, one position, no daily cap unless set,
       5-minute re-entry cooldown, session/cash windows, delta-premium stop and
       target, in-trade reversal guard, 15:29 session close)

Everything is written to an in-memory store (learning_store.isolated_store),
so a replay never reads or changes the live journal, locks or kill switch and
historical recordings never seed live Adaptive memory. Fills use the quote in
the same snapshot as the decision, exactly as the live paper engine does; no
later snapshot is ever consulted for an entry or exit.
"""
from __future__ import annotations

from typing import Any

from quantnifty.backtest import BacktestConfig, _canonical_backtest_input, _cost, _is_market_session, _timestamp
from quantnifty.learning_store import isolated_store, trading_day
from quantnifty.live_paper_manager import DEFAULT_NIFTY_LOT_SIZE, LivePaperManager
from quantnifty.market_brain import decide_tick
from quantnifty.level_reaction import BOUNCE_WINDOW_SECONDS
from quantnifty.snapshot_history import SnapshotHistory
from quantnifty.market_data import analytics
from quantnifty.oi_baseline import SessionOIBaseline
from quantnifty.vwap_trend import FuturesVWAP, vwap_trend
from quantnifty.range_condor import RangeCondorBook
from quantnifty.paper_entry_gate import max_daily_trades

_DROP = ("intelligence", "intelligence_contract", "provider_stale", "provider_unchanged_seconds")


def rebase_snapshot(snapshot: dict[str, Any], baseline: SessionOIBaseline) -> dict[str, Any]:
    """Recompute analytics with OI change measured from the session's first snapshot,
    exactly as the live engine now does (the provider's previous_oi is a last-tick value)."""
    rows = snapshot.get("option_chain")
    spot = snapshot.get("spot")
    stamp = snapshot.get("timestamp")
    if not rows or not spot or not stamp:
        return snapshot
    day = trading_day(str(stamp)) or ""
    try:
        fresh = analytics(float(spot), baseline.apply(day, list(rows), str(stamp)), snapshot.get("expiry"))
    except (KeyError, TypeError, ValueError):
        return snapshot  # rows without the live provider fields (e.g. imported CSVs) are replayed as stored
    for key in ("timestamp", "expiry", "data_integrity", "source", "provenance"):
        if key in snapshot:
            fresh[key] = snapshot[key]
    fresh["oi_baseline"] = baseline.describe()
    return fresh


def run_paper_replay(snapshots: list[dict[str, Any]], strategy: str = "adaptive", config: BacktestConfig | None = None, lookback_seconds: float | None = None, slow_break_seconds: float | None = None, futures_candles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """``futures_candles``: optional NIFTY futures 1-minute candles ({ts, o, c, v}) for the
    VWAP trend entry. Without them that entry stays off, as in recordings made before it."""
    cfg = config or BacktestConfig()
    mode = strategy.strip().lower()
    if mode not in {"directional", "gamma_blast", "adaptive"}:
        raise ValueError("strategy must be directional, gamma_blast, or adaptive")
    ordered = [s for s in _canonical_backtest_input(snapshots) if _is_market_session(s)]
    history = SnapshotHistory(lookback_seconds) if lookback_seconds else SnapshotHistory()
    trades: list[dict[str, Any]] = []
    actions: dict[str, int] = {}
    blocked_reasons: dict[str, int] = {}
    baseline = SessionOIBaseline()
    open_trade: dict[str, Any] | None = None
    last_snapshot: dict[str, Any] | None = None
    trackers = _futures_trackers(futures_candles)
    with isolated_store():
        manager = LivePaperManager()
        condor = RangeCondorBook()
        range_trades: list[dict[str, Any]] = []
        for raw in ordered:
            snapshot = rebase_snapshot({k: v for k, v in raw.items() if k not in _DROP}, baseline)
            previous = history.previous_for(snapshot)
            slow_previous = history.slow_previous_for(snapshot) if slow_break_seconds is None else history.slow_previous_for(snapshot, slow_break_seconds)
            level_window = history.window(snapshot, BOUNCE_WINDOW_SECONDS)
            trend = None
            tracker = trackers.get(trading_day(str(snapshot.get("timestamp") or "")) or "")
            if tracker is not None:
                trend = vwap_trend(tracker.completed_before(snapshot.get("timestamp")), snapshot.get("timestamp"), snapshot.get("spot"))
            intelligence, decision = decide_tick(snapshot, previous, "REPLAY", strategy=mode, slow_previous=slow_previous, level_window=level_window, vwap_trend=trend, writer_previous=history.writer_previous_for(snapshot), writer_check=True)
            snapshot["intelligence"] = intelligence
            history.add(snapshot)
            action = str(decision.get("decision_action") or decision.get("status") or "NO_TRADE")
            actions[action] = actions.get(action, 0) + 1
            result = manager.process(snapshot, decision)
            condor_state = condor.process(snapshot)
            if condor_state.get("status") == "CLOSED":
                range_trades.append(condor_state["trade"])
            last_snapshot = snapshot
            if result.get("status") == "NO_TRADE" and action == "TAKE_TRADE":
                # Approved by the engine but refused by the live paper rules
                # (daily cap, cooldown, session window, missing quote).
                blocked_reasons[str(result.get("reason"))] = blocked_reasons.get(str(result.get("reason")), 0) + 1
            outcome = result.get("outcome") if result.get("status") == "CLOSED" else None
            if isinstance(outcome, dict):
                trades.append(_trade_row(outcome, cfg))
        open_at_end = manager.active is not None
        if open_at_end and last_snapshot is not None:
            view = manager._trade_view(last_snapshot)
            instrument = view.get("instrument") if isinstance(view.get("instrument"), dict) else {}
            open_trade = {
                "trade_id": view.get("trade_id"), "entry_timestamp": view.get("entry_timestamp"), "mark_timestamp": view.get("mark_timestamp"),
                "direction": view.get("direction"), "strategy": view.get("strategy"), "strike": instrument.get("strike"), "side": instrument.get("side"),
                "entry_spot": view.get("entry_spot"), "current_spot": view.get("current_spot"), "entry_price": view.get("entry_price"),
                "mark_price": view.get("mark_price"), "unrealized_pnl": view.get("unrealized_pnl"),
            }
    gross = sum(t["gross_pnl"] for t in trades)
    net = sum(t["net_pnl"] for t in trades)
    wins = [t for t in trades if t["net_pnl"] > 0]
    by_day: dict[str, int] = {}
    for t in trades:
        by_day[t["day"]] = by_day.get(t["day"], 0) + 1
    return {
        "status": "OK" if ordered else "INSUFFICIENT_DATA",
        "mode": "READ_ONLY_PAPER_REPLAY",
        "strategy": mode,
        "rules": f"live paper rules: 1 lot of {DEFAULT_NIFTY_LOT_SIZE}, one position, daily cap {max_daily_trades() or 'none'}, 5 min cooldown, delta-premium SL/target, reversal guard, 15:29 close",
        "lookahead_free": True,
        "observations": len(ordered),
        "decision_actions": actions,
        "approved_but_refused_by_paper_rules": blocked_reasons,
        "open_position_at_end": open_at_end,
        "open_trade": open_trade,
        "metrics": {
            "trades": len(trades),
            "wins": len(wins),
            "win_rate_pct": round(len(wins) / len(trades) * 100, 2) if trades else 0.0,
            "gross_pnl": round(gross, 2),
            "costs": round(gross - net, 2),
            "net_pnl": round(net, 2),
            "max_trades_in_a_day": max(by_day.values()) if by_day else 0,
        },
        "cost_model": {"slippage_bps": cfg.slippage_bps, "fixed_cost_per_side": cfg.fixed_cost},
        "trades": trades,
        "range_trades": range_trades,
        "range_net_pnl": round(sum(float(t.get("net_pnl") or 0) for t in range_trades), 2),
        "orders_placed": 0,
        "trading_enabled": False,
    }


def _futures_trackers(candles: list[dict[str, Any]] | None) -> dict[str, FuturesVWAP]:
    """One VWAP tracker per IST day, built from the whole day's candles. Only bars
    completed before each snapshot are read, so this is still look-ahead free."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    trackers: dict[str, FuturesVWAP] = {}
    for candle in sorted((c for c in candles or [] if isinstance(c, dict)), key=lambda c: float(c.get("ts") or 0)):
        try:
            stamp = datetime.fromtimestamp(float(candle["ts"]), ist)
        except (KeyError, TypeError, ValueError):
            continue
        day = stamp.date().isoformat()
        trackers.setdefault(day, FuturesVWAP()).add_candle(stamp, float(candle.get("o") or 0), float(candle.get("c") or 0), float(candle.get("v") or 0))
    return trackers


def _trade_row(outcome: dict[str, Any], cfg: BacktestConfig) -> dict[str, Any]:
    qty = int(outcome.get("quantity") or 0)
    entry = float(outcome.get("entry_price") or 0); exit_price = float(outcome.get("exit_price") or 0)
    gross = float(outcome.get("realized_pnl") or 0)
    costs = _cost(entry, qty, cfg.slippage_bps, cfg.fixed_cost) + _cost(exit_price, qty, cfg.slippage_bps, cfg.fixed_cost)
    instrument = outcome.get("instrument") if isinstance(outcome.get("instrument"), dict) else {}
    entry_ts = outcome.get("entry_timestamp")
    dt = _timestamp({"timestamp": entry_ts})
    return {
        "trade_id": outcome.get("trade_id"), "day": outcome.get("day") or (dt.date().isoformat() if dt else ""),
        "entry_timestamp": entry_ts, "exit_timestamp": outcome.get("exit_timestamp"),
        "direction": outcome.get("direction"), "strategy": outcome.get("strategy"),
        "strike": instrument.get("strike"), "side": instrument.get("side") or instrument.get("option_type"),
        "entry_spot": outcome.get("entry_spot"), "exit_spot": outcome.get("exit_spot"),
        "entry_price": entry, "exit_price": exit_price, "quantity": qty,
        "exit_reason": outcome.get("exit_reason"), "gross_pnl": round(gross, 2), "costs": round(costs, 2), "net_pnl": round(gross - costs, 2),
    }
