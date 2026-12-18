"""Framework-free live pipeline: fetch -> analytics -> decision -> record -> paper.

The Streamlit app runs this in one background thread. It follows the same
canonical path as the FastAPI loop in ``main.py`` and stays read-only: there is
no broker order code anywhere in it.
"""
from __future__ import annotations

import asyncio
import copy
from collections import deque
import threading
import time
import traceback
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from quantnifty.learning_store import load_snapshots, record_decision, record_snapshot, trading_day
from quantnifty.exchange_calendar import calendar_status
from quantnifty.live_paper_manager import LivePaperManager
from quantnifty.market_brain import decide_tick
from quantnifty.level_reaction import BOUNCE_WINDOW_SECONDS
from quantnifty.market_data import IndstocksClient, analytics, futures_candles, futures_quote, resolve_nifty_future
from quantnifty.range_condor import RangeCondorBook
from quantnifty.vwap_trend import FUTURES_SCRIP, VWAP_TREND_BARS, FuturesVWAP, vwap_trend
from quantnifty.oi_baseline import SessionOIBaseline
from quantnifty.market_session import is_live_market_session, market_session_state, seconds_until_next_open
from quantnifty.policy_runtime import load_future_policy
from quantnifty.snapshot_history import SnapshotHistory, StaleFeedDetector

IST = ZoneInfo("Asia/Kolkata")
INTELLIGENCE_REQUIRED_FIELDS = (
    "market_state", "events", "move_attribution", "signal_dna", "pressure_map",
    "decision", "institutional_signal", "risk_engine", "execution_plan",
    "entry_scenario", "entry_scenarios", "final_decision", "latency",
)
RECENT_SNAPSHOTS = 400  # about 33 minutes at 5 s polling
RECENT_ROW_FIELDS = ("strike", "side", "oi", "last_price", "volume", "bid", "ask", "bid_qty", "ask_qty")


def slim_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """The fields the Showboard compares across snapshots, without analytics payloads."""
    keep = {k: snapshot.get(k) for k in ("timestamp", "spot", "gamma_flip", "gamma_walls", "support", "resistance")}
    keep["option_chain"] = [{k: r.get(k) for k in RECENT_ROW_FIELDS} for r in snapshot.get("option_chain") or []]
    return keep


class LiveEngine:
    def __init__(self, client: IndstocksClient, security_id: str = "40000001", expiry: str = "", poll_seconds: float = 15.0, lookback_seconds: float = 60.0) -> None:
        self.client = client
        self.security_id = security_id
        self.expiry_override = (expiry or "").strip()
        self.poll_seconds = max(2.0, float(poll_seconds))
        self.history = SnapshotHistory(lookback_seconds)
        self.oi_baseline = SessionOIBaseline()
        # Slim recent chains for the Showboard, shared by every browser tab.
        self.recent: deque[dict[str, Any]] = deque(maxlen=RECENT_SNAPSHOTS)
        self.stale = StaleFeedDetector()
        self.paper = LivePaperManager()
        self.condor = RangeCondorBook()  # expiry-day hedged paper book, beside the directional trade
        # NIFTY futures VWAP for the trend entry (one extra quote per poll).
        self.futures_scrip: str | None = FUTURES_SCRIP or None
        self.futures = FuturesVWAP()
        self._futures_seeded_day: str | None = None
        self.futures_error: str | None = None
        self.policy = load_future_policy()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.state: dict[str, Any] = {"snapshot": None, "decision": None, "paper": None, "error": None, "updated_at": None, "ticks": 0, "errors": 0}

    # ---------- pipeline ----------
    def process_chain(self, spot: float, rows: list[dict[str, Any]], expiry: str, timestamp: str | None = None, futures: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run one canonical decision cycle on a provider option chain."""
        rows = self._rebase_oi(rows, timestamp)
        snapshot = analytics(spot, rows, expiry)
        snapshot["oi_baseline"] = self.oi_baseline.describe()
        snapshot["expiry"] = expiry
        if timestamp:
            snapshot["timestamp"] = timestamp
        self.stale.mark(snapshot)
        previous = self.history.previous_for(snapshot)
        slow_previous = self.history.slow_previous_for(snapshot)
        level_window = self.history.window(snapshot, BOUNCE_WINDOW_SECONDS)
        trend = None
        if isinstance(futures, dict):
            stamp = snapshot.get("timestamp") or datetime.now(timezone.utc).isoformat()
            self.futures.add_tick(stamp, futures.get("ltp"), futures.get("volume"))
            trend = vwap_trend(self.futures.completed_before(stamp), stamp, spot)
            snapshot["futures"] = {**futures, "vwap": round(self.futures.vwap, 2) if self.futures.vwap else None, "bars": len(self.futures.bars)}
        target_day = datetime.now(IST).date().isoformat() if self.policy is not None else None
        intelligence, decision = decide_tick(snapshot, previous, "LIVE", self.policy, target_day, slow_previous=slow_previous, level_window=level_window, vwap_trend=trend, writer_previous=self.history.writer_previous_for(snapshot), writer_check=True)
        missing = [field for field in INTELLIGENCE_REQUIRED_FIELDS if field not in intelligence]
        if missing:
            raise RuntimeError("intelligence payload contract incomplete: " + ",".join(missing))
        snapshot["intelligence"] = intelligence
        snapshot["intelligence_contract"] = {"schema_version": "market-intelligence-v2", "status": "OK", "missing": []}
        self.history.add(snapshot)
        with self._lock:
            self.recent.append(slim_snapshot(snapshot))
        record_snapshot(snapshot)
        record_decision(snapshot, decision)
        with self._lock:
            paper = self.paper.process(snapshot, decision)
            try:
                self.state["condor"] = self.condor.process(snapshot)
            except Exception as exc:  # the experiment must never stop the main cycle
                self.state["condor"] = {"status": "ERROR", "error": f"{type(exc).__name__}: {exc}"}
            self.state.update({"snapshot": snapshot, "previous": previous, "decision": decision, "paper": paper, "error": None, "updated_at": time.time()})
            self.state["ticks"] += 1
        return self.view()

    def _rebase_oi(self, rows: list[dict[str, Any]], timestamp: str | None) -> list[dict[str, Any]]:
        """OI change is measured from the session's first snapshot (see oi_baseline)."""
        stamp = timestamp or datetime.now(timezone.utc).isoformat()
        day = trading_day(stamp) or datetime.now(IST).date().isoformat()
        if self.oi_baseline.day != day:
            # After a restart, keep the morning's baseline rather than starting over.
            try:
                stored = load_snapshots(day)
            except Exception:
                stored = []
            first = next((s.get("snapshot") or s for s in stored if (s.get("snapshot") or s).get("option_chain")), None)
            if first:
                self.oi_baseline.seed(day, first["option_chain"], first.get("timestamp"))
            # Refill the Showboard window too, so a restart does not reset it.
            with self._lock:
                self.recent.clear()
                for s in stored[-RECENT_SNAPSHOTS:]:
                    s = s.get("snapshot") or s
                    if s.get("option_chain"):
                        self.recent.append(slim_snapshot(s))
        return self.oi_baseline.apply(day, rows, stamp)

    async def fetch_once(self) -> dict[str, Any]:
        expiry = self.expiry_override or await self.client.nearest_expiry()
        spot, rows = await self.client.option_chain(self.security_id, expiry)
        futures = await self._fetch_futures()
        return self.process_chain(spot, rows, expiry, futures=futures)

    async def _fetch_futures(self) -> dict[str, Any] | None:
        """Futures price + day volume for the VWAP trend entry. A failure here never
        blocks the chain cycle; the trend entry just stays off for that poll."""
        if VWAP_TREND_BARS <= 0:
            return None
        try:
            if not self.futures_scrip:
                self.futures_scrip = await resolve_nifty_future(self.client)
            if not self.futures_scrip:
                raise RuntimeError("no NIFTY future found in the instruments list")
            now = datetime.now(IST)
            day = now.date().isoformat()
            if self._futures_seeded_day != day:
                # Seed the day's bars (also after a restart) so VWAP covers the whole session.
                start = now.replace(hour=9, minute=15, second=0, microsecond=0)
                tracker = FuturesVWAP()
                for candle in await futures_candles(self.client, self.futures_scrip, start, now):
                    ts = float(candle.get("ts") or 0)
                    if ts + 60 <= now.timestamp():
                        tracker.add_candle(ts, float(candle.get("o") or 0), float(candle.get("c") or 0), float(candle.get("v") or 0))
                self.futures = tracker
                self._futures_seeded_day = day
            quote = await futures_quote(self.client, self.futures_scrip)
            self.futures_error = None
            return quote
        except Exception as exc:
            self.futures_error = f"{type(exc).__name__}: {exc}"
            return None

    # ---------- background thread ----------
    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            while not self._stop.is_set():
                if not is_live_market_session():
                    self._stop.wait(min(self.poll_seconds, seconds_until_next_open()))
                    continue
                try:
                    loop.run_until_complete(self.fetch_once())
                except Exception as exc:  # keep polling; surface the error in the UI
                    with self._lock:
                        self.state["error"] = f"{type(exc).__name__}: {exc}"
                        self.state["errors"] += 1
                        self.state["error_trace"] = traceback.format_exc(limit=3)
                self._stop.wait(self.poll_seconds)
        finally:
            loop.close()

    def start(self) -> bool:
        if self.running:
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="quantnifty-live-engine", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    # ---------- controls / views ----------
    def activate_kill_switch(self) -> dict[str, Any]:
        with self._lock:
            latest = self.state.get("snapshot")
            return self.paper.activate_daily_kill_switch(latest if isinstance(latest, dict) else None)

    def recent_snapshots(self) -> list[dict[str, Any]]:
        """Recent slim chains, oldest first (shared across browser tabs)."""
        with self._lock:
            return list(self.recent)

    def view(self) -> dict[str, Any]:
        with self._lock:
            state = copy.copy(self.state)
        state["running"] = self.running
        state["market_session"] = market_session_state()
        state["holiday_calendar"] = calendar_status(datetime.now(IST).date())
        state["provider_configured"] = self.client.configured
        state["poll_seconds"] = self.poll_seconds
        state["lookback_seconds"] = self.history.lookback
        state["history_size"] = len(self.history)
        state["paper_active"] = self.paper.active is not None
        state["futures_scrip"] = self.futures_scrip
        state["futures_error"] = self.futures_error
        state["now"] = datetime.now(timezone.utc).isoformat()
        return state
