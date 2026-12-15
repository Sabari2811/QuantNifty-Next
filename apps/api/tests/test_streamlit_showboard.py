import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "streamlit"))

from qn_ui.showboard import Thresholds, build_board, classify, holding  # noqa: E402


def snap(ce_oi, ce_px, minute, spot=100.0):
    rows = []
    for strike in (95.0, 100.0, 105.0):
        rows.append({"strike": strike, "side": "CE", "oi": ce_oi if strike == 100.0 else 1000, "last_price": ce_px if strike == 100.0 else 5, "volume": 0, "bid": 0, "ask": 0})
        rows.append({"strike": strike, "side": "PE", "oi": 1000, "last_price": 5, "volume": 0, "bid": 0, "ask": 0})
    return {"timestamp": f"2026-12-16T04:{minute:02d}:00+00:00", "spot": spot, "option_chain": rows}


def test_classify_quadrants_and_noise_floor():
    t = Thresholds()
    assert classify(1000, 2, t) == "LONG_BUILDUP"
    assert classify(1000, -2, t) == "SHORT_BUILDUP"
    assert classify(-1000, 2, t) == "SHORT_COVERING"
    assert classify(-1000, -2, t) == "LONG_UNWINDING"
    assert classify(64, 5, t) == "QUIET"


def test_holding_needs_steady_buildup():
    t = Thresholds()
    steady = [snap(10000 + i * 300, 50 - i * 0.5, i) for i in range(6)]
    assert holding(steady, 100.0, "CE", t)["label"] == "Writers holding"
    choppy = [snap(10000 + (i % 2) * 300, 50, i) for i in range(6)]
    assert holding(choppy, 100.0, "CE", t) is None


def test_only_itm_and_atm_legs_are_labelled():
    board = build_board(snap(1300, 49, 1), snap(1000, 50, 0), strikes_each_side=1)
    by_strike = {r["strike"]: r for r in board["rows"]}
    assert by_strike[105.0]["CE"] == "OTM" and by_strike[95.0]["PE"] == "OTM"
    assert isinstance(by_strike[95.0]["CE"], dict) and isinstance(by_strike[105.0]["PE"], dict)
    assert by_strike[100.0]["CE"]["flow"] == "SHORT_BUILDUP"
