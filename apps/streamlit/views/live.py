"""Live: Market, Chain Showboard and Market Brain on one page, refreshed every 5 s.

Only the selected view is drawn each poll, so hidden views cost nothing. The
Showboard's holding-window history is still recorded on every poll.
"""
from __future__ import annotations

import streamlit as st

from panels import brain, market, showboard
from qn_ui.common import get_engine, read_only_banner

engine = get_engine()
st.title("🌐 Live")
read_only_banner()

VIEWS = {"🌐 Market": "market", "🎯 Chain Showboard": "showboard", "🧠 Market Brain": "brain"}
choice = st.segmented_control("View", list(VIEWS), default="🌐 Market", key="live_view", label_visibility="collapsed")
view = VIEWS.get(choice or "🌐 Market")

board_controls = showboard.controls() if view == "showboard" else None


@st.fragment(run_every=5)
def live_tick() -> None:
    state = engine.view()
    showboard.record_live(state.get("snapshot"))
    if view == "market":
        market.render(state)
    elif view == "showboard":
        showboard.show(state, *board_controls)
    else:
        brain.render(state)


live_tick()
