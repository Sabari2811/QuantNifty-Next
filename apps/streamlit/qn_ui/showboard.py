"""Plain-language option chain showboard (prototype).

Every label here comes from two option-chain snapshots of the same contracts:
OI change, premium change, volume change, top-of-book quotes and the gamma
the provider already sends. Nothing is inferred that those fields cannot show.
In particular there is no trade-by-trade aggressor side in the INDstocks
option chain, so "aggressive" versus "passive" buying is not labelled; the
last-trade position inside the spread is shown as a hint only.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# label -> (who is acting, colour)
FLOW = {
    "LONG_BUILDUP": ("Long buildup", "Buyers entering", "#1a7f37"),
    "SHORT_BUILDUP": ("Short buildup", "Writers entering", "#cf222e"),
    "SHORT_COVERING": ("Short covering", "Writers exiting", "#2f81f7"),
    "LONG_UNWINDING": ("Long unwinding", "Buyers exiting", "#bf8700"),
    "OI_UP_PRICE_FLAT": ("OI adding", "Price flat", "#6e7781"),
    "OI_DOWN_PRICE_FLAT": ("OI shedding", "Price flat", "#6e7781"),
    "QUIET": ("Quiet", "", "#afb8c1"),
}


@dataclass
class Thresholds:
    # Changes smaller than this are treated as noise, not a transition.
    min_oi_change: float = 65.0      # one NIFTY lot, in the provider's OI units
    min_price_change: float = 0.05   # one tick
    book_tilt_ratio: float = 2.0     # top bid qty vs top ask qty
    # "Holding" over the short window: net OI change of at least this many
    # lots, in the same direction on most of the snapshots that moved.
    hold_min_lots: float = 10.0
    hold_consistency: float = 0.6
    lot_size: float = 65.0


def classify(d_oi: float, d_price: float, t: Thresholds) -> str:
    if abs(d_oi) < t.min_oi_change:
        return "QUIET"
    if abs(d_price) < t.min_price_change:
        return "OI_UP_PRICE_FLAT" if d_oi > 0 else "OI_DOWN_PRICE_FLAT"
    if d_oi > 0:
        return "LONG_BUILDUP" if d_price > 0 else "SHORT_BUILDUP"
    return "SHORT_COVERING" if d_price > 0 else "LONG_UNWINDING"


def last_trade_hint(row: dict[str, Any]) -> str | None:
    """Where the last traded price sits against the current best bid/ask.

    This is one print against the book at snapshot time, not order flow.
    """
    ltp, bid, ask = row.get("last_price") or 0, row.get("bid") or 0, row.get("ask") or 0
    if ltp <= 0 or bid <= 0 or ask <= 0 or ask < bid:
        return None
    if ltp >= ask:
        return "last trade at offer"
    if ltp <= bid:
        return "last trade at bid"
    return None


def book_tilt(row: dict[str, Any], t: Thresholds) -> str | None:
    bq, aq = row.get("bid_qty") or 0, row.get("ask_qty") or 0
    if bq <= 0 or aq <= 0:
        return None
    if bq >= aq * t.book_tilt_ratio:
        return "bids stacked"
    if aq >= bq * t.book_tilt_ratio:
        return "offers stacked"
    return None


def _strength(value: float, peak: float) -> int:
    """0-3 bars relative to the biggest move on the board (no raw numbers shown)."""
    if peak <= 0 or value <= 0:
        return 0
    share = value / peak
    return 3 if share >= 0.6 else 2 if share >= 0.25 else 1


HOLD = {
    "LONG_BUILDUP": "Buyers holding",
    "SHORT_BUILDUP": "Writers holding",
}


def holding(window: list[dict[str, Any]], strike: float, side: str, t: Thresholds) -> dict[str, Any] | None:
    """Who has kept adding positions at this contract across the window.

    window is oldest-first snapshots. A side "holds" when OI grew by at least
    hold_min_lots over the window and most of the snapshot-to-snapshot moves
    that passed the noise floor pointed the same way (buildup, not covering).
    """
    legs = [_index(s.get("option_chain") or []).get((strike, side)) for s in window]
    legs = [l for l in legs if l is not None]
    if len(legs) < 3:
        return None
    net_oi = float(legs[-1]["oi"]) - float(legs[0]["oi"])
    net_price = float(legs[-1]["last_price"]) - float(legs[0]["last_price"])
    if net_oi < t.hold_min_lots * t.lot_size:
        return None
    flow = classify(net_oi, net_price, t)
    if flow not in HOLD:
        return None
    steps = [classify(float(b["oi"]) - float(a["oi"]), float(b["last_price"]) - float(a["last_price"]), t) for a, b in zip(legs, legs[1:])]
    active = [x for x in steps if x != "QUIET"]
    if not active:
        return None
    agree = sum(1 for x in active if x == flow) / len(active)
    if agree < t.hold_consistency:
        return None
    return {"label": HOLD[flow], "flow": flow, "net_oi": net_oi}


def _index(rows: list[dict[str, Any]]) -> dict[tuple[float, str], dict[str, Any]]:
    return {(float(r["strike"]), str(r["side"])): r for r in rows or []}


def is_itm_or_atm(strike: float, side: str, atm: float) -> bool:
    """Calls are in the money below spot, puts above; the ATM strike counts for both."""
    return strike <= atm if side == "CE" else strike >= atm


def build_board(current: dict[str, Any], previous: dict[str, Any] | None, strikes_each_side: int = 8,
                thresholds: Thresholds | None = None, compare_volume: bool = True,
                itm_atm_only: bool = True, window: list[dict[str, Any]] | None = None,
                window_label: str = "") -> dict[str, Any]:
    t = thresholds or Thresholds()
    spot = float(current.get("spot") or 0)
    cur = _index(current.get("option_chain") or [])
    prev = _index((previous or {}).get("option_chain") or [])
    all_strikes = sorted({k[0] for k in cur})
    if not all_strikes:
        return {"rows": [], "events": [], "spot": spot}
    atm = min(all_strikes, key=lambda s: abs(s - spot))
    i = all_strikes.index(atm)
    strikes = all_strikes[max(0, i - strikes_each_side): i + strikes_each_side + 1]

    walls = {w["side"]: float(w["strike"]) for w in current.get("gamma_walls") or []}
    flip = current.get("gamma_flip")
    flip_strike = min(strikes, key=lambda s: abs(s - float(flip))) if flip is not None else None

    legs: dict[tuple[float, str], dict[str, Any]] = {}
    for strike in strikes:
        for side in ("CE", "PE"):
            row = cur.get((strike, side))
            if row is None or (itm_atm_only and not is_itm_or_atm(strike, side, atm)):
                continue
            before = prev.get((strike, side))
            if before is None:
                legs[(strike, side)] = {"flow": None, "d_oi": 0.0, "d_vol": 0.0, "row": row}
                continue
            d_oi = float(row["oi"]) - float(before["oi"])
            d_price = float(row["last_price"]) - float(before["last_price"])
            d_vol = max(0.0, float(row.get("volume") or 0) - float(before.get("volume") or 0)) if compare_volume else 0.0
            legs[(strike, side)] = {"flow": classify(d_oi, d_price, t), "d_oi": d_oi, "d_vol": d_vol, "row": row}

    peak_oi = max((abs(l["d_oi"]) for l in legs.values() if l["flow"] not in (None, "QUIET")), default=0.0)
    vols = sorted((l["d_vol"] for l in legs.values() if l["d_vol"] > 0), reverse=True)
    busy_floor = vols[min(2, len(vols) - 1)] if vols else None  # top three by traded volume since last snapshot

    board = []
    for strike in strikes:
        tags = []
        if strike == atm:
            tags.append("Spot here")
        if walls.get("CE") == strike:
            tags.append("Call gamma wall")
        if walls.get("PE") == strike:
            tags.append("Put gamma wall")
        if flip_strike == strike:
            tags.append("Gamma flip zone")
        if current.get("resistance") == strike:
            tags.append("Resistance")
        if current.get("support") == strike:
            tags.append("Support")
        entry: dict[str, Any] = {"strike": strike, "tags": tags}
        for side in ("CE", "PE"):
            leg = legs.get((strike, side))
            if leg is None:
                entry[side] = "OTM" if itm_atm_only and not is_itm_or_atm(strike, side, atm) else None
                continue
            flow = leg["flow"] or "QUIET"
            hold = holding(window, strike, side, t) if window else None
            hints = [h for h in (last_trade_hint(leg["row"]), book_tilt(leg["row"], t)) if h]
            entry[side] = {
                "flow": flow, "label": FLOW[flow][0], "actor": FLOW[flow][1], "colour": FLOW[flow][2],
                "strength": _strength(abs(leg["d_oi"]), peak_oi) if flow != "QUIET" else 0,
                "busy": busy_floor is not None and leg["d_vol"] > 0 and leg["d_vol"] >= busy_floor,
                "hints": hints,
                "hold": hold,
            }
        board.append(entry)

    for side in ("CE", "PE"):
        held = sorted((r[side] for r in board if isinstance(r.get(side), dict) and r[side]["hold"]), key=lambda l: -l["hold"]["net_oi"])
        for rank, leg in enumerate(held):
            leg["hold"]["strong"] = rank < 3
            if rank >= 3:
                leg["hold"] = None
    events = transition_events(current, previous, board)
    for r in board:
        for side in ("CE", "PE"):
            leg = r.get(side)
            if isinstance(leg, dict) and leg.get("hold"):
                events.insert(0, f"{r['strike']:,.0f} {side}: {leg['hold']['label'].lower()} over {window_label or 'the window'}")
    return {"rows": board, "events": events, "spot": spot, "atm": atm, "gamma_flip": flip}


def transition_events(current: dict[str, Any], previous: dict[str, Any] | None, board: list[dict[str, Any]]) -> list[str]:
    events: list[str] = []
    if previous:
        flip_now, flip_before = current.get("gamma_flip"), previous.get("gamma_flip")
        spot_now, spot_before = current.get("spot"), previous.get("spot")
        if None not in (flip_now, spot_now, spot_before):
            if spot_before <= flip_now < spot_now:
                events.append(f"Spot crossed above the gamma flip ({flip_now:,.0f}): dealers likely dampen moves")
            elif spot_before >= flip_now > spot_now:
                events.append(f"Spot crossed below the gamma flip ({flip_now:,.0f}): dealers likely amplify moves")
        before_walls = {w["side"]: w["strike"] for w in previous.get("gamma_walls") or []}
        for w in current.get("gamma_walls") or []:
            old = before_walls.get(w["side"])
            if old is not None and old != w["strike"]:
                name = "Call" if w["side"] == "CE" else "Put"
                events.append(f"{name} gamma wall moved {old:,.0f} → {w['strike']:,.0f}")
    strong = []
    for row in board:
        for side in ("CE", "PE"):
            leg = row.get(side)
            if isinstance(leg, dict) and leg["strength"] == 3:
                strong.append(f"{row['strike']:,.0f} {side}: {leg['label'].lower()} ({leg['actor'].lower()})")
    events.extend(strong[:6])
    return events
