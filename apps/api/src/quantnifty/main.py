from __future__ import annotations

import asyncio
import json
import math
import os
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from quantnifty.market_brain import decide_tick, decision_intelligence
from quantnifty.level_reaction import BOUNCE_WINDOW_SECONDS
from quantnifty.replay import normalize_candles, replay, summary, to_dict
from quantnifty.strike_selector import select_strikes
from quantnifty.snapshot_history import SnapshotHistory, StaleFeedDetector
from quantnifty.market_data import IndstocksClient, analytics, expected_move_value, flatten_chain, futures_candles, futures_quote, max_pain, norm_leg, num, resolve_nifty_future  # noqa: F401  shared with the Streamlit app
from quantnifty.vwap_trend import FUTURES_SCRIP, VWAP_TREND_BARS, FuturesVWAP, vwap_trend
from quantnifty.institutional_engine import final_decision, replay_signal_stack
from quantnifty.backtest import BacktestConfig, run_backtest, validation_report
from quantnifty.recording_api import router as recording_router
from quantnifty.research_api import router as research_router
from quantnifty.paper_ledger_api import router as paper_ledger_router
from quantnifty.decision_validation import validate_snapshot
from quantnifty.learning_store import learning_status, record_decision, record_snapshot
from quantnifty.paper_trade_audit_api import router as paper_trade_audit_router
from quantnifty.after_market_scheduler import after_market_loop
from quantnifty.live_paper_manager import LivePaperManager, _delta_premium_levels, _leg
from quantnifty.paper_control import kill_switch_state
from quantnifty.retest_strategy import retest_strategy
from quantnifty.policy_runtime import load_future_policy
from quantnifty.market_session import closed_payload, is_live_market_session, market_session_state, seconds_until_next_open

BASE = "https://api.indstocks.com"
TOKEN = (os.getenv("INDSTOCKS_API_TOKEN") or os.getenv("INDSTOCKS_TOKEN") or "").strip()
NIFTY_ID = os.getenv("NIFTY_SECURITY_ID", "40000001")
NIFTY_SCRIP_CODE = os.getenv("NIFTY_SCRIP_CODE", "NSE_40000001")
EXPIRY = os.getenv("NIFTY_EXPIRY", "").strip()
POLL_SECONDS = max(2.0, float(os.getenv("POLL_SECONDS", "2")))
IST = ZoneInfo("Asia/Kolkata")

app = FastAPI(title="QuantNifty Next", version="1.9.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"])
cache: dict[str, Any] = {"snapshot": None, "previous_snapshot": None, "decision": None, "updated_at": None}
snapshot_history = SnapshotHistory()
stale_feed = StaleFeedDetector()
app.include_router(recording_router)
app.include_router(research_router)
app.include_router(paper_ledger_router)
app.include_router(paper_trade_audit_router)
live_paper = LivePaperManager()
active_policy: dict[str, Any] | None = None
last_decision_evidence_at = 0.0
INTELLIGENCE_SCHEMA_VERSION = "market-intelligence-v2"
INTELLIGENCE_REQUIRED_FIELDS = (
    "market_state", "events", "move_attribution", "signal_dna", "pressure_map",
    "decision", "institutional_signal", "risk_engine", "execution_plan",
    "entry_scenario", "entry_scenarios", "final_decision", "latency",
)

async def api_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    if not TOKEN: raise RuntimeError("INDSTOCKS_API_TOKEN is not configured")
    headers = {"Authorization": TOKEN, "Accept": "application/json"}
    last = "provider request failed"
    for attempt in range(4):
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.get(BASE + path, params=params, headers=headers)
            if response.status_code == 429 or response.status_code >= 500:
                last = f"HTTP {response.status_code}"; await asyncio.sleep(0.5 * (2**attempt)); continue
            if response.status_code >= 400:
                try: payload = response.json()
                except Exception: payload = {}
                detail = payload.get("debug_info") or payload.get("message") or payload.get("error")
                raise RuntimeError(f"HTTP {response.status_code}: {detail or 'provider rejected request'}")
            return response.json()
        except RuntimeError: raise
        except Exception as exc: last = str(exc); await asyncio.sleep(0.5 * (2**attempt))
    raise RuntimeError(last)

def intelligence_contract(intelligence: dict[str, Any] | None) -> dict[str, Any]:
    value = intelligence if isinstance(intelligence, dict) else {}
    missing = [field for field in INTELLIGENCE_REQUIRED_FIELDS if field not in value]
    return {
        "schema_version": INTELLIGENCE_SCHEMA_VERSION,
        "status": "OK" if not missing else "INCOMPLETE",
        "missing": missing,
    }


def decision_evidence(data: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    risk = decision.get("risk") if isinstance(decision.get("risk"), dict) else {}
    confirmation = risk.get("confirmation") if isinstance(risk.get("confirmation"), dict) else {}
    signal = decision.get("signal") if isinstance(decision.get("signal"), dict) else {}
    adaptive = signal.get("adaptive") if isinstance(signal.get("adaptive"), dict) else {}
    return {
        "timestamp": data.get("timestamp"),
        "spot": data.get("spot"),
        "status": decision.get("status"),
        "decision_action": decision.get("validation", {}).get("decision_action") if isinstance(decision.get("validation"), dict) else None,
        "direction": signal.get("direction"),
        "confidence": signal.get("confidence"),
        "selected_strategy": adaptive.get("selected_strategy"),
        "risk_approved": risk.get("approved"),
        "risk_reasons": risk.get("reasons") or [],
        "confirmation": {
            "take_trade": confirmation.get("take_trade"),
            "status": confirmation.get("status"),
            "reasons": confirmation.get("reasons") or [],
            "level": confirmation.get("level"),
            "displacement_points": confirmation.get("displacement_points"),
            "supporting_confirmations": confirmation.get("supporting_confirmations"),
        },
        "intelligence_contract": data.get("intelligence_contract"),
        "trading": decision.get("trading"),
    }


# NIFTY futures VWAP for the trend-continuation entry. The Streamlit LiveEngine
# already fed this; the API loop did not, so the VWAP trend entry never fired here.
futures_state: dict[str, Any] = {"scrip": FUTURES_SCRIP or None, "tracker": FuturesVWAP(), "seeded_day": None, "error": None}


async def _fetch_futures() -> dict[str, Any] | None:
    """Futures price + day volume. A failure never blocks the chain cycle."""
    if VWAP_TREND_BARS <= 0 or not TOKEN:
        return None
    client = IndstocksClient(TOKEN)
    try:
        if not futures_state["scrip"]:
            futures_state["scrip"] = await resolve_nifty_future(client)
        scrip = futures_state["scrip"]
        if not scrip:
            raise RuntimeError("no NIFTY future found in the instruments list")
        now = datetime.now(IST)
        day = now.date().isoformat()
        if futures_state["seeded_day"] != day:
            # Seed the whole session's bars (also after a restart) so VWAP is complete.
            start = now.replace(hour=9, minute=15, second=0, microsecond=0)
            tracker = FuturesVWAP()
            for candle in await futures_candles(client, scrip, start, now):
                ts = float(candle.get("ts") or 0)
                if ts + 60 <= now.timestamp():
                    tracker.add_candle(ts, float(candle.get("o") or 0), float(candle.get("c") or 0), float(candle.get("v") or 0))
            futures_state["tracker"] = tracker
            futures_state["seeded_day"] = day
        quote = await futures_quote(client, scrip)
        futures_state["error"] = None
        return quote
    except Exception as exc:
        futures_state["error"] = f"{type(exc).__name__}: {exc}"
        return None


async def snapshot() -> dict[str, Any]:
    if not is_live_market_session():
        raise RuntimeError("NSE live market session is closed; live provider access is disabled")
    expiry=EXPIRY
    if not expiry:
        response=await api_get("/market/instruments/expiries",{"underlying":"NIFTY","segment":"DERIVATIVE"}); values=response.get("data") or []
        if not isinstance(values,list) or not values: raise RuntimeError("provider returned no upcoming NIFTY expiries")
        expiry=str(values[0].get("expiry") if isinstance(values[0],dict) else values[0])
    raw=await api_get("/market/option-chain",{"exchange":"NSE","segment":"INDEX","underlying-scrip":NIFTY_ID,"expiry":expiry,"strike_count":20}); spot,rows=flatten_chain(raw)
    if spot<=0: raise RuntimeError("provider returned invalid NIFTY spot")
    if len(rows)<2: raise RuntimeError("provider returned an empty or incomplete option chain")

    # Build the complete intelligence payload before publishing it to the shared
    # cache. This prevents websocket/API consumers from ever observing a partially
    # constructed LIVE_PROVIDER snapshot.
    result=analytics(spot,rows,expiry); result["expiry"]=expiry
    # Confirmation compares against a snapshot from a fixed lookback, not the
    # last poll, so decisions don't depend on poll rate or on who fetched last.
    stale_feed.mark(result)
    previous = snapshot_history.previous_for(result)
    slow_previous = snapshot_history.slow_previous_for(result)
    level_window = snapshot_history.window(result, BOUNCE_WINDOW_SECONDS)
    trend = None
    futures = await _fetch_futures()
    if isinstance(futures, dict):
        stamp = result.get("timestamp") or datetime.now(timezone.utc).isoformat()
        tracker = futures_state["tracker"]
        tracker.add_tick(stamp, futures.get("ltp"), futures.get("volume"))
        trend = vwap_trend(tracker.completed_before(stamp), stamp, spot)
        result["futures"] = {**futures, "vwap": round(tracker.vwap, 2) if tracker.vwap else None, "bars": len(tracker.bars)}
    target_day = datetime.now(IST).date().isoformat() if active_policy is not None else None
    intelligence, decision = decide_tick(result, previous, "LIVE", active_policy, target_day, slow_previous=slow_previous, level_window=level_window, vwap_trend=trend, writer_previous=snapshot_history.writer_previous_for(result), writer_check=True)
    result["intelligence"] = intelligence
    result["intelligence_contract"] = intelligence_contract(intelligence)
    contract = result["intelligence_contract"]
    if contract["status"] != "OK":
        raise RuntimeError("intelligence payload contract incomplete: " + ",".join(contract["missing"]))

    cache["previous_snapshot"] = previous
    snapshot_history.add(result)
    cache["snapshot"] = result
    cache["decision"] = decision
    cache["updated_at"] = time.time()
    return result

async def continuous_market_refresh():
    global active_policy, last_decision_evidence_at
    while True:
        if not is_live_market_session():
            await asyncio.sleep(min(POLL_SECONDS, seconds_until_next_open()))
            continue
        try:
            data = await snapshot()
            if str(data.get("data_integrity")) == "LIVE_PROVIDER":
                try:
                    # Separate breakout-and-retest paper strategy. Read-only on the
                    # snapshot/decision; process() never raises.
                    retest_strategy.process(data, cache.get("decision"))
                except Exception:
                    pass
                try:
                    # Reuse the decision computed while building the snapshot so
                    # the UI, the recorder and the paper ledger see one decision.
                    decision = cache["decision"]
                    record_snapshot(data)
                    record_decision(data, decision)
                    live_paper.process(data, decision)
                    now = time.monotonic()
                    if now - last_decision_evidence_at >= 30.0:
                        print("QUANTNIFTY_DECISION_EVIDENCE " + json.dumps(decision_evidence(data, decision), separators=(",", ":"), default=str), flush=True)
                        last_decision_evidence_at = now
                except Exception as exc:
                    # Preserve the snapshot even when the decision/paper layer has
                    # a transient failure, and make the failure visible in Render.
                    record_snapshot(data)
                    print("QUANTNIFTY_DECISION_ERROR " + json.dumps({"timestamp": data.get("timestamp"), "error": str(exc)}, separators=(",", ":"), default=str), flush=True)
        except Exception as exc:
            print("QUANTNIFTY_SNAPSHOT_ERROR " + json.dumps({"error": str(exc)}, separators=(",", ":"), default=str), flush=True)
        await asyncio.sleep(POLL_SECONDS)

@app.on_event("startup")
async def start_background_refresh():
    global active_policy
    active_policy = load_future_policy()
    app.state.market_refresh_task=asyncio.create_task(continuous_market_refresh())
    app.state.after_market_task=asyncio.create_task(after_market_loop())

@app.on_event("shutdown")
async def stop_background_refresh():
    for task_name in ("market_refresh_task", "after_market_task"):
        task=getattr(app.state,task_name,None)
        if task:
            task.cancel()
            try: await task
            except asyncio.CancelledError: pass

@app.get("/")
def root():
    path=os.path.join(os.path.dirname(__file__),"web","index.html"); return FileResponse(path) if os.path.exists(path) else {"service":"QuantNifty Next","status":"ok"}

@app.get("/intelligence")
def intelligence_page():
    path=os.path.join(os.path.dirname(__file__),"web","intelligence.html"); return FileResponse(path)

# GET /backtest is served by recording_api (it adds the Adaptive option to the page).

def _live_provider_connected() -> bool:
    cached = cache.get("snapshot")
    updated_at = cache.get("updated_at")
    if not isinstance(cached, dict):
        return False
    try:
        updated = float(updated_at or 0)
    except (TypeError, ValueError):
        updated = 0.0
    contract = cached.get("intelligence_contract") if isinstance(cached.get("intelligence_contract"), dict) else {}
    return (
        str(cached.get("data_integrity") or "").upper() == "LIVE_PROVIDER"
        and updated > 0
        and str(contract.get("status") or "").upper() == "OK"
    )

@app.get("/health")
def health():
    state=market_session_state()
    return {"status":"ok","provider":"INDstocks","provider_configured":bool(TOKEN),"market_session":state,"live_provider_connected":_live_provider_connected(),"timestamp":datetime.now(timezone.utc).isoformat()}
@app.get("/api/v1/health")
def api_health(): return health()
@app.get("/api/v1/retest")
def retest_status() -> dict[str, Any]:
    """Isolated breakout-and-retest paper strategy: levels watched, position, own ledger."""
    return retest_strategy.status()


@app.get("/api/v1/status")
def status():
    state=market_session_state()
    return {"status":"ok","provider":"INDstocks","provider_configured":bool(TOKEN),"cached":cache["snapshot"] is not None and bool(state["open"]),"updated_at":cache["updated_at"],"refresh_interval_seconds":POLL_SECONDS,"market_session":state,"live_provider_connected":_live_provider_connected(),"trading":"DISABLED","learning":learning_status(),"active_future_policy":(active_policy or {}).get("policy"),"live_paper_status":("OPEN" if live_paper.active is not None else "IDLE"),"analytics":["OI_FLOW","PCR","GEX","DEX","VANNA_PROXY","IV_SKEW","GAMMA_FLIP","GAMMA_WALLS","MAX_PAIN","EXPECTED_MOVE","MARKET_STRUCTURE","DEALER_FLOW","LIQUIDITY","DIRECTION_SCORE","STRIKE_SELECTION","MARKET_STATE","EVENT_DETECTION","MOVE_ATTRIBUTION","SIGNAL_DNA","PRESSURE_MAP","NO_TRADE_INTELLIGENCE","INSTITUTIONAL_SIGNAL","RISK_ENGINE","FINAL_DECISION","EXECUTION_PLAN","BACKTEST_ENGINE","OOS_VALIDATION","COST_MODEL","REGIME_VALIDATION","LIVE_LEARNING_RECORDER","PAPER_OUTCOME_TRACKER","AFTER_MARKET_LAB","ADAPTIVE_POLICY"],"replay":"AVAILABLE","backtest":"AVAILABLE"}

@app.get("/api/v1/learning/status")
def learning_status_api(): return learning_status()

@app.get("/api/v1/market")
async def market():
    if not is_live_market_session():
        return closed_payload()
    cached = cache.get("snapshot")
    if cached is not None:
        return cached
    try:
        return await snapshot()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
@app.get("/api/v1/analytics")
async def analytics_api(): return await market()
async def current_snapshot() -> dict[str, Any]:
    """Serve the background loop's latest snapshot; fetch only if none exists yet.

    Read endpoints must not fetch a fresh snapshot themselves: that used to
    overwrite the shared previous snapshot, so opening the UI changed decisions.
    """
    cached = cache.get("snapshot")
    if isinstance(cached, dict):
        return cached
    return await snapshot()

@app.get("/api/v1/intelligence")
async def intelligence_api():
    if not is_live_market_session():
        return closed_payload()
    try:
        data=await current_snapshot(); return {"timestamp":data["timestamp"],"spot":data["spot"],"expiry":data.get("expiry"),"intelligence":data["intelligence"]}
    except Exception as exc: raise HTTPException(status_code=503,detail=str(exc)) from exc

@app.get("/api/v1/decision")
async def decision(strategy: str="directional"):
    mode=strategy.strip().lower()
    if mode not in {"directional","gamma_blast","adaptive"}: raise HTTPException(400,"strategy must be directional, gamma_blast, or adaptive")
    if not is_live_market_session(): return closed_payload()
    try: data=await current_snapshot()
    except Exception as exc: raise HTTPException(status_code=503,detail=str(exc)) from exc
    result=final_decision(data,cache.get("previous_snapshot"),mode,"LIVE")
    return {"mode":"READ_ONLY","strategy":mode,"timestamp":data["timestamp"],"spot":data["spot"],"decision":result,"validation":validate_snapshot(data,"LIVE")}

@app.get("/api/v1/final-decision")
async def final_decision_api(strategy: str="directional"):
    mode=strategy.strip().lower()
    if mode not in {"directional","gamma_blast","adaptive"}: raise HTTPException(400,"strategy must be directional, gamma_blast, or adaptive")
    if not is_live_market_session(): return closed_payload()
    try: data=await current_snapshot()
    except Exception as exc: raise HTTPException(status_code=503,detail=str(exc)) from exc
    result=final_decision(data,cache.get("previous_snapshot"),mode,"LIVE")
    return {"mode":"READ_ONLY","strategy":mode,"timestamp":data["timestamp"],"spot":data["spot"],"decision":result,"validation":validate_snapshot(data,"LIVE")}

def _quote_depth(item: dict[str, Any]) -> tuple[float | None, float | None]:
    depth = item.get("market_depth") if isinstance(item, dict) else {}
    levels = depth.get("depth") if isinstance(depth, dict) else []
    if not isinstance(levels, list) or not levels:
        return None, None
    first = levels[0] if isinstance(levels[0], dict) else {}
    buy = first.get("buy") if isinstance(first.get("buy"), dict) else {}
    sell = first.get("sell") if isinstance(first.get("sell"), dict) else {}
    bid = num(buy.get("price")) if buy else None
    ask = num(sell.get("price")) if sell else None
    return (bid if bid and bid > 0 else None), (ask if ask and ask > 0 else None)


def _live_quote_item(payload: dict[str, Any], code: str) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload, dict) else {}
    item = data.get(code) if isinstance(data, dict) else None
    return item if isinstance(item, dict) else {}


@app.get("/api/v1/paper/live-monitor")
async def paper_live_monitor():
    """Return the active paper trade marked from live provider quotes."""
    if not is_live_market_session():
        return {"mode": "READ_ONLY_PAPER", "status": "MARKET_CLOSED", "trade": None}

    snapshot_now = cache.get("snapshot") if isinstance(cache.get("snapshot"), dict) else None
    if snapshot_now is None:
        try:
            snapshot_now = await snapshot()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"live market snapshot unavailable: {exc}") from exc

    instrument = live_paper.instrument if isinstance(live_paper.instrument, dict) else None
    live_spot = num(snapshot_now.get("spot"))
    provider_timestamp = snapshot_now.get("timestamp")
    if live_spot <= 0:
        raise HTTPException(status_code=503, detail="live NIFTY snapshot unavailable")

    # No open paper position: the monitor should not depend on the per-contract
    # quote endpoint. The continuous LIVE_PROVIDER option-chain snapshot is enough.
    if not instrument or live_paper.active is None:
        return {
            "mode": "READ_ONLY_PAPER",
            "status": "NO_ACTIVE_TRADE",
            "spot": round(live_spot, 4),
            "timestamp": provider_timestamp or datetime.now(timezone.utc).isoformat(),
            "provider_timestamp": provider_timestamp,
            "quote_source": "LIVE_PROVIDER_OPTION_CHAIN_SNAPSHOT",
            "quote_quality": "OK",
            "trade": None,
        }

    intelligence_now = snapshot_now.get("intelligence") if isinstance(snapshot_now.get("intelligence"), dict) else {}
    execution_now = intelligence_now.get("execution_plan") if isinstance(intelligence_now.get("execution_plan"), dict) else {}
    plan_instrument = execution_now.get("instrument") if isinstance(execution_now.get("instrument"), dict) else None
    security_id = str(instrument.get("security_id") or "").strip()
    option_code = f"NFO_{security_id}" if security_id else ""
    plan_security_id = str(plan_instrument.get("security_id") or "").strip() if plan_instrument else ""
    plan_option_code = f"NFO_{plan_security_id}" if plan_security_id and plan_security_id != security_id else ""

    quotes: dict[str, Any] | None = None
    quote_error: str | None = None
    codes = [NIFTY_SCRIP_CODE] + ([option_code] if option_code else []) + ([plan_option_code] if plan_option_code else [])
    try:
        quotes = await api_get("/market/quotes/full", {"scrip-codes": ",".join(codes)})
    except Exception as exc:
        quote_error = str(exc)

    spot = live_spot
    option_item: dict[str, Any] = {}
    plan_item: dict[str, Any] = {}
    quote_source = "INDstocks /market/quotes/full"
    quote_quality = "OK"
    if quotes is not None:
        spot_item = _live_quote_item(quotes, NIFTY_SCRIP_CODE)
        quoted_spot = num(spot_item.get("live_price"))
        if quoted_spot > 0:
            spot = quoted_spot
        if option_code:
            option_item = _live_quote_item(quotes, option_code)
        if plan_option_code:
            plan_item = _live_quote_item(quotes, plan_option_code)

    # If the full-quote endpoint is temporarily unavailable, fall back to the
    # same contract in the continuously refreshed LIVE_PROVIDER option chain.
    if not option_item:
        chain_row = _leg(snapshot_now, instrument)
        if chain_row is not None:
            option_item = {
                "live_price": chain_row.get("last_price"),
                "market_depth": {
                    "depth": [{
                        "buy": {"price": chain_row.get("bid")} if num(chain_row.get("bid")) > 0 else {},
                        "sell": {"price": chain_row.get("ask")} if num(chain_row.get("ask")) > 0 else {},
                    }]
                },
            }
            quote_source = "LIVE_PROVIDER_OPTION_CHAIN_SNAPSHOT"
            quote_quality = "DEGRADED"
        elif quote_error:
            raise HTTPException(status_code=503, detail=f"active option quote unavailable: {quote_error}") from None

    ltp = num(option_item.get("live_price"))
    bid, ask = _quote_depth(option_item)
    if ltp <= 0:
        chain_row = _leg(snapshot_now, instrument)
        ltp = num(chain_row.get("last_price")) if chain_row else 0.0
        if ltp > 0:
            quote_source = "LIVE_PROVIDER_OPTION_CHAIN_SNAPSHOT"
            quote_quality = "DEGRADED"
    plan_ltp = num(plan_item.get("live_price"))

    trade = dict(live_paper._trade_view(snapshot_now))
    current_ltp = round(ltp, 6) if ltp > 0 else None
    executable_exit = round(bid, 6) if bid is not None else current_ltp
    trade["current_spot"] = round(spot, 4)
    trade["current_ltp"] = current_ltp
    trade["current_bid"] = round(bid, 6) if bid is not None else None
    trade["current_ask"] = round(ask, 6) if ask is not None else None
    trade["current_spread"] = round(ask - bid, 6) if bid is not None and ask is not None and ask >= bid else None
    trade["current_price"] = current_ltp
    trade["mark_price"] = current_ltp
    trade["exit_price"] = executable_exit
    trade["exit_price_source"] = "BID" if bid is not None else "LTP"
    trade["mark_source"] = "LTP"
    trade["pnl_mark_price"] = executable_exit
    trade["pnl_mark_source"] = trade["exit_price_source"]
    trade["pnl"] = round((executable_exit - trade["entry_price"]) * trade["quantity"], 4) if executable_exit is not None else None
    trade["unrealized_pnl"] = trade["pnl"]
    trade["pnl_pct"] = round((executable_exit - trade["entry_price"]) / trade["entry_price"] * 100.0, 4) if executable_exit is not None and trade["entry_price"] else None
    trade["reversal_guard"] = dict(getattr(live_paper, "last_reversal_state", {}) or {})
    trade["unrealized_pnl_pct"] = trade["pnl_pct"]
    trade["movement"] = "UP" if current_ltp is not None and current_ltp > trade["entry_price"] else "DOWN" if current_ltp is not None and current_ltp < trade["entry_price"] else "FLAT"
    entry_risk = trade.get("entry_risk") if isinstance(trade.get("entry_risk"), dict) else {}
    entry_delta = trade.get("entry_delta")
    native_levels = _delta_premium_levels(trade["entry_price"], entry_delta, entry_risk)
    trade["premium_sl"] = native_levels.get("premium_stop")
    trade["premium_target"] = native_levels.get("premium_target")
    trade["premium_sl_distance"] = native_levels.get("premium_stop_distance")
    trade["premium_target_distance"] = native_levels.get("premium_target_distance")
    trade["delta_risk_method"] = "ENTRY_PREMIUM_PLUS_ENTRY_DELTA_X_NIFTY_POINTS"
    trade["option_price_source"] = quote_source
    trade["mark_timestamp"] = datetime.now(timezone.utc).isoformat()
    trade["quote_source"] = quote_source
    trade["quote_quality"] = quote_quality if ltp > 0 and (bid is None or ask is None or bid <= ask) else "INVALID_BOOK"
    trade["instrument"] = {**instrument, "expiry": instrument.get("expiry") or snapshot_now.get("expiry")}
    if plan_instrument:
        trade["brain_plan_instrument"] = {**plan_instrument, "expiry": plan_instrument.get("expiry") or snapshot_now.get("expiry")}
        trade["brain_plan_ltp"] = round(plan_ltp, 6) if plan_ltp > 0 else None
        trade["brain_plan_is_active_contract"] = str(plan_instrument.get("security_id") or "") == str(instrument.get("security_id") or "")
    return {
        "mode": "READ_ONLY_PAPER",
        "status": "OPEN",
        "spot": round(spot, 4),
        "timestamp": trade["mark_timestamp"],
        "provider_timestamp": (quotes or {}).get("timestamp") or provider_timestamp,
        "quote_source": quote_source,
        "quote_quality": trade["quote_quality"],
        "quote_degraded": quote_quality == "DEGRADED",
        "quote_error": quote_error if quote_quality == "DEGRADED" else None,
        "trade": trade,
    }

@app.get("/api/v1/paper/kill-switch")
def paper_kill_switch_status():
    active = live_paper._refresh_kill_switch()
    return {"active": bool(active), "state": kill_switch_state()}

@app.post("/api/v1/paper/kill-switch")
def paper_kill_switch(payload: dict[str, Any] = Body(...)):
    # One-way daily HALT control. There is deliberately no release endpoint.
    # The durable control is IST-day scoped, so the next valid trading day starts
    # without today's HALT event and the live market engine can run normally.
    if payload.get("enabled") is not True:
        raise HTTPException(400, "This control only activates the daily kill switch; release is automatic on the next trading day")
    current = bool(live_paper._refresh_kill_switch())
    if current:
        state = kill_switch_state()
        idempotent = True
    else:
        state = live_paper.set_daily_kill_switch(
            True,
            cache.get("snapshot") if isinstance(cache.get("snapshot"), dict) else None,
        )
        idempotent = False
    print("QUANTNIFTY_KILL_SWITCH_CONTROL " + json.dumps({
        "requested_enabled": True,
        "previous_enabled": current,
        "active": bool(state.get("active")),
        "reason": "MANUAL_KILL_SWITCH",
        "day": state.get("day"),
        "idempotent": idempotent,
        "release_policy": "NEXT_TRADING_DAY_AUTOMATIC",
        "trading": "DISABLED",
    }, separators=(",", ":"), default=str), flush=True)
    return {"active": bool(state.get("active")), "state": state, "requested_enabled": True, "idempotent": idempotent, "release_policy": "NEXT_TRADING_DAY_AUTOMATIC"}


@app.post("/api/v1/replay/decisions")
async def replay_decisions_api(payload: dict[str,Any]):
    snapshots=payload.get("snapshots")
    if not isinstance(snapshots,list) or not snapshots: raise HTTPException(400,"snapshots must be a non-empty list")
    if any(not isinstance(x,dict) for x in snapshots): raise HTTPException(400,"every snapshot must be an object")
    strategy=str(payload.get("strategy") or "directional").strip().lower()
    if strategy not in {"directional","gamma_blast","adaptive"}: raise HTTPException(400,"strategy must be directional, gamma_blast, or adaptive")
    stack=replay_signal_stack(snapshots,mode="REPLAY",strategy=strategy)
    return {"mode":"READ_ONLY_REPLAY","strategy":strategy,"decision_stack":stack}

@app.get("/api/v1/historical")
async def historical(interval: str="5minute",start_time: int|None=None,end_time: int|None=None,scrip_codes: str|None=None):
    if not start_time or not end_time: raise HTTPException(400,"start_time and end_time are required as epoch milliseconds")
    if start_time>end_time: raise HTTPException(400,"start_time must not be after end_time")
    allowed={"1minute","2minute","3minute","4minute","5minute","10minute","15minute","30minute","60minute","120minute","180minute","240minute","1day","1week","1month"}
    if interval not in allowed: raise HTTPException(400,"unsupported historical interval")
    codes=scrip_codes or NIFTY_SCRIP_CODE
    if len([x for x in codes.split(",") if x.strip()])>5: raise HTTPException(400,"maximum 5 scrip codes per request")
    try: return {"interval":interval,"scrip_codes":codes,"data":await api_get(f"/market/historical/{interval}",{"scrip-codes":codes,"start_time":start_time,"end_time":end_time})}
    except Exception as exc: raise HTTPException(status_code=503,detail=str(exc)) from exc

@app.post("/api/v1/replay")
async def replay_api(payload: dict[str,Any]):
    if isinstance(payload.get("snapshots"),list):
        snapshots=payload.get("snapshots")
        if not snapshots: raise HTTPException(400,"snapshots must be a non-empty list")
        if any(not isinstance(x,dict) for x in snapshots): raise HTTPException(400,"every snapshot must be an object")
        strategy=str(payload.get("strategy") or "directional").strip().lower()
        if strategy not in {"directional","gamma_blast","adaptive"}: raise HTTPException(400,"strategy must be directional, gamma_blast, or adaptive")
        return {"mode":"READ_ONLY_REPLAY","strategy":strategy,"decision_stack":replay_signal_stack(snapshots,mode="REPLAY",strategy=strategy)}
    points=replay(normalize_candles(payload,payload.get("scrip_code"))); return {"mode":"READ_ONLY_REPLAY","summary":summary(points),"points":to_dict(points)}

@app.post("/api/v1/backtest")
async def backtest_api(payload: dict[str,Any]):
    snapshots=payload.get("snapshots")
    if not isinstance(snapshots,list) or len(snapshots)<2: raise HTTPException(400,"snapshots must contain at least 2 snapshot objects")
    if any(not isinstance(x,dict) for x in snapshots): raise HTTPException(400,"every snapshot must be an object")
    mode=str(payload.get("strategy") or "directional").strip().lower()
    if mode not in {"directional","gamma_blast","adaptive"}: raise HTTPException(400,"strategy must be directional, gamma_blast, or adaptive")
    raw=payload.get("config") or {}
    try:
        cfg=BacktestConfig(**{k:raw[k] for k in raw if k in BacktestConfig.__dataclass_fields__})
        return run_backtest(snapshots,mode,cfg)
    except (TypeError,ValueError) as exc: raise HTTPException(400,f"invalid backtest configuration: {exc}") from exc

@app.post("/api/v1/validation")
async def validation_api(payload: dict[str,Any]):
    snapshots=payload.get("snapshots")
    if not isinstance(snapshots,list) or len(snapshots)<2: raise HTTPException(400,"snapshots must contain at least 2 snapshot objects")
    if any(not isinstance(x,dict) for x in snapshots): raise HTTPException(400,"every snapshot must be an object")
    mode=str(payload.get("strategy") or "directional").strip().lower()
    if mode not in {"directional","gamma_blast","adaptive"}: raise HTTPException(400,"strategy must be directional, gamma_blast, or adaptive")
    raw=payload.get("config") or {}
    try:
        cfg=BacktestConfig(**{k:raw[k] for k in raw if k in BacktestConfig.__dataclass_fields__})
        result=validation_report(snapshots,mode,cfg)
        result["decision_validation"]=[validate_snapshot(s,"BACKTEST") for s in snapshots]
        return result
    except (TypeError,ValueError) as exc: raise HTTPException(400,f"invalid validation configuration: {exc}") from exc

@app.websocket("/ws")
@app.websocket("/ws/market")
async def websocket_market(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            if not is_live_market_session():
                try:
                    await ws.send_json(closed_payload())
                except WebSocketDisconnect:
                    return
                await asyncio.sleep(min(POLL_SECONDS, seconds_until_next_open()))
                continue
            try:
                data = cache.get("snapshot")
                if data is None:
                    data = await snapshot()
                await ws.send_json(data)
            except WebSocketDisconnect:
                return
            except Exception as exc:
                try:
                    await ws.send_json({"error": str(exc), "mode": "READ_ONLY", "data_integrity": "UNAVAILABLE"})
                except Exception:
                    return
            await asyncio.sleep(POLL_SECONDS)
    except WebSocketDisconnect:
        return
