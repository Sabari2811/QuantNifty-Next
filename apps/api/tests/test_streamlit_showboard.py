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


def chain(minute, second=0, oi=100000, volume=0):
    rows = []
    for strike in (95.0, 100.0, 105.0):
        rows.append({"strike": strike, "side": "CE", "oi": oi if strike == 100.0 else 5000, "last_price": 5, "volume": volume if strike == 100.0 else 0})
        rows.append({"strike": strike, "side": "PE", "oi": 9000 if strike == 105.0 else 1000, "last_price": 5, "volume": 0})
    return {"timestamp": f"2026-12-16T04:{minute:02d}:{second:02d}+00:00", "spot": 100.0, "option_chain": rows}


def test_size_column_shows_totals_for_every_strike_and_marks_biggest():
    board = build_board(chain(1), chain(0), strikes_each_side=1)
    by_strike = {r["strike"]: r for r in board["rows"]}
    # The nearest OTM strikes still get a size cell (call walls above spot are OTM calls).
    assert by_strike[105.0]["size"]["CE"]["oi"] == 5000
    assert by_strike[100.0]["size"]["CE"]["big"] and by_strike[105.0]["size"]["PE"]["big"]
    assert by_strike[100.0]["size"]["CE"]["alert"] is None


def test_size_alert_on_rapid_oi_jump():
    window = [chain(0), chain(1, 0, oi=100000), chain(1, 30, oi=104000)]
    board = build_board(window[-1], window[-2], strikes_each_side=1, window=window)
    alert = {r["strike"]: r for r in board["rows"]}[100.0]["size"]["CE"]["alert"]
    assert alert["kind"] == "OI" and alert["text"].startswith("OI +")
    assert board["events"][0].startswith("⚡ 100 CE")
    # A small move (under 20 lots) is not an alert.
    calm = [chain(0), chain(1, 0, oi=100000), chain(1, 30, oi=100500)]
    assert {r["strike"]: r for r in build_board(calm[-1], calm[-2], 1, window=calm)["rows"]}[100.0]["size"]["CE"]["alert"] is None


def test_size_alert_on_unusual_volume_needs_history():
    steady = [chain(m, oi=100000, volume=m * 1000) for m in range(6)]
    burst = steady + [chain(6, oi=100000, volume=5000 + 20000)]
    alert = {r["strike"]: r for r in build_board(burst[-1], burst[-2], 1, window=burst)["rows"]}[100.0]["size"]["CE"]["alert"]
    assert alert and alert["kind"] == "VOL"
    short = [chain(0, oi=100000, volume=0), chain(1, oi=100000, volume=20000)]
    assert {r["strike"]: r for r in build_board(short[-1], short[-2], 1, window=short)["rows"]}[100.0]["size"]["CE"]["alert"] is None


def test_size_column_stops_two_strikes_out_of_the_money():
    rows = []
    for strike in (90.0, 95.0, 100.0, 105.0, 110.0, 115.0):
        for side in ("CE", "PE"):
            rows.append({"strike": strike, "side": side, "oi": 1000, "last_price": 5, "volume": 0})
    snap_ = {"timestamp": "2026-12-16T04:00:00+00:00", "spot": 100.0, "option_chain": rows}
    by_strike = {r["strike"]: r for r in build_board(snap_, snap_, strikes_each_side=3)["rows"]}
    assert by_strike[110.0]["size"]["CE"] and by_strike[115.0]["size"]["CE"] is None
    assert by_strike[90.0]["size"]["PE"] and by_strike[115.0]["size"]["PE"]
    assert by_strike[95.0]["size"]["PE"] and by_strike[90.0]["size"]["CE"]
