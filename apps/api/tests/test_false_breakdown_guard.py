"""False-breakdown guards (from the 18-Dec-2026 09:20 25,600 PE paper loss)."""
from quantnifty.trade_confirmation_engine import trade_confirmation, trade_confirmation_with_slow_break


def _snapshot(spot, premium, volume, support=25600.0, level_pe_oi=6_000_000.0, level_pe_premium=140.0):
    return {
        "spot": spot,
        "bias": "BEARISH",
        "support": support,
        "resistance": 25700.0,
        "expected_move": {"move": 318.0},
        "strike_selection": [{"strike": 25700, "side": "PE", "security_id": "58665"}],
        "option_chain": [
            {"strike": 25700, "side": "PE", "security_id": "58665", "last_price": premium, "volume": volume, "oi": 5_000_000.0},
            {"strike": 25600, "side": "PE", "security_id": "58600", "last_price": level_pe_premium, "volume": volume, "oi": level_pe_oi},
        ],
    }


def _signal(dealer="BEARISH"):
    return {
        "direction": "BEARISH",
        "oi_flow": {"bias": "BEARISH"},
        "dealer": {"delta_pressure": dealer, "alignment": "CONFIRMED"},
    }


def test_writers_adding_without_premium_rise_blocks_breakdown():
    previous = _snapshot(25640.0, 180.0, 1_000_000, level_pe_oi=6_000_000.0, level_pe_premium=147.0)
    current = _snapshot(25582.0, 198.0, 1_200_000, level_pe_oi=7_000_000.0, level_pe_premium=142.0)
    result = trade_confirmation(current, previous, _signal(), "early_accumulation")
    assert result["confirmed"] and not result["take_trade"]
    assert "BROKEN_LEVEL_WRITERS_DEFENDING" in result["reasons"]
    assert result["writer_defense"]["strike"] == 25600.0 and result["writer_defense"]["defending"]


def test_put_long_buildup_still_confirms_breakdown():
    # OI up with that put's premium up is buyers, not writers: the break is real.
    previous = _snapshot(25640.0, 180.0, 1_000_000, level_pe_oi=6_000_000.0, level_pe_premium=130.0)
    current = _snapshot(25582.0, 198.0, 1_200_000, level_pe_oi=7_000_000.0, level_pe_premium=142.0)
    result = trade_confirmation(current, previous, _signal(), "early_accumulation")
    assert result["take_trade"]
    assert result["gates"]["writers_not_defending"]


def test_writer_guard_can_be_disabled(monkeypatch):
    monkeypatch.setenv("QUANTNIFTY_WRITER_DEFENSE_PCT", "0")
    previous = _snapshot(25640.0, 180.0, 1_000_000, level_pe_oi=6_000_000.0, level_pe_premium=147.0)
    current = _snapshot(25582.0, 198.0, 1_200_000, level_pe_oi=7_000_000.0, level_pe_premium=142.0)
    assert trade_confirmation(current, previous, _signal(), "early_accumulation")["take_trade"]


def test_slow_break_without_dealer_pressure_is_held():
    slow_previous = _snapshot(25646.0, 154.0, 900_000)
    previous = _snapshot(25590.0, 190.0, 1_150_000)  # fast window: no fresh break
    current = _snapshot(25582.0, 198.0, 1_200_000)
    result = trade_confirmation_with_slow_break(current, previous, slow_previous, _signal(dealer="NEUTRAL"), "early_accumulation")
    assert not result["take_trade"]
    assert "SLOW_BREAK_REQUIRES_DEALER_PRESSURE" in result["slow_window"]["reasons"]


def test_slow_break_with_dealer_pressure_still_trades():
    slow_previous = _snapshot(25646.0, 154.0, 900_000)
    previous = _snapshot(25590.0, 190.0, 1_150_000)
    current = _snapshot(25582.0, 198.0, 1_200_000)
    result = trade_confirmation_with_slow_break(current, previous, slow_previous, _signal(), "early_accumulation")
    assert result["take_trade"] and result["window"] == "SLOW"
