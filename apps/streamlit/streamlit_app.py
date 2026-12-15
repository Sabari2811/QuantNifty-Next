"""QuantNifty — local Streamlit app.

Run from the repository root:
    streamlit run apps/streamlit/streamlit_app.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))

from qn_ui.common import configure_environment, fmt, get_engine, ist_time  # noqa: E402

configure_environment()

st.set_page_config(page_title="QuantNifty", page_icon="📈", layout="wide")

engine = get_engine()

with st.sidebar:
    st.title("📈 QuantNifty")
    state = engine.view()
    session = state["market_session"]
    st.markdown(f"**Market:** {'🟢 open' if session.get('open') else '⚪ closed'} · {session.get('holiday') or session.get('reason', '')}")
    if state.get("holiday_calendar", {}).get("warning"):
        st.warning(state["holiday_calendar"]["warning"])
    snap = state.get("snapshot") or {}
    if snap.get("provider_stale"):
        st.error(f"Provider data unchanged for {fmt(snap.get('provider_unchanged_seconds'), 0)} s. New entries are blocked until it updates.")
    if not state["provider_configured"]:
        st.warning("No INDstocks token. Set `INDSTOCKS_API_TOKEN` in `.env.local` for live data. Backtest & Replay still works offline.")
    else:
        st.markdown(f"**Poller:** {'🟢 running' if state['running'] else '🔴 stopped'} · every {fmt(state['poll_seconds'], 0)} s")
        col_a, col_b = st.columns(2)
        if col_a.button("Start", disabled=state["running"], width="stretch"):
            engine.start()
            st.rerun()
        if col_b.button("Stop", disabled=not state["running"], width="stretch"):
            engine.stop()
            st.rerun()
    st.markdown(f"**Last update:** {ist_time(state.get('updated_at'))}")
    st.markdown(f"**Ticks:** {state['ticks']} · **errors:** {state['errors']}")
    if state.get("error"):
        st.error(state["error"])
    st.caption("Read-only. No broker orders are ever placed.")

pages = [
    st.Page("views/live_market.py", title="Live Market", icon="🌐", default=True),
    st.Page("views/showboard.py", title="Chain Showboard", icon="🎯"),
    st.Page("views/decision.py", title="Market Brain", icon="🧠"),
    st.Page("views/paper_trades.py", title="Paper Trades", icon="📒"),
    st.Page("views/backtest.py", title="Backtest & Replay", icon="🧪"),
    st.Page("views/trade_audit.py", title="Trade Audit", icon="🔎"),
]
st.navigation(pages).run()
