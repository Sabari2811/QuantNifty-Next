from __future__ import annotations

import pandas as pd
import streamlit as st

from qn_ui.common import fmt, fmt_inr_scale, get_engine, ist_time, read_only_banner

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
    # Six tiles per row: let the value text shrink with the window so numbers are not cut to "25,…".
    st.markdown('<style>[data-testid="stMetricValue"]{font-size:clamp(1rem,1.9vw,2.25rem);}</style>', unsafe_allow_html=True)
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
    c[4].metric("Dealer delta (DEX)", fmt_inr_scale(snap.get("dex")), help=f"Exact value: {fmt(snap.get('dex'), 0)}")
    c[5].metric("GEX", fmt_inr_scale(snap.get("gex")), help=f"Exact value: {fmt(snap.get('gex'), 0)}")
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

    iv_skew_panel(state, snap, calls, puts)


def skew_reading(skew: float | None) -> str:
    """Same thresholds the analytics bias uses (market_data.analytics)."""
    if skew is None:
        return "—"
    if skew > 2:
        return "Put-rich"
    if skew < -2:
        return "Call-rich"
    return "Balanced"


def iv_skew_panel(state: dict, snap: dict, calls: pd.DataFrame, puts: pd.DataFrame) -> None:
    st.subheader("IV skew")
    skew = snap.get("iv_skew")
    # skew_change comes from the decision engine's volatility block, which
    # compares this snapshot with the lookback snapshot. Outside decision hours
    # fall back to the same arithmetic on the stored previous snapshot.
    volatility = ((state.get("decision") or {}).get("signal") or {}).get("volatility") or {}
    previous = state.get("previous") or {}
    if volatility.get("iv_skew") == skew and "skew_change" in volatility:
        change = volatility.get("skew_change")
    elif skew is not None and previous.get("iv_skew") is not None:
        change = round(float(skew) - float(previous["iv_skew"]), 3)
    else:
        change = None
    c = st.columns(4)
    c[0].metric(
        "IV skew (PE − CE)", fmt(skew, 2, " pts"),
        None if change is None else f"{change:+.2f} pts",
        delta_color="inverse",
        help="Average put IV minus average call IV across strikes with IV > 0. Above +2 the analytics bias scores it bearish, below −2 bullish.",
    )
    c[1].metric("Reading", skew_reading(skew), help="Put-rich (skew above +2) is scored bearish by the analytics bias, call-rich (below −2) bullish, otherwise balanced.")
    c[2].metric("Avg CE IV", fmt(calls.iv[calls.iv > 0].mean() if "iv" in calls else None, 2, "%"))
    c[3].metric("Avg PE IV", fmt(puts.iv[puts.iv > 0].mean() if "iv" in puts else None, 2, "%"))

    iv = pd.DataFrame({"CE IV": calls.iv.where(calls.iv > 0), "PE IV": puts.iv.where(puts.iv > 0)}).sort_index().dropna(how="all")
    if iv.empty:
        st.caption("No strikes with IV in this snapshot.")
        return
    iv.index = iv.index.map(lambda s: f"{s:.0f}")
    st.line_chart(iv, height=300, x_label="Strike", y_label="IV %", color=["#1f77b4", "#d62728"])
    st.caption(
        (f"Skew change is against the snapshot from {ist_time(previous.get('timestamp'))}. " if change is not None else "Skew change needs a previous snapshot. ")
        + "Strikes with no quoted IV are left blank, not filled in."
    )


live_market()
