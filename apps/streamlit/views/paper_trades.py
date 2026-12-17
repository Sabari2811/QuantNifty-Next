from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from panels import audit
from qn_ui.common import fmt, get_engine, ist_time, read_only_banner, today_ist

engine = get_engine()
st.title("📒 Paper Trades & Audit")
read_only_banner()
st.caption("One NIFTY lot (65), one position at a time, at most 3 trades a day, entries 09:20–15:14 IST and CAS re-entry 15:15–15:27.")


@st.fragment(run_every=5)
def open_trade() -> None:
    state = engine.view()
    snap = state.get("snapshot")
    if engine.paper.active is None or not isinstance(snap, dict):
        st.info("No open paper position.")
        return
    trade = engine.paper._trade_view(snap)
    instrument = trade.get("instrument") or {}
    st.subheader(f"Open: {trade.get('direction')} {fmt(instrument.get('strike'), 0)} {instrument.get('side', '')} · {trade.get('strategy')}")
    c = st.columns(6)
    c[0].metric("Entry premium", fmt(trade.get("entry_price")))
    c[1].metric("Mark (bid)", fmt(trade.get("current_price")))
    c[2].metric("Unrealised P&L", fmt(trade.get("pnl"), 0, " ₹"), fmt(trade.get("pnl_pct"), 2, "%"))
    c[3].metric("Premium stop", fmt(trade.get("premium_sl")))
    c[4].metric("Premium target", fmt(trade.get("premium_target")))
    c[5].metric("Entry spot → now", f"{fmt(trade.get('entry_spot'), 1)} → {fmt(snap.get('spot'), 1)}")
    reversal = getattr(engine.paper, "last_reversal_state", {}) or {}
    if reversal:
        st.caption(f"Reversal guard: {reversal.get('action')} · {reversal.get('reason', '')}")
    st.caption(f"Entered {ist_time(trade.get('entry_timestamp'))} · quote quality {trade.get('quote_quality')}")


def kill_switch() -> None:
    from quantnifty.paper_control import kill_switch_state

    state = kill_switch_state()
    st.subheader("Kill switch")
    if state.get("active"):
        st.error(f"🛑 HALTED for today since {ist_time(state.get('activated_at'))}. Resets automatically on the next trading day.")
        return
    st.write("Stops all new paper entries for the rest of today and closes the open paper position. It cannot be released until tomorrow.")
    confirm = st.checkbox("I understand this halts paper trading for the rest of today", key="kill_confirm")
    if st.button("Activate kill switch", type="primary", disabled=not confirm, key="kill_activate"):
        engine.activate_kill_switch()
        st.rerun()


def ledger(day: str) -> None:
    from quantnifty.paper_ledger_api import paper_ledger

    st.subheader("Ledger")
    data = paper_ledger(day)
    summary = data.get("summary") or {}
    c = st.columns(4)
    c[0].metric("Closed trades", summary.get("closed_trades", len(data.get("ledger") or [])))
    c[1].metric("Realised P&L", fmt(summary.get("realized_pnl"), 0, " ₹"))
    rows = data.get("ledger") or []
    wins = sum(1 for r in rows if float(r.get("realized_pnl") or 0) > 0)
    c[2].metric("Wins / losses", f"{wins} / {len(rows) - wins}")
    c[3].metric("Decisions logged", (data.get("decisions") or {}).get("total", "—"))
    if not rows:
        st.caption("No closed paper trades on this day.")
        return
    table = pd.DataFrame([{
        "Trade": r.get("trade_id"), "Strategy": r.get("strategy"), "Dir": r.get("direction"),
        "Contract": f"{fmt((r.get('instrument') or {}).get('strike'), 0)} {(r.get('instrument') or {}).get('side', '')}",
        "Entry": ist_time(r.get("entry_timestamp")), "Exit": ist_time(r.get("exit_timestamp")),
        "Entry ₹": r.get("entry_price"), "Exit ₹": r.get("exit_price"), "P&L ₹": r.get("realized_pnl"), "Exit reason": r.get("exit_reason"),
    } for r in rows])
    st.dataframe(table, hide_index=True, width="stretch")


def condor_book(day: str) -> None:
    """Expiry-day iron condor (hedged range trade), a separate paper experiment."""
    from quantnifty.learning_store import load_events

    st.subheader("Range days: expiry-day iron condor (experiment)")
    st.caption("Sells a call spread and a put spread (1 lot each leg) on expiry day after a quiet first hour. Separate from the directional trade and its limits. Paper only.")
    live = getattr(engine, "condor", None)
    state = (live.last if live is not None else {}) or {}
    if state.get("status") == "OPEN":
        t = state.get("trade") or {}
        c = st.columns(4)
        c[0].metric("Short call / put", f"{fmt(t.get('short_call'), 0)} / {fmt(t.get('short_put'), 0)}")
        c[1].metric("Credit", fmt(t.get("credit")))
        c[2].metric("Unrealised P&L", fmt(t.get("unrealized_pnl"), 0, " ₹"))
        c[3].metric("Max loss", fmt(t.get("max_loss"), 0, " ₹"))
    elif state.get("reasons"):
        st.caption("Waiting: " + ", ".join(state.get("reasons") or []))
    latest: dict[str, dict] = {}
    for event in load_events("range_outcomes", day):
        trade = event.get("trade") if isinstance(event, dict) else None
        if isinstance(trade, dict) and trade.get("trade_id"):
            latest[str(trade["trade_id"])] = trade
    closed = [t for t in latest.values() if t.get("lifecycle") == "CLOSED"]
    if not closed:
        st.caption("No closed condor on this day.")
        return
    st.dataframe(pd.DataFrame([{
        "Entry": ist_time(t.get("entry_timestamp")), "Exit": ist_time(t.get("exit_timestamp")),
        "Legs": ", ".join(f"{l.get('action')} {fmt(l.get('strike'), 0)} {l.get('side')}" for l in t.get("legs") or []),
        "Credit": t.get("credit"), "Exit reason": t.get("exit_reason"), "Gross ₹": t.get("gross_pnl"), "Costs ₹": t.get("costs"), "Net ₹": t.get("net_pnl"),
    } for t in closed]), hide_index=True, width="stretch")


open_trade()
st.divider()
kill_switch()
st.divider()
# One day picker drives both the ledger and the audit below it.
day = st.date_input("Day", value=date.fromisoformat(today_ist()), key="paper_day").isoformat()
ledger(day)
st.divider()
condor_book(day)
st.divider()
audit.render(day)
