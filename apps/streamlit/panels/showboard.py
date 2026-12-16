"""Chain Showboard view: what is happening at each ITM/ATM strike, in words."""
from __future__ import annotations

import html
import json
import os
from pathlib import Path

import streamlit as st

from qn_ui.common import REPO_ROOT, get_engine, ist_time
from qn_ui.showboard import build_board, fmt_qty

engine = get_engine()

REPLAY_PATH = Path(os.getenv("QN_SHOWBOARD_REPLAY", str(REPO_ROOT / ".quantnifty" / "showboard_replay.jsonl")))

CSS = """
<style>
.sb{font-family:ui-sans-serif,system-ui;font-size:.92rem}
.sb-row{display:grid;grid-template-columns:118px 1fr 210px 1fr 118px;gap:6px;align-items:center;padding:3px 0;border-bottom:1px solid rgba(128,128,128,.15)}
.sb-row.atm{background:rgba(255,200,0,.12);border-radius:6px}
.sb-head{font-weight:600;opacity:.7;font-size:.8rem;text-transform:uppercase;letter-spacing:.04em}
.sb-ce,.sb-pe{display:flex;align-items:center;gap:2px;white-space:nowrap;min-width:0}.sb-ce{justify-content:flex-end}.sb-ce>span,.sb-pe>span{flex-shrink:0}.sb-ce>.sb-hint,.sb-pe>.sb-hint{flex-shrink:1;min-width:0;overflow:hidden;text-overflow:ellipsis}
.sb-strike{text-align:center;font-weight:700;font-size:1.02rem;line-height:1.2}
.sb-tags{display:block;line-height:1}
.sb-tag{display:inline-block;font-size:.68rem;font-weight:600;padding:0 6px;margin:1px;border-radius:8px;background:rgba(130,80,223,.15);color:#8250df}
.sb-tag.spot{background:rgba(255,170,0,.22);color:#9a6700}
.sb-tag.flip{background:rgba(207,34,46,.12);color:#cf222e}
.sb-chip{display:inline-block;padding:2px 9px;border-radius:12px;color:#fff;font-weight:600;font-size:.82rem}
.sb-actor{font-size:.78rem;opacity:.85;margin:0 6px}
.sb-bars{letter-spacing:-1px;font-size:.8rem;margin:0 4px}
.sb-hint{font-size:.7rem;opacity:.6;font-style:italic;margin:0 4px}
.sb-busy{font-size:.75rem}
.sb-quiet{opacity:.35;font-size:.8rem}
.sb-hold{display:inline-block;padding:1px 7px;border-radius:10px;font-size:.74rem;font-weight:700;border:2px solid;margin:0 4px}
.sb-size{font-size:.74rem;line-height:1.15;padding:2px 6px;border-radius:6px;min-width:0}
.sb-size.ce{text-align:right}.sb-size.pe{text-align:left}
.sb-size b{font-size:.8rem}.sb-size .vol{opacity:.6}
.sb-size .bar{height:3px;border-radius:2px;margin-top:2px;background:rgba(128,128,128,.15)}
.sb-size .bar>i{display:block;height:3px;border-radius:2px}
.sb-size.ce .bar>i{background:#cf222e;margin-left:auto}.sb-size.pe .bar>i{background:#1a7f37}
.sb-size.big b{color:#8250df}
.sb-size.alert{background:rgba(255,140,0,.18);outline:1px solid rgba(255,140,0,.6)}
.sb-alert{display:block;font-weight:700;color:#bc4c00;font-size:.7rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sb-events{border-left:3px solid #8250df;padding:4px 10px;margin:6px 0 12px 0}
</style>
"""


def hold_html(leg: dict) -> str:
    hold = leg.get("hold")
    if not hold:
        return ""
    colour = "#1a7f37" if hold["flow"] == "LONG_BUILDUP" else "#cf222e"
    return f'<span class="sb-hold" style="border-color:{colour};color:{colour}" title="OI built up steadily over the window">💪 {html.escape(hold["label"])}</span>'


def leg_html(leg: dict | None, side: str) -> str:
    if leg == "OTM":
        return ""
    if leg is None:
        return '<span class="sb-quiet">—</span>'
    if leg["flow"] == "QUIET":
        hint = f'<span class="sb-hint">{html.escape(" · ".join(leg["hints"]))}</span>' if leg["hints"] else ""
        quiet = hold_html(leg) + '<span class="sb-quiet">quiet</span>'
        return f'{hint}{quiet}' if side == "CE" else f'{quiet}{hint}'
    bars = "▮" * leg["strength"] + "▯" * (3 - leg["strength"])
    parts = [
        f'<span class="sb-chip" style="background:{leg["colour"]}">{html.escape(leg["label"])}</span>',
        f'<span class="sb-actor">{html.escape(leg["actor"])}</span>' if leg["actor"] else "",
        hold_html(leg),
        f'<span class="sb-bars" style="color:{leg["colour"]}" title="Size of the OI change against the biggest on the board">{bars}</span>',
        '<span class="sb-busy" title="Among the three busiest contracts since the last snapshot">🔥</span>' if leg["busy"] else "",
        f'<span class="sb-hint" title="Top-of-book hint, not order flow">{html.escape(" · ".join(leg["hints"]))}</span>' if leg["hints"] else "",
    ]
    if side == "CE":
        parts.reverse()
    return "".join(parts)


def size_html(cell: dict | None, side: str) -> str:
    """Total OI and day volume for one contract, with a bar against the side's biggest OI."""
    if not cell:
        return f'<div class="sb-size {side.lower()}"></div>'
    cls = f"sb-size {side.lower()}" + (" big" if cell["big"] else "") + (" alert" if cell["alert"] else "")
    alert = f'<span class="sb-alert" title="{html.escape(cell["alert"]["text"])}">⚡ {html.escape(cell["alert"]["short"])}</span>' if cell["alert"] else ""
    title = "One of the two biggest OI positions on this side" if cell["big"] else "Total open interest and today's volume"
    return (
        f'<div class="{cls}" title="{title}"><b>OI {fmt_qty(cell["oi"])}</b>{" 🏔" if cell["big"] else ""}'
        f'<br><span class="vol">Vol {fmt_qty(cell["volume"])}</span>'
        f'<div class="bar"><i style="width:{max(2, round(cell["share"] * 100))}%"></i></div>{alert}</div>'
    )


def tag_html(tag: str) -> str:
    cls = "spot" if tag == "Spot here" else "flip" if "flip" in tag else ""
    return f'<span class="sb-tag {cls}">{html.escape(tag)}</span>'


def render(board: dict, caption: str) -> None:
    st.caption(caption)
    if board["events"]:
        items = "".join(f"<div>• {html.escape(e)}</div>" for e in board["events"])
        st.markdown(f'<div class="sb sb-events"><b>What changed</b>{items}</div>', unsafe_allow_html=True)
    else:
        st.markdown('<div class="sb sb-events"><b>What changed</b><div>No strike moved past the noise floor.</div></div>', unsafe_allow_html=True)
    rows = ['<div class="sb"><div class="sb-row sb-head"><div class="sb-size ce">Call OI · Vol</div><div class="sb-ce">Calls · ITM + ATM</div>'
            '<div class="sb-strike">Strike</div><div class="sb-pe">Puts · ITM + ATM</div><div class="sb-size pe">Put OI · Vol</div></div>']
    for r in reversed(board["rows"]):  # high strikes on top, like a ladder
        atm = " atm" if r["strike"] == board.get("atm") else ""
        tags = "".join(tag_html(t) for t in r["tags"])
        rows.append(
            f'<div class="sb-row{atm}">{size_html(r["size"].get("CE"), "CE")}<div class="sb-ce">{leg_html(r.get("CE"), "CE")}</div>'
            f'<div class="sb-strike">{r["strike"]:,.0f}<span class="sb-tags">{tags}</span></div>'
            f'<div class="sb-pe">{leg_html(r.get("PE"), "PE")}</div>{size_html(r["size"].get("PE"), "PE")}</div>'
        )
    rows.append("</div>")
    st.markdown(CSS + "".join(rows), unsafe_allow_html=True)
    st.caption(
        "Labels compare each contract with the previous snapshot: OI up + premium up = long buildup (buyers entering), "
        "OI up + premium down = short buildup (writers entering), OI down + premium up = short covering (writers exiting), "
        "OI down + premium down = long unwinding (buyers exiting). Changes under one lot or one tick count as quiet. "
        "Bars rank the OI change against the biggest on the board. 💪 holding = OI built up by at least 10 lots over the window, "
        "with most moves in the same direction (top three per side).  Grey italic notes are top-of-book hints, not order flow. "
        "OI · Vol columns cover ITM, ATM and the two nearest OTM strikes on each side: total open interest and today's volume, with a bar against the biggest OI on that side "
        "and 🏔 on the two biggest among them. ⚡ marks a rapid change in the last minute: OI moved by 20+ lots and 1.5%+ of its size, "
        "or the minute's volume was 50+ lots and 3× that contract's usual minute (needs 3 min of history)."
    )


def provider_previous(snap: dict) -> dict:
    """The provider's own previous OI / previous close, as a baseline snapshot."""
    rows = [dict(r, oi=r["previous_oi"], last_price=r["previous_close"]) for r in snap.get("option_chain") or []]
    return {"option_chain": rows}


def load_replay() -> list[dict]:
    if not REPLAY_PATH.exists():
        return []
    return [json.loads(line) for line in REPLAY_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def controls() -> tuple[str, int, int]:
    """Source, strikes each side and holding window. Drawn outside the 5 s loop."""
    source = st.radio(
        "Source", ["Live (every poll)", "Replay recorded snapshots", "Closing chain vs provider's previous values"],
        horizontal=True, label_visibility="collapsed", key="sb_source",
    )
    c1, c2 = st.columns(2)
    width = c1.select_slider("Strikes each side of spot", options=[4, 6, 8, 10], value=6, key="sb_width")
    window_min = c2.select_slider("Holding window (minutes)", options=[5, 10, 15, 30], value=15, key="sb_window")
    return source, width, window_min


def record_live(snap: dict | None) -> list[dict]:
    """Recent live snapshots for the holding window and alerts.

    The engine keeps them (about 33 min at 5 s), so every browser tab sees the
    same full window, including tabs opened after the run started.
    """
    history = engine.recent_snapshots()
    if isinstance(snap, dict) and (not history or history[-1].get("timestamp") != snap.get("timestamp")):
        history.append(snap)
    return history


def span_label(window: list[dict], window_min: int) -> str:
    """Say how much history the window really covers, so labels never overstate it."""
    from datetime import datetime

    if len(window) < 2:
        return f"{window_min} min"
    start, end = (datetime.fromisoformat(str(f.get("timestamp")).replace("Z", "+00:00")) for f in (window[0], window[-1]))
    have = (end - start).total_seconds() / 60
    return f"{window_min} min" if have >= window_min - 0.5 else f"the last {max(1, round(have))} min (of {window_min})"


def window_of(frames: list[dict], end: int, window_min: int) -> list[dict]:
    """Snapshots within window_min minutes before frames[end], oldest first."""
    from datetime import datetime, timedelta

    def ts(f: dict):
        return datetime.fromisoformat(str(f.get("timestamp")).replace("Z", "+00:00"))

    stop = ts(frames[end]) - timedelta(minutes=window_min)
    return [f for f in frames[: end + 1] if ts(f) >= stop]


def show(state: dict, source: str, width: int, window_min: int) -> None:
    if source.startswith("Live"):
        snap = state.get("snapshot")
        if not isinstance(snap, dict):
            st.info("No live snapshot yet. Outside 09:15–15:30 IST use the replay or closing-chain view.")
            return
        history = record_live(snap)
        prev = history[-2] if len(history) > 1 else None
        window = window_of(history, len(history) - 1, window_min)
        board = build_board(snap, prev, width, window=window, window_label=span_label(window, window_min))
        render(board, f"Snapshot {ist_time(snap.get('timestamp'))} vs {ist_time((prev or {}).get('timestamp'))} · poller every {engine.poll_seconds:.0f} s")
    elif source.startswith("Replay"):
        frames = load_replay()
        if len(frames) < 2:
            st.info(f"Need at least two recorded snapshots in {REPLAY_PATH.name}.")
            return
        step = st.session_state.get("sb_step", 1)
        step = 1 if step >= len(frames) else step
        st.session_state["sb_step"] = step + 1
        cur, prev = frames[step], frames[step - 1]
        window = window_of(frames, step, window_min)
        board = build_board(cur, prev, width, window=window, window_label=span_label(window, window_min))
        render(board, f"Replay {step}/{len(frames) - 1}: {ist_time(cur.get('timestamp'))} vs {ist_time(prev.get('timestamp'))} · advances every 5 s")
    else:
        snap = state.get("snapshot")
        if not isinstance(snap, dict):
            if not st.button("Load the latest chain once", key="sb_load_once"):
                st.info("No chain loaded yet.")
                return
            import asyncio
            asyncio.run(engine.fetch_once())
            snap = engine.view()["snapshot"]
        board = build_board(snap, provider_previous(snap), width, compare_volume=False)
        render(board, f"Closing chain {ist_time(snap.get('timestamp'))} vs the provider's previous_oi / previous_close fields")

