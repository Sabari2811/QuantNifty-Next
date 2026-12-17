from __future__ import annotations

from datetime import datetime, timedelta, timezone

from quantnifty import learning_store, range_condor
from quantnifty.range_condor import RangeCondorBook, condor_strikes


def _snap(ts: datetime, spot: float, expiry: str = "2026-12-22", premium_scale: float = 1.0) -> dict:
    rows = []
    for strike in range(25000, 26600, 50):
        for side in ("CE", "PE"):
            distance = (strike - spot) if side == "CE" else (spot - strike)
            px = max(0.5, (max(0.0, -distance) + 60.0 * 2.718 ** (-abs(distance) / 120.0)) * premium_scale)
            rows.append({"strike": float(strike), "side": side, "last_price": round(px, 2), "bid": round(px - 0.1, 2), "ask": round(px + 0.1, 2)})
    return {"timestamp": ts.isoformat(), "spot": spot, "expiry": expiry, "option_chain": rows, "support": 25400.0, "resistance": 25800.0}


def _day(start_spot: float = 25500.0, expiry: str = "2026-12-22", decay: bool = True, drift: float = 0.0):
    start = datetime(2026, 12, 22, 3, 45, tzinfo=timezone.utc)  # 09:15 IST
    for i in range(0, 375, 1):
        spot = start_spot + (10 if i % 2 else -10) + drift * i
        yield _snap(start + timedelta(minutes=i), spot, expiry, (1.0 - i / 500.0) if decay else 1.0)


def test_strikes_respect_minimum_distance_and_walls():
    legs = condor_strikes(25510.0, support=25300.0, resistance=25800.0)
    assert legs == [(25800.0, "CE", -1), (25900.0, "CE", 1), (25300.0, "PE", -1), (25200.0, "PE", 1)]
    near = condor_strikes(25510.0, support=25480.0, resistance=25550.0)
    assert near[0][0] == 25650.0 and near[2][0] == 25400.0


def test_expiry_day_quiet_open_sells_one_condor_and_banks_decay():
    with learning_store.isolated_store():
        book = RangeCondorBook()
        states = [book.process(s) for s in _day()]
    opened = [s for s in states if s.get("status") == "OPENED"]
    closed = [s for s in states if s.get("status") == "CLOSED"]
    assert len(opened) == 1 and len(closed) == 1
    trade = closed[0]["trade"]
    assert opened[0]["trade"]["entry_timestamp"][11:16] == "04:45"  # 10:15 IST
    assert trade["gross_pnl"] > 0 and trade["orders_placed"] == 0
    assert trade["max_loss"] == round((100 - trade["credit"]) * trade["quantity"], 2)


def test_no_condor_on_a_non_expiry_day_by_default():
    with learning_store.isolated_store():
        book = RangeCondorBook()
        states = [book.process(s) for s in _day(expiry="2026-12-29")]
    assert not [s for s in states if s.get("status") in {"OPENED", "CLOSED"}]
    assert "EXPIRY_DAY" in states[-1].get("reasons", [])


def test_range_break_closes_the_condor():
    with learning_store.isolated_store():
        book = RangeCondorBook()
        states = [book.process(s) for s in _day(decay=False, drift=1.5)]
    closed = [s["trade"] for s in states if s.get("status") == "CLOSED"]
    assert closed and closed[0]["exit_reason"] in {"RANGE_BREAK_UP", "CONDOR_STOP_LOSS"}


def test_disabled_book_does_nothing(monkeypatch):
    monkeypatch.setattr(range_condor, "CONDOR_ENABLED", False)
    with learning_store.isolated_store():
        book = RangeCondorBook()
        assert {book.process(s)["status"] for s in _day()} == {"DISABLED"}
