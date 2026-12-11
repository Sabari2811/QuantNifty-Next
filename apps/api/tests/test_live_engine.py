from __future__ import annotations

import math

from quantnifty import learning_store
from quantnifty.live_engine import LiveEngine
from quantnifty.market_data import IndstocksClient


def _rows(spot: float) -> list[dict]:
    rows = []
    for strike in range(int(spot) - 500, int(spot) + 550, 50):
        d = 1 / (1 + math.exp(-(spot - strike) / 200))
        for side, delta in (("CE", d), ("PE", d - 1)):
            rows.append({"strike": float(strike), "side": side, "expiry": "2026-12-16", "security_id": f"{strike}{side}", "trading_symbol": "",
                         "last_price": 100.0, "previous_close": 100.0, "oi": 1e5, "previous_oi": 1e5, "volume": 1000.0,
                         "bid": 99.5, "ask": 100.5, "bid_qty": 75, "ask_qty": 75, "iv": 12.0, "delta": delta, "gamma": 0.001, "theta": -5.0, "vega": 10.0})
    return rows


def test_engine_runs_canonical_cycle_and_persists_to_sqlite(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("QUANTNIFTY_DATABASE_URL", raising=False)
    monkeypatch.setenv("QUANTNIFTY_LEARNING_ROOT", str(tmp_path / "jsonl"))
    monkeypatch.setenv("QUANTNIFTY_SQLITE_PATH", str(tmp_path / "qn.sqlite3"))
    engine = LiveEngine(IndstocksClient(""), lookback_seconds=60)
    first = engine.process_chain(24000.0, _rows(24000.0), "2026-12-16", "2026-12-11T04:00:00+00:00")
    assert first["previous"] is None  # no snapshot old enough yet: confirmation fails closed
    assert first["decision"]["trading"] == "DISABLED"
    later = engine.process_chain(24010.0, _rows(24010.0), "2026-12-16", "2026-12-11T04:01:05+00:00")
    assert later["previous"]["timestamp"] == "2026-12-11T04:00:00+00:00"
    assert later["decision"]["execution_plan"]["order_action"] == "DISABLED"
    assert learning_store.learning_status()["snapshots"] == 2
    assert learning_store.stored_days() == ["2026-12-11"]
    assert engine.view()["provider_configured"] is False


def test_engine_decides_once_per_tick_and_ui_matches_ledger(monkeypatch, tmp_path):
    from quantnifty import market_brain

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("QUANTNIFTY_DATABASE_URL", raising=False)
    monkeypatch.setenv("QUANTNIFTY_LEARNING_ROOT", str(tmp_path / "jsonl"))
    monkeypatch.setenv("QUANTNIFTY_SQLITE_PATH", str(tmp_path / "qn.sqlite3"))
    calls = []
    real = market_brain.final_decision

    def counting(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(market_brain, "final_decision", counting)
    engine = LiveEngine(IndstocksClient(""), lookback_seconds=60)
    view = engine.process_chain(24000.0, _rows(24000.0), "2026-12-16", "2026-12-11T04:00:00+00:00")
    assert len(calls) == 1
    summary = view["snapshot"]["intelligence"]["final_decision"]
    assert summary["base_status"] == view["decision"]["status"]
    # The decision sees the full pre-decision intelligence (events, attribution).
    assert {"market_state", "events", "move_attribution"} <= set(calls[0][0]["intelligence"])
