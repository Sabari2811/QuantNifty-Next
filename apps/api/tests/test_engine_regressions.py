"""Regression tests for the logic bugs found in the 2026-12-11 code review."""
from __future__ import annotations

import asyncio
import math

from quantnifty.institutional_engine import final_decision, gamma_flip_detector, gamma_sign, institutional_signal, oi_flow_analyzer, risk_engine
from quantnifty.market_data import analytics, dealer_delta_exposure, near_atm_liquidity_score
from quantnifty.snapshot_history import SnapshotHistory


def _chain(spot: float = 24000.0, call_oi: float = 100000, put_oi: float = 100000) -> list[dict]:
    rows = []
    for strike in range(23500, 24550, 50):
        d = 1 / (1 + math.exp(-(spot - strike) / 200))
        for side, delta, oi in (("CE", d, call_oi), ("PE", d - 1, put_oi)):
            rows.append({"strike": float(strike), "side": side, "expiry": "2026-12-16", "security_id": f"{strike}{side}", "trading_symbol": "",
                         "last_price": 100.0, "previous_close": 100.0, "oi": oi, "previous_oi": oi, "volume": 1000.0,
                         "bid": 99.5, "ask": 100.5, "bid_qty": 75, "ask_qty": 75, "iv": 12.0, "delta": delta, "gamma": 0.001, "theta": -5.0, "vega": 10.0})
    return rows


# Bug 1: DEX was negative on every chain, so dealer delta always read BEARISH.
def test_dex_is_neutral_on_symmetric_chain_and_follows_open_interest():
    symmetric = analytics(24000.0, _chain())
    signal = institutional_signal(symmetric)
    assert signal["dealer"]["delta_pressure"] == "NEUTRAL"
    put_heavy = dealer_delta_exposure(_chain(put_oi=300000))[0]
    call_heavy = dealer_delta_exposure(_chain(call_oi=300000))[0]
    assert put_heavy > 0 > call_heavy


# Bug 2: POSITIVE_GAMMA / NEGATIVE_GAMMA labels never matched the gates.
def test_gamma_labels_are_normalised_for_gates():
    assert gamma_sign("NEGATIVE_GAMMA") == gamma_sign("NEGATIVE") == "NEGATIVE"
    assert gamma_sign("POSITIVE_GAMMA") == "POSITIVE"
    below = gamma_flip_detector({"spot": 23900, "gamma_flip": 24000})
    signal = {"direction": "BULLISH", "confidence": 80, "gamma": below, "volatility": {"regime": "VOL_EXPANSION"}, "context_alignment": {}}
    risk = risk_engine({"spot": 23900, "liquidity_score": 90, "timestamp": "2026-12-11T05:00:00+00:00"}, signal, "gamma_blast", "BACKTEST")
    assert risk["gates"]["gamma_regime"] is True


# Bug 3: put long build-up was counted as bullish.
def test_oi_flow_reads_put_buildup_as_bearish():
    rows = [{"side": "PE", "strike": 24000, "oi": 2000, "previous_oi": 1000, "last_price": 120, "previous_close": 100}]
    assert oi_flow_analyzer({"option_chain": rows})["bias"] == "BEARISH"
    rows[0]["side"] = "CE"
    assert oi_flow_analyzer({"option_chain": rows})["bias"] == "BULLISH"


# Bug 4: contracts came from the analytics bias, not the final direction.
def test_execution_plan_picks_contract_for_final_direction():
    from quantnifty.institutional_engine import _decision_strike_selection, execution_plan
    snap = analytics(24000.0, _chain())
    snap["strike_selection"] = {"eligible": False, "candidates": []}  # what a NEUTRAL analytics bias produced
    signal = {"direction": "BEARISH", "adaptive": {"selected_strategy": "directional"}}
    snap["strike_selection"] = _decision_strike_selection(snap, signal, "adaptive")
    plan = execution_plan(snap, signal, {"approved": True})
    assert plan["instrument"]["side"] == "PE"
    blast = _decision_strike_selection(analytics(24000.0, _chain()), {"direction": "BULLISH", "adaptive": {"selected_strategy": "gamma_blast"}}, "adaptive")
    assert blast["strategy"] == "GAMMA_BLAST" and all(c["classification"] == "OTM" for c in blast["candidates"])


# Bug 5: confirmation compared against whatever the last poll was.
def test_history_returns_snapshot_from_lookback_window_only():
    history = SnapshotHistory(lookback_seconds=60, tolerance_seconds=60)
    for second in range(0, 120, 2):
        history.add({"timestamp": f"2026-12-11T04:00:{second % 60:02d}+00:00" if second < 60 else f"2026-12-11T04:01:{second - 60:02d}+00:00", "n": second})
    now = {"timestamp": "2026-12-11T04:02:00+00:00"}
    previous = history.previous_for(now)
    assert previous is not None and previous["n"] == 60
    assert SnapshotHistory(60).previous_for(now) is None
    fresh = SnapshotHistory(60)
    fresh.add({"timestamp": "2026-12-11T04:01:58+00:00"})
    assert fresh.previous_for(now) is None  # too recent: fail closed rather than compare 2 s apart


# Bug 6 and 15: key levels and liquidity.
def test_support_and_resistance_never_collapse_onto_spot():
    snap = analytics(24000.0, _chain())
    assert snap["support"] < 24000 < snap["resistance"]
    assert near_atm_liquidity_score(24000.0, _chain()) == 90.0
    no_quotes = [dict(r, bid=0.0, ask=0.0) for r in _chain()]
    assert near_atm_liquidity_score(24000.0, no_quotes) == 0.0


# Bug 7: the live monitor's chain fallback raised NameError.
def test_live_monitor_falls_back_to_chain_when_quote_api_fails(monkeypatch):
    from quantnifty import main
    from quantnifty.paper_trade_tracker import PaperTrade
    original = dict(main.cache)

    async def fail_api_get(*args, **kwargs):
        raise RuntimeError("HTTP 503")

    row = _chain()[0]
    try:
        monkeypatch.setattr(main, "is_live_market_session", lambda: True)
        monkeypatch.setattr(main, "api_get", fail_api_get)
        main.cache["snapshot"] = {"spot": 24000.0, "timestamp": "2026-12-11T05:00:00+00:00", "option_chain": [row], "intelligence": {}}
        main.live_paper.active = PaperTrade("T1", "directional", "BULLISH", "2026-12-11T05:00:00+00:00", 24000.0)
        main.live_paper.instrument = {"security_id": row["security_id"], "strike": row["strike"], "side": "CE"}
        main.live_paper.entry_price = 100.0
        result = asyncio.run(main.paper_live_monitor())
        assert result["status"] == "OPEN"
        assert result["quote_source"] == "LIVE_PROVIDER_OPTION_CHAIN_SNAPSHOT"
        assert result["quote_degraded"] is True
    finally:
        main.live_paper.active = None
        main.live_paper.instrument = None
        main.cache.clear()
        main.cache.update(original)


# Bug 9: replay endpoints passed the strategy into the mode argument.
def test_replay_endpoint_honours_requested_strategy():
    from fastapi.testclient import TestClient
    from quantnifty import main
    snap = analytics(24000.0, _chain())
    snap["timestamp"] = "2026-12-11T05:00:00+00:00"
    body = TestClient(main.app).post("/api/v1/replay/decisions", json={"snapshots": [snap], "strategy": "gamma_blast"}).json()
    assert body["decision_stack"]["strategy"] == "gamma_blast"
    assert body["decision_stack"]["results"][0]["decision"]["mode"] == "REPLAY"


def test_history_accepts_previous_bar_for_coarse_recordings_but_not_across_days():
    history = SnapshotHistory(lookback_seconds=60, tolerance_seconds=60)
    history.add({"timestamp": "2026-12-11T04:00:00+00:00", "n": 1})
    assert history.previous_for({"timestamp": "2026-12-11T04:05:00+00:00"})["n"] == 1  # 5-minute bars
    assert history.previous_for({"timestamp": "2026-12-11T04:30:00+00:00"}) is None  # gap too large
    overnight = SnapshotHistory(60)
    overnight.add({"timestamp": "2026-12-10T09:59:00+00:00"})
    assert overnight.previous_for({"timestamp": "2026-12-11T03:50:00+00:00"}) is None
