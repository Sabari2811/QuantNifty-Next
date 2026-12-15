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


open_trade()
st.divider()
kill_switch()
st.divider()
# One day picker drives both the ledger and the audit below it.
day = st.date_input("Day", value=date.fromisoformat(today_ist()), key="paper_day").isoformat()
ledger(day)
st.divider()
audit.render(day)
