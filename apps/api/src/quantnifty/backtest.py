from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, time
from math import sqrt
from statistics import mean, pstdev
from typing import Any
from zoneinfo import ZoneInfo

from quantnifty.live_paper_manager import DEFAULT_NIFTY_LOT_SIZE
from quantnifty.snapshot_history import SnapshotHistory
from quantnifty.institutional_engine import final_decision
from quantnifty.historical import historical_data_status, canonicalize_snapshots
from quantnifty.research_brain import adaptive_exit_state, update_adaptive_memory

IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)


@dataclass(frozen=True)
class BacktestConfig:
    initial_capital: float = 100000.0
    lot_size: int = DEFAULT_NIFTY_LOT_SIZE  # one NIFTY lot, matching the live paper policy
    max_hold_bars: int = 12
    stop_pct: float = 0.0125
    target_pct: float = 0.025
    slippage_bps: float = 5.0
    fixed_cost: float = 40.0


@dataclass(frozen=True)
class Trade:
    entry_index: int
    exit_index: int
    timestamp: str | None
    direction: str
    strategy: str
    strike: float | None
    security_id: str | None
    entry_spot: float
    exit_spot: float
    entry_price: float
    exit_price: float
    quantity: int
    gross_pnl: float
    costs: float
    net_pnl: float
    exit_reason: str
    confidence: float


def _f(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _timestamp(s: dict[str, Any]) -> datetime | None:
    raw = s.get("timestamp")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def _expiry_datetime(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    for fmt in ("%m/%d/%Y %H:%M", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M", "%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=IST)
        except ValueError:
            pass
    return None


def _expiry_date(value: Any) -> str | None:
    dt = _expiry_datetime(value)
    return dt.date().isoformat() if dt else None


def _is_market_session(snapshot: dict[str, Any]) -> bool:
    dt = _timestamp(snapshot)
    if dt is None:
        return False
    local = dt.astimezone(IST)
    return local.weekday() < 5 and MARKET_OPEN <= local.time() <= MARKET_CLOSE


def _find_leg(snapshot: dict[str, Any], instrument: dict[str, Any] | None) -> dict[str, Any] | None:
    if not instrument:
        return None
    rows = snapshot.get("option_chain") or []
    sid = str(instrument.get("security_id") or instrument.get("securityId") or "")
    symbol = str(instrument.get("trading_symbol") or instrument.get("tradingSymbol") or "")
    strike = _f(instrument.get("strike")); side = str(instrument.get("side") or instrument.get("option_type") or "").upper()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if sid and str(row.get("security_id") or "") == sid:
            return row
        if symbol and str(row.get("trading_symbol") or "") == symbol:
            return row
        if not sid and not symbol and strike and abs(_f(row.get("strike")) - strike) < 0.001 and (not side or str(row.get("side") or "").upper() == side):
            return row
    return None


def _mid_or_last(row: dict[str, Any], action: str) -> float:
    bid, ask, last = _f(row.get("bid")), _f(row.get("ask")), _f(row.get("last_price"))
    if action == "BUY":
        return ask if ask > 0 else last if last > 0 else bid
    return bid if bid > 0 else last if last > 0 else ask


def _cost(price: float, qty: int, slippage_bps: float, fixed: float) -> float:
    return abs(price * qty) * slippage_bps / 10000.0 + fixed


def _regime(snapshot: dict[str, Any]) -> str:
    intelligence = snapshot.get("intelligence") or {}; state = (intelligence.get("market_state") or {}).get("state")
    return str(state or snapshot.get("structure") or "UNKNOWN")


def _metrics(trades: list[Trade], initial_capital: float, observations: int) -> dict[str, Any]:
    pnls = [t.net_pnl for t in trades]; wins = [p for p in pnls if p > 0]; losses = [p for p in pnls if p < 0]
    equity = initial_capital; peak = equity; max_dd = 0.0
    for p in pnls:
        equity += p; peak = max(peak, equity); max_dd = max(max_dd, peak - equity)
    gross_profit = sum(wins); gross_loss = abs(sum(losses)); mean_pnl = mean(pnls) if pnls else 0.0
    by_day: dict[str, float] = {}; confidence = [t.confidence for t in trades]
    for t in trades:
        dt = _timestamp({"timestamp": t.timestamp}); key = dt.date().isoformat() if dt else str(t.entry_index); by_day[key] = by_day.get(key, 0.0) + t.net_pnl
    daily = list(by_day.values()); daily_std = pstdev(daily) if len(daily) > 1 else 0.0; sharpe = mean(daily) / daily_std * sqrt(252) if daily_std > 0 else 0.0
    max_win_streak = max_loss_streak = current_win = current_loss = 0
    for p in pnls:
        if p > 0: current_win += 1; current_loss = 0; max_win_streak = max(max_win_streak, current_win)
        elif p < 0: current_loss += 1; current_win = 0; max_loss_streak = max(max_loss_streak, current_loss)
    costs = sum(t.costs for t in trades); gross = sum(t.gross_pnl for t in trades)
    return {"observations": observations, "trades": len(trades), "wins": len(wins), "losses": len(losses), "win_rate_pct": round(len(wins) / len(trades) * 100, 2) if trades else 0.0, "gross_pnl": round(gross, 2), "net_pnl": round(sum(pnls), 2), "costs": round(costs, 2), "cost_drag_pct_of_gross": round(costs / abs(gross) * 100, 2) if gross else 0.0, "profit_factor": round(gross_profit / gross_loss, 3) if gross_loss else (999.0 if gross_profit else 0.0), "expectancy_per_trade": round(mean_pnl, 2), "avg_win": round(mean(wins), 2) if wins else 0.0, "avg_loss": round(mean(losses), 2) if losses else 0.0, "max_drawdown": round(max_dd, 2), "max_drawdown_pct": round(max_dd / initial_capital * 100, 2) if initial_capital else 0.0, "max_consecutive_wins": max_win_streak, "max_consecutive_losses": max_loss_streak, "ending_equity": round(equity, 2), "sharpe_like": round(sharpe, 3), "return_pct": round((equity - initial_capital) / initial_capital * 100, 2) if initial_capital else 0.0, "avg_signal_confidence": round(mean(confidence), 2) if confidence else 0.0}


def _trade_slice(trades: list[Trade], start: int, end: int) -> list[Trade]:
    return [t for t in trades if start <= t.entry_index < end]


def _canonical_backtest_input(snapshots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not snapshots:
        return []
    provenances = {str(s.get("data_integrity") or "UNKNOWN") for s in snapshots if isinstance(s, dict)}
    if provenances == {"RECORDED_HISTORICAL"}: provenance = "RECORDED_HISTORICAL"
    elif provenances == {"LIVE_PROVIDER"}: provenance = "LIVE_PROVIDER"
    else: raise ValueError("mixed or unknown historical data provenance is not allowed")
    return canonicalize_snapshots(snapshots, provenance)


def run_backtest(snapshots: list[dict[str, Any]], strategy: str = "directional", config: BacktestConfig | None = None) -> dict[str, Any]:
    cfg = config or BacktestConfig(); mode = strategy.strip().lower()
    if mode not in {"directional", "gamma_blast", "adaptive"}: raise ValueError("strategy must be directional, gamma_blast, or adaptive")
    canonical = _canonical_backtest_input(snapshots); data_status = historical_data_status(canonical); ordered = [snapshot for snapshot in canonical if _is_market_session(snapshot)]
    if len(ordered) < 2:
        return {"status":"INSUFFICIENT_DATA","strategy":mode,"historical_data":data_status,"session_filter":{"market_hours_only":True,"observations":len(ordered)},"metrics":_metrics([],cfg.initial_capital,len(ordered)),"trades":[],"regimes":{},"split":{}}
    trades: list[Trade] = []; blocked = approved = 0; i = 0; previous = None
    # Same confirmation lookback as the live engine, so replays match live decisions.
    history = SnapshotHistory(); added_upto = 0
    adaptive_memory: dict[str, Any] = {"by_regime": {}, "global": {}, "recent_days": [], "last_direction": None}
    active_day: str | None = None
    day_open_memory: dict[str, Any] = adaptive_memory
    pending_day_trades: list[tuple[dict[str, Any], str, str]] = []

    def flush_day(day: str | None) -> None:
        nonlocal adaptive_memory, pending_day_trades
        if not day:
            return
        for trade_row, regime, selected in pending_day_trades:
            adaptive_memory = update_adaptive_memory(adaptive_memory, trade_row, day, regime, selected)
        pending_day_trades = []

    while i < len(ordered) - 1:
        current_day_dt = _timestamp(ordered[i]); current_day = current_day_dt.astimezone(IST).date().isoformat() if current_day_dt else None
        if mode == "adaptive" and current_day != active_day:
            flush_day(active_day); active_day = current_day; day_open_memory = {"by_regime": {k: dict(v) for k, v in (adaptive_memory.get("by_regime") or {}).items()}, "global": {k: dict(v) for k, v in (adaptive_memory.get("global") or {}).items()}, "recent_days": list(adaptive_memory.get("recent_days") or []), "last_direction": adaptive_memory.get("last_direction")}
        decision_input = dict(ordered[i])
        if mode == "adaptive": decision_input["_adaptive_memory"] = day_open_memory
        while added_upto < i: history.add(ordered[added_upto]); added_upto += 1  # include bars skipped while in a trade
        previous = history.previous_for(ordered[i]); history.add(ordered[i]); added_upto = i + 1
        decision = final_decision(decision_input, previous, mode, "BACKTEST"); risk = decision.get("risk") or {}
        if not risk.get("approved"): blocked += 1; i += 1; continue
        approved += 1; instrument = (decision.get("execution_plan") or {}).get("instrument"); entry_snap = ordered[i + 1]; leg = _find_leg(entry_snap, instrument)
        if not leg: i += 1; continue
        signal = decision.get("signal") or {}; direction = str(signal.get("direction") or "NEUTRAL"); option_side = "CE" if direction == "BULLISH" else "PE" if direction == "BEARISH" else ""
        if option_side and str(leg.get("side") or "").upper() != option_side: i += 1; continue
        entry = _mid_or_last(leg, "BUY"); entry_spot = _f(entry_snap.get("spot"))
        if entry <= 0 or entry_spot <= 0: i += 1; continue
        expiry = _expiry_datetime(entry_snap.get("expiry")); max_j = min(len(ordered) - 1, i + max(1, cfg.max_hold_bars)); exit_j, reason = max_j, "TIME"
        selected = str((signal.get("adaptive") or {}).get("selected_strategy") or risk.get("selected_strategy") or "").lower(); peak_favorable = 0.0
        for j in range(i + 1, max_j + 1):
            ts = _timestamp(ordered[j])
            if expiry and ts and ts.astimezone(IST) > expiry: exit_j, reason = j - 1, "EXPIRY"; break
            spot = _f(ordered[j].get("spot")); favorable = (spot-entry_spot)/entry_spot if direction == "BULLISH" else (entry_spot-spot)/entry_spot; peak_favorable = max(peak_favorable, favorable)
            if mode == "adaptive" and selected == "early_accumulation":
                exit_state = adaptive_exit_state(ordered[j], ordered[j-1] if j else None, direction, entry_spot); trailing = _f(exit_state.get("trailing_stop_pct")) / 100.0
                if favorable <= -0.005: exit_j, reason = j, "ADAPTIVE_STOP"; break
                if exit_state.get("action") == "EXIT": exit_j, reason = j, "ADAPTIVE_EXHAUSTION"; break
                if peak_favorable >= 0.008 and favorable <= peak_favorable - trailing: exit_j, reason = j, "ADAPTIVE_TRAIL"; break
            else:
                if favorable <= -abs(cfg.stop_pct): exit_j, reason = j, "STOP"; break
                if favorable >= abs(cfg.target_pct): exit_j, reason = j, "TARGET"; break
        if exit_j <= i: i += 1; continue
        exit_leg = _find_leg(ordered[exit_j], instrument)
        if not exit_leg: i = exit_j; continue
        exit_price = _mid_or_last(exit_leg, "SELL")
        if exit_price <= 0: i = exit_j; continue
        qty = max(1, int(cfg.lot_size)); gross = (exit_price-entry)*qty; costs = _cost(entry,qty,cfg.slippage_bps,cfg.fixed_cost) + _cost(exit_price,qty,cfg.slippage_bps,cfg.fixed_cost); net = gross-costs
        trade = Trade(i+1,exit_j,ordered[exit_j].get("timestamp"),direction,mode,_f(instrument.get("strike")) if isinstance(instrument,dict) else None,str(instrument.get("security_id")) if isinstance(instrument,dict) else None,entry_spot,_f(ordered[exit_j].get("spot")),entry,exit_price,qty,gross,costs,net,reason,_f(signal.get("confidence"))); trades.append(trade)
        if mode == "adaptive":
            trade_day_dt = _timestamp(ordered[exit_j]); trade_day = trade_day_dt.astimezone(IST).date().isoformat() if trade_day_dt else current_day
            regime = str((signal.get("adaptive") or {}).get("regime") or _regime(entry_snap)); pending_day_trades.append(({"net_pnl": net, "direction": direction}, regime, selected or "directional"))
        i = max(i + 1, exit_j)
    if mode == "adaptive": flush_day(active_day)
    n=len(ordered); train_end=max(1,int(n*.60)); val_end=max(train_end+1,int(n*.80)) if n>2 else n; splits={"in_sample":[0,train_end],"validation":[train_end,min(val_end,n)],"out_of_sample":[min(val_end,n),n]}; split_metrics={name:_metrics(_trade_slice(trades,a,b),cfg.initial_capital,b-a) for name,(a,b) in splits.items()}
    regimes:dict[str,list[Trade]]={}
    for t in trades:
        entry_snapshot=ordered[min(t.entry_index,n-1)]; regimes.setdefault(_regime(entry_snapshot),[]).append(t); dt=_timestamp(entry_snapshot); expiry_date=_expiry_date(entry_snapshot.get("expiry"))
        if dt and expiry_date and dt.astimezone(IST).date().isoformat()==expiry_date:
            regimes.setdefault("EXPIRY_DAY",[]).append(t); local=dt.astimezone(IST)
            if local.hour==9 and local.minute<30: regimes.setdefault("EXPIRY_OPEN",[]).append(t)
            if local.hour*60+local.minute>=15*60+15: regimes.setdefault("EXPIRY_FINAL_15M",[]).append(t)
    regime_metrics={name:_metrics(ts,cfg.initial_capital,len(ts)) for name,ts in regimes.items()}; risk_gate={"approved":approved,"blocked":blocked,"block_rate_pct":round(blocked/(approved+blocked)*100,2) if approved+blocked else 0.0}; overall=_metrics(trades,cfg.initial_capital,n)
    learning = {"daily_walk_forward": mode == "adaptive", "policy_frozen_per_day": mode == "adaptive", "outcomes_available_only_after_close": True, "memory_days": len(adaptive_memory.get("recent_days") or []) if mode == "adaptive" else 0, "final_memory": adaptive_memory if mode == "adaptive" else {}}
    return {"status":"OK","mode":"READ_ONLY_BACKTEST","strategy":mode,"lookahead_free":True,"entry_rule":"decision at t, fill at t+1 available quote","exit_rule":"adaptive accumulation uses current-bar exhaustion/gamma/volume trail; other strategies use spot stop/target, max-hold, or expiry boundary","cost_model":asdict(cfg),"historical_data":data_status,"session_filter":{"market_hours_only":True,"observations":n},"approved_signals":approved,"blocked_signals":blocked,"risk_gate_effectiveness":risk_gate,"signal_quality":{"traded_signals":len(trades),"trade_win_rate_pct":overall["win_rate_pct"],"avg_confidence":overall["avg_signal_confidence"]},"metrics":overall,"split":split_metrics,"regimes":regime_metrics,"learning":learning,"trades":[asdict(t) for t in trades],"orders_placed":0,"trading_enabled":False}


def validation_report(snapshots: list[dict[str, Any]], strategy: str = "directional", config: BacktestConfig | None = None) -> dict[str, Any]:
    result=run_backtest(snapshots,strategy,config)
    return {"status":result.get("status"),"strategy":result.get("strategy"),"lookahead_free":result.get("lookahead_free"),"historical_data":result.get("historical_data"),"oos":result.get("split",{}).get("out_of_sample",{}),"overall":result.get("metrics"),"risk_gate":result.get("risk_gate_effectiveness",{}),"signal_quality":result.get("signal_quality",{}),"regimes":result.get("regimes",{}),"learning":result.get("learning",{}),"session_filter":result.get("session_filter",{}),"research_only":True,"orders_placed":0}
