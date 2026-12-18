from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from quantnifty import learning_store, paper_replay
from quantnifty.live_paper_manager import DEFAULT_NIFTY_LOT_SIZE

LIVE_EXIT_REASONS = {"SESSION_CLOSE", "OVERNIGHT_GUARD", "DELTA_PREMIUM_STOP", "DELTA_PREMIUM_TARGET", "TRAILING_STOP", "OPPOSITE_REGIME_REVERSAL"}


def _snapshot(ts: datetime, spot: float) -> dict:
    rows = []
    for strike in range(23800, 24250, 50):
        d = 1 / (1 + math.exp(-(spot - strike) / 150))
        for side, delta in (("CE", d), ("PE", d - 1)):
            intrinsic = max(0.0, spot - strike) if side == "CE" else max(0.0, strike - spot)
            px = round(intrinsic + 60 * math.exp(-abs(spot - strike) / 300) + 2, 2)
            rows.append({"strike": float(strike), "side": side, "expiry": "2026-12-16", "security_id": f"{strike}{side}", "trading_symbol": "",
                         "last_price": px, "bid": px - 0.5, "ask": px + 0.5, "oi": 1e5, "previous_oi": 1e5, "volume": 1000.0, "delta": delta,
                         "previous_close": px, "bid_qty": 75, "ask_qty": 75, "iv": 12.0, "gamma": 0.001, "theta": -5.0, "vega": 10.0})
    return {"timestamp": ts.isoformat(), "spot": spot, "expiry": "2026-12-16", "data_integrity": "LIVE_PROVIDER", "option_chain": rows}


def _always_buy_calls(snapshot, previous, mode, policy=None, policy_target_day=None, strategy="adaptive", **_kwargs):
    assert mode == "REPLAY"
    # Alternate direction every 20 minutes so the per-direction momentum limit
    # does not stop the day after one trade and the 3-trade cap is exercised.
    minute = datetime.fromisoformat(snapshot["timestamp"]).minute + 60 * datetime.fromisoformat(snapshot["timestamp"]).hour
    direction, side = ("BULLISH", "CE") if (minute // 20) % 2 == 0 else ("BEARISH", "PE")
    instrument = {"security_id": f"24000{side}", "strike": 24000.0, "side": side}
    decision = {"strategy": strategy, "decision_action": "TAKE_TRADE", "status": "TAKE_TRADE",
                "signal": {"direction": direction, "confidence": 80, "adaptive": {"selected_strategy": "directional"}},
                "risk": {"approved": True, "reasons": []},
                "execution_plan": {"instrument": instrument, "stop_points": 20, "target_points": 30, "entry": "MARKET_PAPER"}}
    return {"final_decision": {}}, decision


def test_replay_enforces_live_paper_rules_and_never_touches_real_store(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("QUANTNIFTY_DATABASE_URL", raising=False)
    monkeypatch.setenv("QUANTNIFTY_LEARNING_ROOT", str(tmp_path / "jsonl"))
    monkeypatch.setenv("QUANTNIFTY_SQLITE_PATH", str(tmp_path / "real.sqlite3"))
    monkeypatch.setattr(paper_replay, "decide_tick", _always_buy_calls)
    monkeypatch.setenv("QUANTNIFTY_MAX_DAILY_TRADES", "3")  # caps are opt-in; check they still bind when set
    start = datetime(2026, 12, 10, 3, 50, tzinfo=timezone.utc)  # 09:20 IST
    # Saw-tooth spot so delta-premium targets and stops keep triggering.
    snaps = [_snapshot(start + timedelta(seconds=30 * i), 24000 + 60 * math.sin(i / 6)) for i in range(720)]
    result = paper_replay.run_paper_replay(snaps, "adaptive")

    trades = result["trades"]
    assert result["status"] == "OK" and result["orders_placed"] == 0
    assert len(trades) == 3 and result["metrics"]["max_trades_in_a_day"] == 3  # daily cap reached
    assert all(t["quantity"] == DEFAULT_NIFTY_LOT_SIZE for t in trades)
    assert {t["exit_reason"] for t in trades} <= LIVE_EXIT_REASONS
    # One position at a time and a 5-minute cooldown between trades.
    for a, b in zip(trades, trades[1:]):
        gap = datetime.fromisoformat(b["entry_timestamp"]) - datetime.fromisoformat(a["exit_timestamp"])
        assert gap >= timedelta(minutes=5)
    assert result["approved_but_refused_by_paper_rules"]
    # Nothing written to the real journal, and no live lock left behind.
    assert learning_store.load_events("outcomes") == []
    assert learning_store.load_snapshots() == []


def test_replay_runs_real_engine_end_to_end(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("QUANTNIFTY_DATABASE_URL", raising=False)
    monkeypatch.setenv("QUANTNIFTY_LEARNING_ROOT", str(tmp_path / "jsonl"))
    monkeypatch.setenv("QUANTNIFTY_SQLITE_PATH", str(tmp_path / "real.sqlite3"))
    from quantnifty.market_data import analytics

    start = datetime(2026, 12, 10, 3, 50, tzinfo=timezone.utc)
    snaps = []
    for i in range(40):
        raw = _snapshot(start + timedelta(seconds=30 * i), 24000 + i)
        snap = analytics(raw["spot"], raw["option_chain"], "2026-12-16")
        snap.update(timestamp=raw["timestamp"], expiry="2026-12-16")
        snaps.append(snap)
    result = paper_replay.run_paper_replay(snaps, "adaptive")
    assert result["observations"] == 40 and sum(result["decision_actions"].values()) == 40
    assert learning_store.load_events("outcomes") == []


def test_lot_size_is_configurable(monkeypatch):
    from quantnifty import live_paper_manager

    monkeypatch.setenv("QUANTNIFTY_LOT_SIZE", "75")
    assert live_paper_manager._lot_size_from_env() == 75
    for bad in ("0", "-5", "abc"):
        monkeypatch.setenv("QUANTNIFTY_LOT_SIZE", bad)
        assert live_paper_manager._lot_size_from_env() == 65
