from quantnifty.snapshot_history import SnapshotHistory
from quantnifty.trade_confirmation_engine import trade_confirmation_with_slow_break


def _snapshot(
    spot=22697.8,
    bias="BEARISH",
    support=22650.0,
    resistance=22700.0,
    premium=177.5,
    volume=1000000,
):
    return {
        "spot": spot,
        "bias": bias,
        "support": support,
        "resistance": resistance,
        "expected_move": {"move": 355.0},
        "strike_selection": [{"strike": 22800, "side": "PE", "security_id": "40716"}],
        "option_chain": [{
            "strike": 22800,
            "side": "PE",
            "security_id": "40716",
            "last_price": premium,
            "volume": volume,
        }],
    }


def _signal():
    return {
        "direction": "BEARISH",
        "oi_flow": {"bias": "BEARISH"},
        "dealer": {"delta_pressure": "BEARISH", "alignment": "CONFIRMED"},
    }


def test_slow_grind_through_support_takes_trade_on_slow_window():
    # Five minutes ago spot sat above support; a minute ago it was only 11 points higher.
    slow_previous = _snapshot(spot=22690.0, premium=172.0, volume=900000, support=22650.0)
    previous = _snapshot(spot=22660.0, premium=178.0, volume=1050000, support=22650.0)
    current = _snapshot(spot=22649.0, premium=182.0, volume=1100000, support=22630.0)
    result = trade_confirmation_with_slow_break(current, previous, slow_previous, _signal(), "early_accumulation")
    assert result["take_trade"] and result["window"] == "SLOW"
    assert result["method"] == "SLOW_BREAK_PLUS_INDEPENDENT_CONFIRMATIONS"
    assert "INSUFFICIENT_DISPLACEMENT" in result["fast_window_reasons"]


def test_slow_window_does_not_relax_any_check():
    # Slow window moved far enough but spot was already below the level then: no fresh break.
    slow_previous = _snapshot(spot=22645.0, premium=172.0, volume=900000, support=22650.0)
    previous = _snapshot(spot=22660.0, premium=178.0, volume=1050000, support=22650.0)
    current = _snapshot(spot=22649.0, premium=182.0, volume=1100000, support=22630.0)
    result = trade_confirmation_with_slow_break(current, previous, slow_previous, _signal(), "early_accumulation")
    assert not result["take_trade"] and result["window"] == "FAST"
    assert "KEY_LEVEL_NOT_BROKEN" in result["slow_window"]["reasons"]


def test_fast_break_still_wins_and_no_slow_snapshot_means_fast_only():
    previous = _snapshot(spot=22680.0, premium=175.0, volume=950000)
    current = _snapshot(spot=22640.0, premium=182.0, volume=1100000)
    fast = trade_confirmation_with_slow_break(current, previous, None, _signal(), "early_accumulation")
    assert fast["take_trade"] and fast["window"] == "FAST"


def test_history_returns_slow_snapshot_only_when_old_enough():
    history = SnapshotHistory(60)
    for second in range(0, 301, 5):
        history.add({"timestamp": f"2026-12-16T04:{second // 60:02d}:{second % 60:02d}+00:00", "spot": second})
    now = {"timestamp": "2026-12-16T04:05:00+00:00"}
    assert history.previous_for(now)["spot"] == 240
    assert history.slow_previous_for(now, 300)["spot"] == 0
    assert history.slow_previous_for(now, 600) is None
    assert history.slow_previous_for(now, 0) is None
