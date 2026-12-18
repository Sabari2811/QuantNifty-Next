from quantnifty import trade_confirmation_engine as tce
from quantnifty.trade_confirmation_engine import trade_confirmation_with_slow_break, writers_leaving


def _snap(pe_oi, ce_oi, ts="2026-12-18T04:30:00+00:00", strike=25600.0):
    return {"timestamp": ts, "option_chain": [
        {"side": "PE", "strike": strike, "oi": pe_oi},
        {"side": "CE", "strike": strike, "oi": ce_oi},
    ]}


def test_breakdown_passes_when_put_writers_leave():
    check = writers_leaving(_snap(9500, 12000), _snap(10000, 10000), "BEARISH", 25600)
    assert check["passed"] and check["reason"] == "WRITERS_LEAVING_LEVEL"
    assert check["defender_oi_change_pct"] == -5.0


def test_fake_breakdown_blocked_when_put_writers_still_adding():
    check = writers_leaving(_snap(11350, 14230), _snap(10000, 10000), "BEARISH", 25600)
    assert not check["passed"] and check["reason"] == "WRITERS_STILL_DEFENDING_LEVEL"


def test_breakout_checks_call_writers():
    assert writers_leaving(_snap(10000, 9000), _snap(10000, 10000), "BULLISH", 25600)["passed"]
    assert not writers_leaving(_snap(10000, 10500), _snap(10000, 10000), "BULLISH", 25600)["passed"]


def test_fails_closed_without_reference():
    check = writers_leaving(_snap(9000, 10000), None, "BEARISH", 25600)
    assert not check["passed"] and check["reason"] == "WRITER_HISTORY_REQUIRED"


def test_confirmation_gate_blocks_a_taken_trade(monkeypatch):
    approved = {"status": "TAKE_TRADE", "take_trade": True, "confirmed": True, "direction": "BEARISH", "level": 25600.0, "reasons": []}
    monkeypatch.setattr(tce, "_fast_or_slow", lambda *a, **k: dict(approved))
    now, ref = _snap(11000, 10000), _snap(10000, 10000)
    blocked = trade_confirmation_with_slow_break(now, None, None, {}, "directional", writer_reference=ref, writer_check=True)
    assert blocked["take_trade"] is False and "WRITERS_STILL_DEFENDING_LEVEL" in blocked["reasons"]
    unchecked = trade_confirmation_with_slow_break(now, None, None, {}, "directional", writer_reference=ref, writer_check=False)
    assert unchecked["take_trade"] is True and "writer_check" not in unchecked
