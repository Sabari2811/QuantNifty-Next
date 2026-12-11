from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pandas as pd
import streamlit as st

from qn_ui.common import fmt, ist_time, read_only_banner

st.title("🧪 Backtest & Replay")
read_only_banner()
st.caption(
    "Replays recorded snapshots offline. **Live paper rules** runs the exact live paper engine (1 lot of 65, one position, "
    "3 trades a day, 5-minute cooldown, delta-premium stop/target, reversal guard, 15:29 close) in an isolated store. "
    "**Research model** is the older backtest: fill at t+1, spot % exits, no daily caps. Results are simulations on recorded quotes, not exchange fills."
)
RULES = {"Live paper rules": "paper", "Research model": "research"}

STRATEGIES = {"Adaptive brain": "adaptive", "Directional": "directional", "Gamma blast": "gamma_blast"}


@st.cache_data(show_spinner=False)
def _stored_snapshots(day: str) -> list[dict]:
    from quantnifty.learning_store import load_snapshots
    return load_snapshots(day)


def _load_upload(upload) -> list[dict]:
    name = upload.name.lower()
    if name.endswith(".json"):
        data = json.loads(upload.getvalue().decode("utf-8"))
        snapshots = data.get("snapshots") if isinstance(data, dict) else data
        if not isinstance(snapshots, list) or not all(isinstance(x, dict) for x in snapshots):
            raise ValueError("JSON must be a list of snapshot objects or {\"snapshots\": [...]}")
        return snapshots
    if name.endswith(".txt"):
        from quantnifty.recording_loader import load_recording
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data_Review.txt"
            path.write_bytes(upload.getvalue())
            return load_recording(path)
    raise ValueError("upload a recorder export (.txt) or a JSON list of snapshots")


source = st.radio("Data source", ["Stored day (this app's recordings)", "Upload recording"], horizontal=True)
snapshots: list[dict] = []
label = ""
if source.startswith("Stored"):
    from quantnifty.learning_store import stored_days
    days = stored_days("snapshots")
    if not days:
        st.info("No stored days yet. The live poller stores every snapshot it sees during market hours; or upload a recording.")
    else:
        day = st.selectbox("Day (IST)", days)
        snapshots = _stored_snapshots(day)
        label = f"stored day {day}"
else:
    upload = st.file_uploader("Recorder export (data_Review.txt) or snapshots JSON", type=["txt", "json"])
    if upload is not None:
        try:
            snapshots = _load_upload(upload)
            label = upload.name
        except Exception as exc:  # show decode problems instead of crashing the page
            st.error(f"Could not read this recording: {exc}")

if snapshots:
    times = [s.get("timestamp") for s in snapshots if s.get("timestamp")]
    st.caption(f"{len(snapshots)} snapshots from {label} · {ist_time(min(times)) if times else '—'} → {ist_time(max(times)) if times else '—'}")

with st.form("config"):
    rules = RULES[st.radio("Rules", list(RULES), horizontal=True, help="Research-model settings below (quantity, max hold, spot stop/target) are ignored under live paper rules.")]
    c = st.columns(4)
    strategy_label = c[0].selectbox("Strategy", list(STRATEGIES))
    compare = c[1].checkbox("Compare all three strategies", value=False)
    lot = c[2].number_input("Quantity (1 lot = 65)", min_value=1, value=65, step=65)
    max_hold = c[3].number_input("Max hold (snapshots)", min_value=1, value=12)
    c = st.columns(4)
    stop_pct = c[0].number_input("Spot stop %", min_value=0.05, value=1.25, step=0.05)
    target_pct = c[1].number_input("Spot target %", min_value=0.05, value=2.5, step=0.05)
    slippage = c[2].number_input("Slippage (bps)", min_value=0.0, value=5.0)
    fixed = c[3].number_input("Fixed cost per side ₹", min_value=0.0, value=40.0)
    run = st.form_submit_button("Run backtest", type="primary", disabled=len(snapshots) < 2)

if run:
    from quantnifty.backtest import BacktestConfig, run_backtest
    from quantnifty.paper_replay import run_paper_replay
    from quantnifty.recording_api import _replay_diagnostics

    cfg = BacktestConfig(lot_size=int(lot), max_hold_bars=int(max_hold), stop_pct=stop_pct / 100, target_pct=target_pct / 100, slippage_bps=slippage, fixed_cost=fixed)
    chosen = list(STRATEGIES.values()) if compare else [STRATEGIES[strategy_label]]
    results = {}
    with st.spinner("Replaying…"):
        for name in chosen:
            results[name] = run_paper_replay(snapshots, name, cfg) if rules == "paper" else run_backtest(snapshots, name, cfg)

if run and rules == "paper":
    if compare:
        st.subheader("Strategy comparison (live paper rules)")
        st.dataframe(pd.DataFrame([{"Strategy": k, **v["metrics"]} for k, v in results.items()]), hide_index=True, width="stretch")
    for name, result in results.items():
        st.subheader(f"{name} · live paper rules · {result.get('status')}")
        metrics = result.get("metrics") or {}
        c = st.columns(5)
        c[0].metric("Trades", metrics.get("trades", 0))
        c[1].metric("Win rate", fmt(metrics.get("win_rate_pct"), 1, "%"))
        c[2].metric("Gross P&L", fmt(metrics.get("gross_pnl"), 0, " ₹"))
        c[3].metric("Net after costs", fmt(metrics.get("net_pnl"), 0, " ₹"))
        c[4].metric("Most trades in a day", metrics.get("max_trades_in_a_day", 0))
        trades = result.get("trades") or []
        if trades:
            table = pd.DataFrame(trades)
            table["entry"] = table["entry_timestamp"].map(ist_time)
            table["exit"] = table["exit_timestamp"].map(ist_time)
            st.dataframe(table[["day", "entry", "exit", "direction", "strategy", "strike", "side", "entry_price", "exit_price", "quantity", "gross_pnl", "costs", "net_pnl", "exit_reason"]], hide_index=True, width="stretch")
            st.line_chart(table["net_pnl"].cumsum().rename("Cumulative net P&L ₹"), height=220)
        else:
            st.info("No paper trades: the engine never reached TAKE_TRADE, or the paper rules refused every entry.")
        if result.get("open_position_at_end"):
            st.warning("A position was still open when the data ended; it is not counted.")
        c = st.columns(2)
        c[0].caption("Decision actions (snapshots)")
        c[0].dataframe(pd.Series(result.get("decision_actions") or {}, name="snapshots"), width="stretch")
        refused = result.get("approved_but_refused_by_paper_rules") or {}
        if refused:
            c[1].caption("Approved by the engine but refused by paper rules")
            c[1].dataframe(pd.Series(refused, name="snapshots"), width="stretch")

if run and rules == "research":

    if compare:
        st.subheader("Strategy comparison")
        st.dataframe(pd.DataFrame([{"Strategy": k, **{m: v["metrics"].get(m) for m in ("trades", "win_rate_pct", "net_pnl", "profit_factor", "max_drawdown", "expectancy_per_trade")}, "Approved signals": v.get("approved_signals"), "Blocked": v.get("blocked_signals")} for k, v in results.items()]), hide_index=True, width="stretch")

    for name, result in results.items():
        st.subheader(f"{name} · {result.get('status')}")
        metrics = result.get("metrics") or {}
        c = st.columns(6)
        c[0].metric("Trades", metrics.get("trades", 0))
        c[1].metric("Win rate", fmt(metrics.get("win_rate_pct"), 1, "%"))
        c[2].metric("Net P&L", fmt(metrics.get("net_pnl"), 0, " ₹"))
        c[3].metric("Profit factor", fmt(metrics.get("profit_factor"), 2))
        c[4].metric("Max drawdown", fmt(metrics.get("max_drawdown"), 0, " ₹"))
        c[5].metric("Costs", fmt(metrics.get("costs"), 0, " ₹"))
        trades = result.get("trades") or []
        if trades:
            table = pd.DataFrame(trades)
            table["time"] = table["timestamp"].map(ist_time)
            st.dataframe(table[["time", "direction", "strike", "entry_spot", "exit_spot", "entry_price", "exit_price", "quantity", "gross_pnl", "costs", "net_pnl", "exit_reason"]], hide_index=True, width="stretch")
            st.line_chart(table["net_pnl"].cumsum().rename("Cumulative net P&L ₹"), height=220)
        else:
            st.info("No executable trades: every decision was blocked or had no tradable quote at t+1.")
        if not compare:
            diag = _replay_diagnostics(snapshots, name)
            blocked = diag.get("blocked_by_reason") or {}
            if blocked:
                st.caption("Why decisions were blocked (count of snapshots):")
                st.bar_chart(pd.Series(blocked, name="snapshots"), height=240)
        split = result.get("split") or {}
        if split:
            with st.expander("Chronological split (60 / 20 / 20 of snapshots)"):
                st.dataframe(pd.DataFrame({k: {m: v.get(m) for m in ("trades", "net_pnl", "win_rate_pct")} for k, v in split.items()}), width="stretch")
        with st.expander("Raw result"):
            st.json({k: v for k, v in result.items() if k != "trades"}, expanded=False)
