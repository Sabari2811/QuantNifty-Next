from __future__ import annotations

from datetime import date, datetime

from quantnifty.decision_validation import validate_snapshot
from quantnifty.exchange_calendar import calendar_status, is_trading_day
from quantnifty.market_session import IST, market_session_state, seconds_until_next_open
from quantnifty.session_policy import session_phase
from quantnifty.snapshot_history import StaleFeedDetector


def test_nse_holidays_close_the_session():
    christmas = datetime(2026, 12, 25, 10, 0, tzinfo=IST)
    state = market_session_state(christmas)
    assert state["open"] is False and state["reason"] == "exchange_holiday" and state["holiday"] == "Christmas"
    assert session_phase({"timestamp": christmas.isoformat()})["decision_enabled"] is False
    assert not is_trading_day(date(2026, 1, 15))  # ad-hoc closure circular
    assert is_trading_day(date(2026, 12, 24))
    assert market_session_state(datetime(2026, 12, 24, 10, 0, tzinfo=IST))["open"] is True


def test_next_open_skips_holiday_and_weekend():
    # Thursday 24 Dec after close -> Fri 25 Dec holiday, weekend -> Mon 28 Dec 09:15.
    now = datetime(2026, 12, 24, 16, 0, tzinfo=IST)
    expected = datetime(2026, 12, 28, 9, 15, tzinfo=IST)
    assert seconds_until_next_open(now) == (expected - now).total_seconds()


def test_extra_holidays_and_uncovered_years(monkeypatch):
    monkeypatch.setenv("QUANTNIFTY_EXTRA_HOLIDAYS", "2027-01-26, bad")
    assert market_session_state(datetime(2027, 1, 26, 10, 0, tzinfo=IST))["reason"] == "exchange_holiday"
    assert calendar_status(date(2027, 1, 4))["covered"] is False
    assert calendar_status(date(2026, 6, 1))["covered"] is True


def _snap(ts: str, ltp: float = 100.0) -> dict:
    return {"timestamp": ts, "spot": 24000.0, "data_integrity": "LIVE_PROVIDER",
            "option_chain": [{"security_id": "1", "last_price": ltp, "oi": 10, "volume": 5}]}


def test_frozen_feed_blocks_live_entries_but_not_replay():
    detector = StaleFeedDetector(stale_seconds=120)
    assert detector.mark(_snap("2026-12-11T04:00:00+00:00"))["provider_stale"] is False
    assert detector.mark(_snap("2026-12-11T04:01:00+00:00"))["provider_stale"] is False
    frozen = detector.mark(_snap("2026-12-11T04:02:00+00:00"))
    assert frozen["provider_stale"] is True
    assert "stale_provider_data" in validate_snapshot(frozen, "LIVE")["errors"]
    moved = detector.mark(_snap("2026-12-11T04:02:05+00:00", ltp=100.5))
    assert moved["provider_stale"] is False and validate_snapshot(moved, "LIVE")["valid"]
