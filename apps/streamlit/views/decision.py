from __future__ import annotations

import pandas as pd
import streamlit as st

from qn_ui.common import ACTION_COLOURS, badge, fmt, get_engine, ist_time, read_only_banner

engine = get_engine()
st.title("🧠 Market Brain")
read_only_banner()

GATE_HELP = {
    "direction": "A BULLISH or BEARISH direction exists",
    "confidence": "Signal confidence is 60 or more",
    "liquidity": "Near-ATM liquidity score is 50 or more",
    "market_state": "Market state is not LIQUIDITY_RISK or COMPRESSION",
    "data_integrity": "Snapshot passed validation",
    "context_alignment": "No 2+ opposing context signals in a gamma-transition setting",
    "trade_confirmation": "Confirmation V2 says TAKE_TRADE",
    "strategy_entry": "Selected strategy is allowed to open trades",
    "gamma_regime": "Gamma Blast: negative gamma",
    "volatility": "Gamma Blast: IV / expected move expanding",
    "gamma_transition": "Transition strategy: regime is GAMMA_TRANSITION",
    "cas_reentry": "Cash-session re-entry window",
    "paper_entry_lifecycle": "Paper rules: session, daily cap, cooldown, kill switch",
}
CONFIRMATION_HELP = {
    "key_level_break": "Spot broke the lookback snapshot's frozen support/resistance (mandatory)",
    "displacement": "Moved at least the minimum points since lookback (mandatory)",
    "direction_persistence": "Bias pointed the same way in both snapshots (required)",
    "volume_expansion": "Selected contract's volume rose",
    "oi_flow": "Option-chain OI flow agrees",
    "dealer_pressure": "Dealer delta agrees and aligns with OI flow",
    "option_premium_response": "Selected contract's premium rose",
}


def gate_table(gates: dict, helptext: dict) -> pd.DataFrame:
    return pd.DataFrame([{"": badge(bool(ok)), "Gate": name, "Meaning": helptext.get(name, "")} for name, ok in gates.items()])


@st.fragment(run_every=5)
def brain() -> None:
    state = engine.view()
    decision = state.get("decision")
    snap = state.get("snapshot") or {}
    if not isinstance(decision, dict):
        st.info("No live decision yet. Decisions are made every poll during 09:20–15:27 IST.")
        return
    signal = decision.get("signal") or {}
    adaptive = signal.get("adaptive") or {}
    risk = decision.get("risk") or {}
    plan = decision.get("execution_plan") or {}
    confirmation = risk.get("confirmation") or {}
    action = str(decision.get("decision_action") or decision.get("status") or "NO_TRADE")

    st.markdown(f"### :{ACTION_COLOURS.get(action, 'gray')}[{action}]  ·  {signal.get('direction', 'NEUTRAL')}  ·  confidence {fmt(signal.get('confidence'), 0)}")
    st.caption(f"{ist_time(snap.get('timestamp'))} · session phase {(decision.get('session') or {}).get('phase')} · compared against snapshot from {ist_time((state.get('previous') or {}).get('timestamp'))} (lookback {fmt(state['lookback_seconds'], 0)} s)")
    blockers = risk.get("reasons") or []
    if blockers:
        st.warning("Blocked by: " + ", ".join(blockers))

    market_state = ((snap.get("intelligence") or {}).get("market_state") or {}).get("state") or "—"
    st.dataframe(pd.DataFrame([{
        "Regime": adaptive.get("regime") or "—", "Strategy": adaptive.get("selected_strategy") or decision.get("strategy"),
        "Market state": market_state, "Risk profile": adaptive.get("risk_profile") or "—",
        "Readiness": fmt(adaptive.get("readiness_pct"), 0, "%"),
    }]), hide_index=True, width="stretch")
    if adaptive.get("reason"):
        st.caption("Selector: " + str(adaptive["reason"]))

    left, right = st.columns(2)
    with left:
        st.subheader("Signal votes")
        scores = signal.get("scores") or {}
        if scores:
            st.bar_chart(pd.Series(scores, name="points"), height=200)
        st.write("Evidence: " + (", ".join(signal.get("evidence") or []) or "none"))
        dealer = signal.get("dealer") or {}
        oi = signal.get("oi_flow") or {}
        gamma = signal.get("gamma") or {}
        st.dataframe(pd.DataFrame([
            {"Input": "OI flow", "Reading": oi.get("bias"), "Detail": oi.get("dominant_flow")},
            {"Input": "Dealer delta", "Reading": dealer.get("delta_pressure"), "Detail": f"alignment {dealer.get('alignment')}"},
            {"Input": "Gamma", "Reading": gamma.get("regime"), "Detail": f"{fmt(gamma.get('distance_points'), 0)} pts from flip"},
            {"Input": "Volatility", "Reading": (signal.get("volatility") or {}).get("regime"), "Detail": f"IV Δ {fmt((signal.get('volatility') or {}).get('iv_change_pct'), 1, '%')}"},
            {"Input": "Context", "Reading": (signal.get("context_alignment") or {}).get("status"), "Detail": f"{(signal.get('context_alignment') or {}).get('aligned')} aligned / {(signal.get('context_alignment') or {}).get('conflicting')} conflicting"},
        ]), hide_index=True, width="stretch")
    with right:
        st.subheader("Risk gates")
        st.dataframe(gate_table(risk.get("gates") or {}, GATE_HELP), hide_index=True, width="stretch")

    st.subheader(f"Trade confirmation · {confirmation.get('status', '—')}")
    st.caption(f"Level {fmt(confirmation.get('level'), 0)} · moved {fmt(confirmation.get('move_points'), 1)} pts (needs {fmt(confirmation.get('minimum_displacement_points'), 1)}) · {confirmation.get('score', 0)} of 6 supporting checks")
    if confirmation.get("gates"):
        st.dataframe(gate_table(confirmation["gates"], CONFIRMATION_HELP), hide_index=True, width="stretch")

    st.subheader(f"Execution plan · {plan.get('status')}")
    instrument = plan.get("instrument") or {}
    c = st.columns(5)
    c[0].metric("Contract", f"{fmt(instrument.get('strike'), 0)} {instrument.get('side', '')}" if instrument else "—")
    c[1].metric("Stop (spot)", fmt(plan.get("stop_spot"), 1))
    c[2].metric("Target (spot)", fmt(plan.get("target_spot"), 1))
    c[3].metric("Risk : reward", fmt(plan.get("risk_reward"), 2))
    c[4].metric("Orders", "DISABLED")

    events = (snap.get("intelligence") or {}).get("events") or []
    if events:
        st.subheader("Events")
        st.dataframe(pd.DataFrame(events), hide_index=True, width="stretch")
    with st.expander("Raw decision JSON"):
        st.json(decision, expanded=False)


brain()
