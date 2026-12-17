"""Failed-break exit and bounce/rejection entry."""
from __future__ import annotations

from quantnifty import live_paper_manager as manager_module
from quantnifty.intrade_reversal_guard import evaluate_failed_break
from quantnifty.level_reaction import level_reaction, level_reaction_signal
from quantnifty.live_paper_manager import LivePaperManager
from quantnifty.paper_entry_gate import MOMENTUM_STRATEGIES
from quantnifty.snapshot_history import SnapshotHistory


def _ts(minute: int, second: int = 0) -> str:
    return f"2026-12-17T04:{minute:02d}:{second:02d}+00:00"


# ---------- failed-break exit ----------

def test_bearish_break_fails_after_reclaim_held_60s_over_two_snapshots():
    state: dict = {}
    first = evaluate_failed_break("BEARISH", 25500, {"spot": 25511, "timestamp": _ts(30, 0)}, state)
    assert first["action"] == "WARN_FAILED_LEVEL" and first["snapshots_beyond"] == 1
    mid = evaluate_failed_break("BEARISH", 25500, {"spot": 25512, "timestamp": _ts(30, 30)}, first["state"])
    assert mid["action"] == "WARN_FAILED_LEVEL"
    done = evaluate_failed_break("BEARISH", 25500, {"spot": 25515, "timestamp": _ts(31, 0)}, mid["state"])
    assert done["action"] == "FAILED_BREAK" and done["held_seconds"] == 60.0


def test_dip_back_resets_the_failed_break_timer():
    state = evaluate_failed_break("BEARISH", 25500, {"spot": 25512, "timestamp": _ts(30, 0)}, {})["state"]
    back = evaluate_failed_break("BEARISH", 25500, {"spot": 25505, "timestamp": _ts(30, 40)}, state)
    assert back["action"] == "HOLD" and back["state"] == {}
    again = evaluate_failed_break("BEARISH", 25500, {"spot": 25512, "timestamp": _ts(31, 10)}, back["state"])
    assert again["action"] == "WARN_FAILED_LEVEL"


def test_poke_inside_buffer_holds_and_bullish_mirror_and_bounce_reason():
    assert evaluate_failed_break("BEARISH", 25500, {"spot": 25509, "timestamp": _ts(30)}, {})["action"] == "HOLD"
    state = evaluate_failed_break("BULLISH", 25500, {"spot": 25489, "timestamp": _ts(30)}, {}, "BOUNCE")["state"]
    out = evaluate_failed_break("BULLISH", 25500, {"spot": 25480, "timestamp": _ts(31, 5)}, state, "BOUNCE")
    assert out["action"] == "FAILED_BOUNCE"


def test_coarse_recording_exits_on_second_snapshot_and_no_level_holds():
    state = evaluate_failed_break("BEARISH", 25500, {"spot": 25520, "timestamp": _ts(30)}, {})["state"]
    assert evaluate_failed_break("BEARISH", 25500, {"spot": 25520, "timestamp": _ts(35)}, state)["action"] == "FAILED_BREAK"
    assert evaluate_failed_break("BEARISH", None, {"spot": 25600, "timestamp": _ts(30)}, {})["action"] == "HOLD"
    assert evaluate_failed_break("BEARISH", 25500, {"spot": 25600, "timestamp": _ts(30)}, {}, buffer_points=0)["action"] == "HOLD"


# ---------- bounce / rejection entry ----------

def _chain(pe_oi: float, ce_oi: float, ce_price: float = 180.0, ce_volume: float = 500000, pe_price: float = 150.0, pe_volume: float = 800000):
    return [
        {"strike": 25500.0, "side": "PE", "oi": pe_oi, "last_price": pe_price, "volume": pe_volume},
        {"strike": 25500.0, "side": "CE", "oi": ce_oi, "last_price": ce_price, "volume": ce_volume},
    ]


def _snap(minute: int, spot: float, pe_oi: float, ce_oi: float, support: float = 25500.0, resistance: float = 26000.0, **kw):
    return {"timestamp": _ts(minute), "spot": spot, "support": support, "resistance": resistance, "option_chain": _chain(pe_oi, ce_oi, **kw)}


def _bounce_window():
    return [
        _snap(5, 25530, 7_000_000, 6_000_000),           # above the wall
        _snap(7, 25510, 7_050_000, 6_050_000),           # coming down
        _snap(9, 25494, 7_100_000, 6_100_000, support=25000, resistance=25500),  # tag: 6 pts poke through
        _snap(11, 25512, 7_150_000, 6_120_000),
    ]


def test_bullish_bounce_needs_tag_move_and_put_writing():
    window = _bounce_window()
    previous = _snap(12, 25520, 7_200_000, 6_130_000, ce_price=185.0, ce_volume=510000)
    current = _snap(13, 25530, 7_300_000, 6_120_000, ce_price=192.0, ce_volume=530000)
    result = level_reaction(current, window, previous)
    assert result["take_trade"] and result["direction"] == "BULLISH" and result["kind"] == "BOUNCE"
    assert result["level"] == 25500.0 and result["tag_spot"] == 25494
    assert result["fresh_writing"] and result["confidence"] >= 60


def test_call_writing_at_the_wall_blocks_the_bounce():
    window = _bounce_window()
    previous = _snap(12, 25520, 7_200_000, 6_130_000, ce_price=185.0)
    current = _snap(13, 25530, 7_200_000, 6_400_000, ce_price=192.0)  # CE built more than PE
    result = level_reaction(current, window, previous)
    assert not result["take_trade"]
    assert "OI_AT_WALL" in result["bullish"]["reasons"]


def test_touch_without_move_away_or_deep_break_is_not_a_bounce():
    window = _bounce_window()
    previous = _snap(12, 25515, 7_200_000, 6_130_000, ce_price=185.0)
    small = _snap(13, 25518, 7_400_000, 6_000_000, ce_price=192.0)
    assert "MOVED_AWAY" in level_reaction(small, window, previous)["bullish"]["reasons"]
    deep = [_snap(5, 25530, 7e6, 6e6), _snap(9, 25470, 7.1e6, 6.1e6, support=25000, resistance=25500)]  # 30 pts through
    current = _snap(13, 25530, 7_400_000, 6_000_000, ce_price=192.0)
    assert "WALL_TAGGED" in level_reaction(current, deep, previous)["bullish"]["reasons"]


def test_slide_from_the_wall_is_a_break_not_a_rejection():
    # Opened at the 25500 wall and slid: no approach from below, so no bearish rejection.
    window = [_snap(2, 25505, 7e6, 6e6), _snap(3, 25490, 7e6, 6.1e6, support=25000, resistance=25500)]
    previous = _snap(4, 25480, 7e6, 6.2e6, support=25000, resistance=25500, pe_price=160.0)
    current = _snap(5, 25472, 6.9e6, 6.5e6, support=25000, resistance=25500, pe_price=167.0)
    result = level_reaction(current, window, previous)
    assert not result["take_trade"]
    assert "APPROACHED_WALL" in result["bearish"]["reasons"]


def test_bearish_rejection_mirrors_bounce():
    window = [
        _snap(5, 25470, 7e6, 6_000_000, support=25000, resistance=25500),
        _snap(9, 25506, 7e6, 6_050_000, support=25500, resistance=26000),  # poke 6 above the CE wall
    ]
    previous = _snap(12, 25480, 7e6, 6_200_000, support=25000, resistance=25500, pe_price=150.0)
    current = _snap(13, 25472, 6_950_000, 6_300_000, support=25000, resistance=25500, pe_price=158.0)
    result = level_reaction(current, window, previous)
    assert result["take_trade"] and result["direction"] == "BEARISH" and result["kind"] == "REJECTION"


def test_bounce_signal_keeps_raw_direction_and_strategy_has_direction_slot():
    reaction = {"direction": "BULLISH", "kind": "BOUNCE", "level": 25500.0, "confidence": 65.0, "take_trade": True}
    signal = level_reaction_signal({"direction": "BEARISH", "confidence": 72, "adaptive": {"selected_strategy": "early_accumulation"}}, reaction)
    assert signal["direction"] == "BULLISH" and signal["adaptive"]["selected_strategy"] == "level_bounce"
    assert signal["adaptive"]["raw_direction"] == "BEARISH" and signal["level_reaction"]["raw_direction"] == "BEARISH"
    assert "level_bounce" in MOMENTUM_STRATEGIES


def test_history_window_returns_recent_snapshots_only():
    history = SnapshotHistory(60)
    for minute in range(0, 20):
        history.add({"timestamp": _ts(minute), "spot": minute})
    window = history.window({"timestamp": _ts(20)}, 600)
    assert [item["spot"] for item in window] == list(range(10, 20))
    assert history.window({"timestamp": _ts(20)}, 0) == []


# ---------- manager wiring ----------

def _manager(monkeypatch, recorded):
    monkeypatch.setattr(manager_module, "record_outcome", recorded.append)
    monkeypatch.setattr(manager_module.LivePaperManager, "_recover", lambda self: None)
    monkeypatch.setattr(manager_module, "claim_paper_trade_lock", lambda day, trade_id: True)
    monkeypatch.setattr(manager_module, "release_paper_trade_lock", lambda day, trade_id: True)
    monkeypatch.setattr(manager_module, "evaluate_paper_entry", lambda *a, **k: {"applied": True, "action": "TAKE_TRADE", "allowed": True, "reason": "TEST"})
    monkeypatch.setattr(manager_module, "current_day", lambda: "2026-12-17")
    monkeypatch.setattr(manager_module, "kill_switch_state", lambda day=None: {"active": False, "day": day or "2026-12-17"})
    return LivePaperManager()


def _decision(direction="BEARISH", strategy="early_accumulation", level=25500.0, signal_direction=None, raw=None):
    side = "PE" if direction == "BEARISH" else "CE"
    signal = {"direction": signal_direction or direction, "confidence": 70, "evidence": [], "rationale": [], "adaptive": {"selected_strategy": strategy}}
    if strategy == "level_bounce":
        signal["level_reaction"] = {"level": level, "raw_direction": raw}
        signal["adaptive"]["raw_direction"] = raw
    return {
        "strategy": "adaptive", "decision_action": "TAKE_TRADE", "signal": signal,
        "risk": {"approved": True, "gates": {}, "reasons": [], "confirmation": {"level": level}},
        "execution_plan": {"instrument": {"security_id": "1", "strike": 25500, "side": side}, "stop_points": 200, "target_points": 400},
    }


def _tick(minute, second, spot, side="PE", price=150.0):
    return {"timestamp": _ts(minute, second), "spot": spot, "option_chain": [{"security_id": "1", "strike": 25500, "side": side, "bid": price, "ask": price + 0.5, "last_price": price, "delta": 0.5 if side == "CE" else -0.5}]}


def test_manager_exits_short_on_failed_break(monkeypatch):
    recorded: list = []
    manager = _manager(monkeypatch, recorded)
    assert manager.process(_tick(15, 0, 25498), _decision())["status"] == "OPEN"
    assert recorded[0]["entry_level"] == 25500.0 and recorded[0]["entry_level_kind"] == "BREAK"
    hold = manager.process(_tick(16, 0, 25512), _decision())
    assert hold["status"] == "OPEN" and hold["failed_level_guard"]["action"] == "WARN_FAILED_LEVEL"
    out = manager.process(_tick(17, 0, 25513), _decision())
    assert out["status"] == "CLOSED" and recorded[-1]["exit_reason"] == "FAILED_BREAK"


def test_bounce_trade_ignores_the_signal_it_was_taken_against(monkeypatch):
    recorded: list = []
    manager = _manager(monkeypatch, recorded)
    entry = _decision("BULLISH", "level_bounce", 25500.0, raw="BEARISH")
    assert manager.process(_tick(17, 0, 25535, "CE", 250.0), entry)["status"] == "OPEN"
    assert recorded[0]["entry_level_kind"] == "BOUNCE" and recorded[0]["entry_raw_direction"] == "BEARISH"
    bearish = {**_decision("BEARISH"), "signal": {"direction": "BEARISH", "confidence": 80, "context_alignment": {"aligned": 3}}}
    for second in (5, 10, 15):
        result = manager.process(_tick(18, second, 25530, "CE", 248.0), bearish)
        assert result["status"] == "OPEN"
        assert result["reversal_guard"]["action"] != "EXIT_REVERSAL"
    manager.process(_tick(19, 0, 25488, "CE", 240.0), bearish)
    out = manager.process(_tick(20, 0, 25485, "CE", 238.0), bearish)
    assert out["status"] == "CLOSED" and recorded[-1]["exit_reason"] == "FAILED_BOUNCE"
