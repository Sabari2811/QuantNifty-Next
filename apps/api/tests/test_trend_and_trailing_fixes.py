"""Fixes from the 18-Dec-2026 review: trend-continuation entry and trailing after target."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from quantnifty import live_paper_manager as manager_module
from quantnifty.live_paper_manager import LivePaperManager
from quantnifty.vwap_trend import FuturesVWAP, vwap_trend

from test_paper_ledger import _decision, _snapshot

IST = ZoneInfo("Asia/Kolkata")


def _tracker(closes, start=datetime(2026, 12, 18, 11, 0, tzinfo=IST)):
    tracker = FuturesVWAP()
    prev = closes[0]
    for i, close in enumerate(closes):
        tracker.add_candle((start + timedelta(minutes=i)).timestamp(), prev, close, 1000.0)
        prev = close
    return tracker, start + timedelta(minutes=len(closes))


def _grind_then_breakout(pullback=20.0):
    # A steady climb with no return to VWAP, a held pullback, then a new high.
    closes = [25700 + i * 1.5 for i in range(70)]
    top = closes[-1]
    closes += [top - pullback * k / 5 for k in range(1, 6)]
    closes += [top - pullback + 4 * k for k in range(1, 6)]
    closes.append(top + 3)
    return closes


def test_trend_breakout_fires_on_a_slow_grind_without_vwap_pullback():
    tracker, now = _tracker(_grind_then_breakout())
    verdict = vwap_trend(tracker.completed_before(now.isoformat()), now.isoformat(), 25760.0)
    assert verdict["take_trade"] is True
    assert verdict["direction"] == "BULLISH"
    assert verdict["method"] == "FUTURES_VWAP_TREND_BREAKOUT"
    assert 30.0 <= verdict["stop_points"] <= 75.0
    assert verdict["target_points"] == verdict["stop_points"] * 2


def test_trend_breakout_needs_a_real_pullback():
    tracker, now = _tracker(_grind_then_breakout(pullback=5.0))
    verdict = vwap_trend(tracker.completed_before(now.isoformat()), now.isoformat(), 25760.0)
    assert verdict["take_trade"] is False


def test_trend_breakout_respects_last_entry_time():
    tracker, now = _tracker(_grind_then_breakout(), start=datetime(2026, 12, 18, 14, 0, tzinfo=IST))
    verdict = vwap_trend(tracker.completed_before(now.isoformat()), now.isoformat(), 25760.0)
    assert verdict["take_trade"] is False and "ENTRY_WINDOW" in verdict["reasons"]


def _manager(monkeypatch, recorded):
    monkeypatch.setattr(manager_module, "record_outcome", recorded.append)
    monkeypatch.setattr(manager_module.LivePaperManager, "_recover", lambda self: None)
    monkeypatch.setattr(manager_module, "claim_paper_trade_lock", lambda day, trade_id: True)
    monkeypatch.setattr(manager_module, "release_paper_trade_lock", lambda day, trade_id: True)
    monkeypatch.setattr(manager_module, "evaluate_paper_entry", lambda *args, **kwargs: {"applied": True, "action": "TAKE_TRADE", "allowed": True, "reason": "TEST_ENTRY"})
    monkeypatch.setattr(manager_module, "current_day", lambda: "2026-09-10")
    monkeypatch.setattr(manager_module, "kill_switch_state", lambda day=None: {"active": False, "day": day or "2026-09-10"})
    return LivePaperManager()


def test_target_arms_a_trailing_stop_that_locks_the_target(monkeypatch):
    recorded = []
    manager = _manager(monkeypatch, recorded)
    manager.process(_snapshot(), _decision())  # entry 112, stop 60, target 216
    hit = manager.process(_snapshot(ts="2026-09-10T04:10:00+00:00", spot=23660, bid=220, ask=222), _decision())
    assert hit["status"] == "OPEN"  # target reached, but it trails instead of exiting
    assert hit["trade"]["trailing_stop"]["armed"] and 112 < hit["trade"]["trailing_stop"]["floor"] < 216
    run = manager.process(_snapshot(ts="2026-09-10T04:20:00+00:00", spot=23750, bid=290, ask=292), _decision())
    assert run["status"] == "OPEN"
    floor = run["trade"]["trailing_stop"]["floor"]
    assert floor > hit["trade"]["trailing_stop"]["floor"]  # moved up under the new high
    close = manager.process(_snapshot(ts="2026-09-10T04:25:00+00:00", spot=23700, bid=floor - 1, ask=floor + 1), _decision())
    assert close["status"] == "CLOSED"
    assert recorded[-1]["exit_reason"] == "TRAILING_STOP"
    assert recorded[-1]["realized_pnl"] > 0


def test_fixed_target_exit_can_be_restored(monkeypatch):
    monkeypatch.setattr(manager_module, "TRAIL_AFTER_TARGET", False)
    recorded = []
    manager = _manager(monkeypatch, recorded)
    manager.process(_snapshot(), _decision())
    close = manager.process(_snapshot(ts="2026-09-10T04:10:00+00:00", spot=23660, bid=220, ask=222), _decision())
    assert close["status"] == "CLOSED" and recorded[-1]["exit_reason"] == "DELTA_PREMIUM_TARGET"
