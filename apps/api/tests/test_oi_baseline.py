from quantnifty.oi_baseline import SessionOIBaseline, rebase_rows
from quantnifty.institutional_engine import oi_flow_analyzer


def row(strike, side, oi, prev_oi, price, prev_close):
    return {"strike": strike, "side": side, "expiry": "2026-12-22", "oi": oi, "previous_oi": prev_oi, "last_price": price, "previous_close": prev_close}


def test_rebase_uses_session_open_oi_and_keeps_provider_value():
    b = SessionOIBaseline()
    b.apply("2026-12-16", [row(26000, "CE", 6_000_000, 5_999_990, 100, 120)], "t0")
    out = b.apply("2026-12-16", [row(26000, "CE", 8_000_000, 7_999_975, 80, 120)], "t1")
    assert out[0]["previous_oi"] == 6_000_000
    assert out[0]["provider_previous_oi"] == 7_999_975


def test_new_contract_and_new_day_start_with_no_change():
    b = SessionOIBaseline()
    b.apply("2026-12-16", [row(26000, "CE", 100, 99, 1, 1)])
    out = b.apply("2026-12-16", [row(26050, "CE", 500, 499, 1, 1)])
    assert out[0]["previous_oi"] == 500
    out = b.apply("2026-12-17", [row(26000, "CE", 900, 899, 1, 1)])
    assert out[0]["previous_oi"] == 900


def test_call_writing_reads_bearish_after_rebase():
    # Calls: OI up 30%, premium down (call writers) -> bearish. The provider's
    # last-tick previous_oi hides this; the session-open baseline shows it.
    open_rows = [row(25800, "CE", 3_000_000, 2_999_990, 150, 160), row(25800, "PE", 3_000_000, 2_999_990, 140, 130)]
    now_rows = [row(25800, "CE", 3_900_000, 3_899_980, 90, 160), row(25800, "PE", 3_010_000, 3_009_990, 200, 130)]
    rebased = rebase_rows(now_rows, {(25800.0, "CE", "2026-12-22"): 3_000_000, (25800.0, "PE", "2026-12-22"): 3_000_000})
    assert oi_flow_analyzer({"option_chain": rebased})["bias"] == "BEARISH"
