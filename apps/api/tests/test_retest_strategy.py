"""Isolated breakout-and-retest paper strategy."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from quantnifty.retest_strategy import RetestStrategy

IST = ZoneInfo("Asia/Kolkata")
START = datetime(2026, 12, 21, 9, 15, tzinfo=IST)


def _chain(spot, put_oi_at_level=1_000_000.0):
    rows = []
    for strike in range(25400, 25801, 50):
        ce = max(5.0, spot - strike + 60)
        pe = max(5.0, strike - spot + 60)
        rows.append({"strike": float(strike), "side": "CE", "trading_symbol": f"NIFTY-{strike}-CE", "bid": ce - 0.5, "ask": ce + 0.5, "last_price": ce, "oi": 3_000_000.0 if strike == 25800 else 500_000.0})
        rows.append({"strike": float(strike), "side": "PE", "trading_symbol": f"NIFTY-{strike}-PE", "bid": pe - 0.5, "ask": pe + 0.5, "last_price": pe, "oi": put_oi_at_level if strike == 25550 else (3_000_000.0 if strike == 25400 else 400_000.0)})
    return rows


def _snap(minute, spot, put_oi=1_000_000.0, **extra):
    stamp = START + timedelta(minutes=minute)
    return {"timestamp": stamp.isoformat(), "spot": spot, "data_integrity": "LIVE_PROVIDER", "liquidity_score": 90, "bias": "BULLISH", "option_chain": _chain(spot, put_oi), **extra}


def _path():
    """Opening range 25500-25555, break to 25575, retest to 25560, close back up, then run."""
    path = []
    for m in range(0, 15):
        path.append((m, 25500 + (m % 5) * 11, 1_000_000.0))       # OR high 25544
    path += [(15, 25540, 1e6), (17, 25548, 1e6), (19, 25540, 1e6)]  # 09:30 candle closes below
    path += [(20, 25556, 1e6), (22, 25566, 1e6), (24, 25572, 1e6)]  # 09:35 candle breaks and closes 25572
    path += [(25, 25560, 1.1e6), (27, 25552, 1.2e6), (29, 25556, 1.2e6)]  # 09:40 retest into the zone
    path += [(30, 25552, 1.3e6), (32, 25562, 1.3e6), (34, 25570, 1.3e6)]  # 09:45 green close above level
    path += [(35, 25572, 1.3e6)]  # first tick of 09:50 closes the 09:45 candle -> entry
    path += [(36 + i, 25575 + i * 8, 1.3e6) for i in range(12)]  # run to target
    return path


def test_breakout_retest_enters_and_hits_target(tmp_path):
    strategy = RetestStrategy(root=tmp_path)
    for minute, spot, put_oi in _path():
        strategy.process(_snap(minute, spot, put_oi), {})
    status = strategy.status()
    assert status["summary"]["closed_trades"] == 1, status["last_event"]
    trade = status["trades"][0]
    assert trade["direction"] == "BULLISH" and trade["side"] == "CE"
    assert trade["level_source"] == "OPENING_RANGE_HIGH"
    assert trade["exit_reason"] == "TARGET" and trade["realized_pnl"] > 0
    assert (trade["target_spot"] - trade["entry_spot"]) >= 2 * (trade["entry_spot"] - trade["stop_spot"]) - 0.01
    assert (tmp_path / "ledger_2026-12-21.jsonl").exists()


def test_no_entry_without_writer_confirmation(tmp_path):
    strategy = RetestStrategy(root=tmp_path)
    for minute, spot, _ in _path():
        strategy.process(_snap(minute, spot, 1_000_000.0), {})  # put OI at the level never rises
    assert strategy.status()["summary"]["closed_trades"] == 0 and strategy.active is None


def test_engine_bias_pointing_the_other_way_holds_the_entry(tmp_path):
    strategy = RetestStrategy(root=tmp_path)
    for minute, spot, put_oi in _path():
        strategy.process(_snap(minute, spot, put_oi, bias="BEARISH"), {"signal": {"direction": "BEARISH"}})
    assert strategy.status()["summary"]["closed_trades"] == 0
    assert "bias_not_opposite" in (strategy.last_event or "")


def test_reads_inputs_only_and_never_raises(tmp_path):
    strategy = RetestStrategy(root=tmp_path)
    snap, decision = _snap(20, 25556), {"signal": {"direction": "BULLISH"}, "risk": {"approved": True}}
    before = (copy.deepcopy(snap), copy.deepcopy(decision))
    strategy.process(snap, decision)
    assert (snap, decision) == before
    assert strategy.process({"timestamp": object(), "spot": "bad"}, None)["status"] in {"NO_DATA", "ERROR"}


def test_restart_restores_open_position_from_its_own_ledger(tmp_path):
    strategy = RetestStrategy(root=tmp_path)
    for minute, spot, put_oi in _path()[:-12]:
        strategy.process(_snap(minute, spot, put_oi), {})
    assert strategy.active is not None
    restarted = RetestStrategy(root=tmp_path)
    restarted.process(_snap(36, 25575, 1.3e6), {})
    assert restarted.active is not None and restarted.active.trade_id == strategy.active.trade_id
