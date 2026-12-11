from __future__ import annotations

from quantnifty.backtest import BacktestConfig, run_backtest
from quantnifty.institutional_engine import final_decision


def bearish_snapshot(spot: float, option: float) -> dict:
    return {
        "timestamp": "2026-09-01T09:15:00+00:00",
        "spot": spot,
        "bias": "BEARISH",
        "confidence": 80,
        "liquidity_score": 90,
        "data_integrity": "LIVE_PROVIDER",
        "option_chain": [{
            "strike": 25000, "side": "PE", "security_id": "PE1", "trading_symbol": "NIFTYPE",
            "last_price": option, "bid": option - 0.5, "ask": option + 0.5, "oi": 1000, "previous_oi": 1000,
            "volume": 5000, "previous_volume": 4000, "previous_oi": 900, "previous_close": 95,
        }],
        "strike_selection": [{"strike": 25000, "side": "PE", "security_id": "PE1"}],
        "expected_move": {"move": 100, "lower": spot - 100, "upper": spot + 100},
        "gamma_flip": 24900,
        "support": 25000,
        "gex": 100,
        "dex": -100,
        "atm_iv": 10,
        "iv_skew": 0,
        "expiry": "2026-09-10",
        "intelligence": {"market_state": {"state": "TREND_DOWN"}},
    }


def bearish_previous_snapshot() -> dict:
    return {
        "timestamp": "2026-09-01T09:14:00+00:00", "spot": 25050,
        "bias": "BEARISH", "support": 25020, "resistance": 25100,
        "liquidity_score": 90, "data_integrity": "LIVE_PROVIDER",
        "expected_move": {"move": 100}, "gamma_flip": 24900,
        "gex": -100, "dex": -100, "atm_iv": 10, "iv_skew": 0,
        "option_chain": [{"strike": 25000, "side": "PE", "security_id": "PE1", "last_price": 95, "previous_close": 94, "oi": 900, "previous_oi": 800, "volume": 4000}],
        "strike_selection": [{"strike": 25000, "side": "PE", "security_id": "PE1"}],
        "intelligence": {"market_state": {"state": "TREND_DOWN"}},
    }


def test_adaptive_final_decision_uses_regime_and_can_select_bearish():
    result = final_decision(bearish_snapshot(25000, 100), bearish_previous_snapshot(), "adaptive", "BACKTEST")
    assert result["strategy"] == "adaptive"
    assert result["signal"]["adaptive"]["selected_strategy"] == "early_accumulation"
    assert result["signal"]["adaptive"]["preferred_direction"] == "BEARISH"
    assert result["signal"]["direction"] == "BEARISH"
    assert result["risk"]["strategy"] == "adaptive"
    # Put premium and OI both rose while spot broke the frozen support: that is
    # put long build-up, which is BEARISH flow and confirms the bearish entry.
    # (Before the side-aware OI fix this was misread as bullish flow and blocked.)
    assert result["risk"]["confirmation"]["gates"]["oi_flow"] is True
    assert result["risk"]["approved"] is True
    assert result["execution_plan"]["instrument"]["side"] == "PE"
    assert result["trading"] == "DISABLED"


def test_adaptive_bearish_entry_blocked_when_puts_are_being_written():
    snap = bearish_snapshot(25000, 90)  # put premium falls while OI rises: put writing = bullish flow
    snap["option_chain"][0]["previous_close"] = 95
    result = final_decision(snap, bearish_previous_snapshot(), "adaptive", "BACKTEST")
    assert result["signal"]["oi_flow"]["bias"] == "BULLISH"
    assert result["risk"]["approved"] is False
    assert "trade_confirmation" in result["risk"]["reasons"]


def test_adaptive_backtest_mode_is_supported():
    first = bearish_snapshot(25000, 100)
    second = bearish_snapshot(24900, 120)
    second["timestamp"] = "2026-09-01T09:16:00+00:00"
    result = run_backtest([first, second], "adaptive", BacktestConfig(lot_size=1, fixed_cost=0, slippage_bps=0, max_hold_bars=1))
    assert result["status"] == "OK"
    assert result["strategy"] == "adaptive"
    assert result["lookahead_free"] is True
    assert result["orders_placed"] == 0
