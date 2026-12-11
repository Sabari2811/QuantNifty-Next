from __future__ import annotations

import pandas as pd
import streamlit as st

from qn_ui.common import fmt, get_engine, ist_time, read_only_banner

engine = get_engine()
st.title("🌐 Live Market")
read_only_banner()


@st.fragment(run_every=5)
def live_market() -> None:
    state = engine.view()
    snap = state.get("snapshot")
    if not isinstance(snap, dict):
        if not state["market_session"].get("open"):
            st.info("NSE session is closed (live polling runs 09:15–15:30 IST on weekdays). Use **Backtest & Replay** to study stored or uploaded days.")
        elif not state["provider_configured"]:
            st.warning("Set `INDSTOCKS_API_TOKEN` to stream live data.")
        else:
            st.info("Waiting for the first option-chain snapshot…")
        return

    st.caption(f"Snapshot {ist_time(snap.get('timestamp'))} · expiry {snap.get('expiry')} · {snap.get('rows')} contracts · source {snap.get('data_integrity')}")
    em = snap.get("expected_move") or {}
    c = st.columns(6)
    c[0].metric("NIFTY spot", fmt(snap.get("spot")))
    c[1].metric("PCR", fmt(snap.get("pcr"), 3))
    c[2].metric("ATM IV", fmt(snap.get("atm_iv"), 2, "%"))
    c[3].metric("Expected move", fmt(em.get("move"), 1, " pts"))
    c[4].metric("Max pain", fmt(snap.get("max_pain"), 0))
    c[5].metric("Liquidity", fmt(snap.get("liquidity_score"), 0, "/100"))

    c = st.columns(6)
    c[0].metric("Support (PE wall)", fmt(snap.get("support"), 0))
    c[1].metric("Resistance (CE wall)", fmt(snap.get("resistance"), 0))
    c[2].metric("Gamma flip", fmt(snap.get("gamma_flip"), 0))
    c[3].metric("Analytics bias", str(snap.get("bias")), f"score {fmt(snap.get('bullish_score'), 0)}")
    c[4].metric("Dealer delta (DEX)", fmt((snap.get("dex") or 0) / 1e5, 1, " L"))
    c[5].metric("GEX", fmt((snap.get("gex") or 0) / 1e7, 2, " Cr"))
    if snap.get("rationale"):
        st.caption("Bias drivers: " + ", ".join(snap["rationale"]))

    rows = pd.DataFrame(snap.get("option_chain") or [])
    if rows.empty:
        return
    calls = rows[rows.side == "CE"].set_index("strike")
    puts = rows[rows.side == "PE"].set_index("strike")
    chain = pd.DataFrame({
        "CE OI": calls.oi, "CE ΔOI": calls.oi - calls.previous_oi, "CE vol": calls.volume, "CE IV": calls.iv, "CE LTP": calls.last_price,
        "CE bid": calls.bid, "CE ask": calls.ask,
        "PE bid": puts.bid, "PE ask": puts.ask, "PE LTP": puts.last_price, "PE IV": puts.iv, "PE vol": puts.volume, "PE ΔOI": puts.oi - puts.previous_oi, "PE OI": puts.oi,
    }).sort_index()
    spot = float(snap.get("spot") or 0)

    left, right = st.columns([3, 2])
    with left:
        st.subheader("Option chain")
        atm = chain.index[(abs(chain.index - spot)).argmin()] if len(chain) else None
        st.dataframe(
            chain.style.format({c: ("{:,.0f}" if ("OI" in c or "vol" in c) else "{:,.2f}") for c in chain.columns}, na_rep="—").apply(lambda r: ["background-color: rgba(255,200,0,.18)" if r.name == atm else "" for _ in r], axis=1),
            width="stretch", height=560,
        )
    with right:
        st.subheader("Open interest by strike")
        oi = pd.DataFrame({"Calls": calls.oi, "Puts": puts.oi}).sort_index()
        oi.index = oi.index.map(lambda s: f"{s:.0f}")
        st.bar_chart(oi, height=260, stack=False)
        st.subheader("OI change since previous close")
        doi = pd.DataFrame({"Calls": calls.oi - calls.previous_oi, "Puts": puts.oi - puts.previous_oi}).sort_index()
        doi.index = doi.index.map(lambda s: f"{s:.0f}")
        st.bar_chart(doi, height=260, stack=False)


live_market()
