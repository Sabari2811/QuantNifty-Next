"""Trade Audit section: why each paper trade opened and closed."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from qn_ui.common import badge, fmt, ist_time


def render(day: str) -> None:
    from quantnifty.recording_api import paper_trade_audit

    st.subheader("Trade audit")
    st.caption("Why each paper trade opened and closed, joined to the exact decision and snapshot stored at entry.")
    data = paper_trade_audit(day=day)
    audits = data.get("audits") or []
    if not audits:
        st.info("No paper trades recorded on this day.")
        return

    # Each trade is stored as an OPEN event and later a CLOSED event: keep the latest per trade.
    latest: dict[str, dict] = {}
    for a in audits:
        tid = str(a.get("trade_id"))
        if tid not in latest or str(a.get("status") or "").upper() == "CLOSED":
            latest[tid] = a
    options = {f"{a.get('trade_id')} · {(a.get('entry') or {}).get('direction')} · {a.get('status')}": a for a in latest.values()}
    audit = options[st.selectbox("Trade", list(options), key="audit_trade")]
    entry = audit.get("entry") or {}
    exit_ = audit.get("exit") or {}
    instrument = entry.get("instrument") or {}

    c = st.columns(5)
    c[0].metric("Contract", f"{fmt(instrument.get('strike'), 0)} {instrument.get('side', '')}")
    c[1].metric("Entry", fmt(entry.get("premium")), ist_time(entry.get("timestamp")), delta_color="off")
    c[2].metric("Exit", fmt(exit_.get("premium")), ist_time(exit_.get("timestamp")), delta_color="off")
    c[3].metric("Realised P&L", fmt(exit_.get("realized_pnl"), 0, " ₹"))
    c[4].metric("Exit reason", str(exit_.get("reason") or "—"))

    decision = audit.get("decision") or {}
    checklist = decision.get("checklist") or {}
    if checklist:
        st.markdown("**Entry checklist**")
        rows = []
        for name, item in checklist.items():
            item = item if isinstance(item, dict) else {"passed": bool(item), "value": item}
            value = item.get("value")
            rows.append({"": badge(item.get("passed")), "Check": name, "Value": "" if isinstance(value, (dict, bool)) or value is None else str(value)})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        st.caption("execution_enabled is always ❌: the app never places broker orders.")

    c = st.columns(2)
    with c[0]:
        st.markdown("**Entry risk plan**")
        st.json(entry.get("risk") or {}, expanded=True)
    with c[1]:
        st.markdown("**Exit reasons**")
        st.json(exit_.get("reasons") or {}, expanded=True)
    completeness = audit.get("completeness") or {}
    if completeness.get("missing"):
        st.warning("Missing from the stored record: " + ", ".join(map(str, completeness["missing"])))
    with st.expander("Full audit record"):
        st.json(audit, expanded=False)
