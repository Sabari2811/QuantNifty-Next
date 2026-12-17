from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from quantnifty import trade_level_engine
from quantnifty.live_paper_manager import _entry_level
from quantnifty.market_data import nearest_nifty_future
from quantnifty.vwap_trend import FuturesVWAP, STRATEGY, vwap_trend, vwap_trend_signal

IST = ZoneInfo("Asia/Kolkata")
DAY = datetime(2026, 12, 17, 9, 15, tzinfo=IST)


def _uptrend_with_pullback() -> FuturesVWAP:
    """Futures grind up from 25,500 for an hour, then one bar dips to VWAP and closes green."""
    tracker = FuturesVWAP()
    price = 25500.0
    for i in range(60):
        tracker.add_candle(DAY + timedelta(minutes=i), price, price + 3, 1000)
        price += 3
    vwap = tracker.vwap
    # Pullback bar: opens at VWAP + 5, closes VWAP + 12 (green, above VWAP).
    tracker.add_candle(DAY + timedelta(minutes=60), vwap + 5, vwap + 12, 1000)
    return tracker


def test_bullish_pullback_to_rising_vwap_is_a_trade():
    tracker = _uptrend_with_pullback()
    now = DAY + timedelta(minutes=61, seconds=5)
    verdict = vwap_trend(tracker.completed_before(now), now)
    assert verdict["take_trade"] is True
    assert verdict["direction"] == "BULLISH"
    assert verdict["stop_points"] == 75.0 and verdict["target_points"] == 225.0


def test_signal_is_not_acted_on_late_or_from_an_unfinished_bar():
    tracker = _uptrend_with_pullback()
    late = DAY + timedelta(minutes=62, seconds=30)
    assert vwap_trend(tracker.completed_before(late), late)["take_trade"] is False
    # Before the pullback bar finished, only the trend bars are complete: no signal.
    early = DAY + timedelta(minutes=60, seconds=30)
    assert vwap_trend(tracker.completed_before(early), early)["take_trade"] is False


def test_choppy_market_gives_no_trend_signal():
    tracker = FuturesVWAP()
    for i in range(61):
        base = 25500.0 + (20 if i % 2 else -20)
        tracker.add_candle(DAY + timedelta(minutes=i), base, base + (5 if i % 3 else -5), 1000)
    now = DAY + timedelta(minutes=61, seconds=5)
    verdict = vwap_trend(tracker.completed_before(now), now)
    assert verdict["take_trade"] is False and verdict["direction"] == "NEUTRAL"


def test_ticks_build_bars_and_vwap_from_cumulative_volume():
    tracker = FuturesVWAP()
    tracker.add_tick(DAY + timedelta(seconds=5), 100.0, 1000)
    tracker.add_tick(DAY + timedelta(seconds=30), 102.0, 1100)   # 100 traded at 102
    tracker.add_tick(DAY + timedelta(seconds=65), 104.0, 1300)   # new minute: 200 at 104
    bars = tracker.completed_before(DAY + timedelta(seconds=70))
    assert len(bars) == 1 and bars[0].open == 100.0 and bars[0].close == 102.0
    assert round(tracker.vwap, 4) == round((102 * 100 + 104 * 200) / 300, 4)


def test_trend_signal_keeps_oi_bias_as_raw_direction_and_exit_is_trend_kind():
    tracker = _uptrend_with_pullback()
    now = DAY + timedelta(minutes=61, seconds=5)
    verdict = vwap_trend(tracker.completed_before(now), now)
    signal = vwap_trend_signal({"direction": "BEARISH", "confidence": 70, "adaptive": {"selected_strategy": "early_accumulation"}}, verdict)
    assert signal["direction"] == "BULLISH"
    assert signal["adaptive"]["selected_strategy"] == STRATEGY
    assert signal["adaptive"]["raw_direction"] == "BEARISH"
    level, kind, raw = _entry_level({"signal": signal, "risk": {}})
    assert level is None and kind == "TREND" and raw == "BEARISH"


def test_minimum_stop_and_reward_apply_to_every_directional_entry(monkeypatch):
    monkeypatch.setattr(trade_level_engine, "MIN_STOP_POINTS", 50.0)
    monkeypatch.setattr(trade_level_engine, "MIN_RISK_REWARD", 2.0)
    rows = [{"strike": 25500.0, "side": "PE", "oi": 1e6, "volume": 1e5, "bid": 10, "ask": 10.5},
            {"strike": 25600.0, "side": "CE", "oi": 1e6, "volume": 1e5, "bid": 10, "ask": 10.5}]
    levels = trade_level_engine.derive_trade_levels({"spot": 25510.0, "option_chain": rows}, "BULLISH")
    assert levels["stop_points"] == 50.0
    assert levels["target_points"] >= 100.0
    monkeypatch.setattr(trade_level_engine, "MIN_STOP_POINTS", 0.0)
    monkeypatch.setattr(trade_level_engine, "MIN_RISK_REWARD", 0.0)
    legacy = trade_level_engine.derive_trade_levels({"spot": 25510.0, "option_chain": rows}, "BULLISH")
    assert legacy["stop_points"] < 50.0


def test_nearest_nifty_future_is_read_from_the_instruments_csv():
    csv_text = (
        "EXCH,SEGMENT,SECURITY_ID,INSTRUMENT_NAME,EXPIRY_DATE,UNDERLYING_SCRIP_NAME\n"
        "NSE,D,67118,FUTIDX,02/23/2027 14:00,NIFTY\n"
        "NSE,D,58875,FUTIDX,12/29/2026 14:00,NIFTY\n"
        "NSE,D,11111,FUTIDX,12/29/2026 14:00,BANKNIFTY\n"
        "NSE,D,22222,OPTIDX,12/22/2026 14:00,NIFTY\n"
    )
    assert nearest_nifty_future(csv_text, "2026-12-17") == "NFO_58875"
    assert nearest_nifty_future(csv_text, "2026-12-30") == "NFO_67118"
