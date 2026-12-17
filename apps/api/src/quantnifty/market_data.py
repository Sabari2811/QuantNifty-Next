"""Provider normalisation and option-chain analytics.

This module is framework-free so the FastAPI service, the Streamlit app and the
tests share one implementation. It only describes the option chain it is given;
it never fabricates missing quotes or Greeks.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone
from typing import Any

import httpx

from quantnifty.strike_selector import select_strikes
from quantnifty.trade_level_engine import _pick_level

INDSTOCKS_BASE = "https://api.indstocks.com"
# Strikes either side of spot used for the near-ATM liquidity score.
LIQUIDITY_STRIKES_EACH_SIDE = 5


def num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def norm_leg(leg: dict[str, Any], strike: float, side: str, expiry: str | None = None) -> dict[str, Any]:
    g = leg.get("greeks") or {}
    return {
        "strike": float(strike), "side": side,
        "expiry": str(leg.get("expiry") or expiry or ""),
        "security_id": str(leg.get("security_id") or ""),
        "trading_symbol": str(leg.get("trading_symbol") or ""),
        "last_price": num(leg.get("last_price")),
        "previous_close": num(leg.get("previous_close_price", leg.get("previous_close"))),
        "oi": num(leg.get("oi")), "previous_oi": num(leg.get("previous_oi")),
        "volume": num(leg.get("volume")),
        "bid": num(leg.get("top_bid_price", leg.get("bid"))),
        "bid_qty": num(leg.get("top_bid_quantity", leg.get("bid_qty"))),
        "ask": num(leg.get("top_ask_price", leg.get("ask"))),
        "ask_qty": num(leg.get("top_ask_quantity", leg.get("ask_qty"))),
        "iv": num(leg.get("iv")),
        "delta": num(g.get("delta", leg.get("delta"))),
        "gamma": num(g.get("gamma", leg.get("gamma"))),
        "theta": num(g.get("theta", leg.get("theta"))),
        "vega": num(g.get("vega", leg.get("vega"))),
    }


def flatten_chain(data: dict[str, Any]) -> tuple[float, list[dict[str, Any]]]:
    root = data.get("data") or data
    strikes = root.get("strikes") or root.get("option_chain") or {}
    items = strikes.items() if isinstance(strikes, dict) else []
    rows = []
    for key, value in items:
        try:
            strike = float(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        for leg, side in ((value.get("ce") or value.get("call") or value.get("CE") or {}, "CE"),
                          (value.get("pe") or value.get("put") or value.get("PE") or {}, "PE")):
            if leg:
                rows.append(norm_leg(leg, strike, side, str(root.get("expiry") or "")))
    spot = num(root.get("underlying_ltp", root.get("underlying_price")))
    rows.sort(key=lambda r: (r["strike"], 0 if r["side"] == "CE" else 1))
    return spot, rows


def max_pain(rows: list[dict[str, Any]]) -> float | None:
    strikes = sorted({r["strike"] for r in rows})
    if not strikes:
        return None
    best, loss_best = None, float("inf")
    for expiry_price in strikes:
        loss = sum((max(0.0, expiry_price - r["strike"]) if r["side"] == "CE" else max(0.0, r["strike"] - expiry_price)) * r["oi"] for r in rows)
        if loss < loss_best:
            best, loss_best = expiry_price, loss
    return best


def expected_move_value(spot: float, atm_iv: float | None, expiry: str | None = None, now: datetime | None = None) -> float | None:
    if spot <= 0 or atm_iv is None or atm_iv <= 0:
        return None
    current = now or datetime.now(timezone.utc)
    days = 1.0
    if expiry:
        try:
            days = max(1.0, (datetime.strptime(str(expiry)[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc) - current).total_seconds() / 86400.0)
        except ValueError:
            pass
    return spot * (atm_iv / 100.0) * math.sqrt(days / 365.0)


def dealer_delta_exposure(rows: list[dict[str, Any]]) -> tuple[float, float]:
    """Return (dealer net delta, gross delta) assuming dealers are short all open interest.

    Provider deltas are signed (calls positive, puts negative), so customer net
    delta is sum(delta * OI) and the dealer side is its negative. The earlier
    implementation multiplied calls by -1 but left already-negative put deltas
    positive-signed, which made DEX negative on every chain.
    """
    customer = sum(r["delta"] * r["oi"] for r in rows)
    gross = sum(abs(r["delta"]) * r["oi"] for r in rows)
    return -customer, gross


def near_atm_liquidity_score(spot: float, rows: list[dict[str, Any]]) -> float:
    """Score 0-100 from median bid/ask spread as % of premium near ATM.

    1% spread scores 90, 5% scores 50, 10% or wider scores 0. No two-sided
    quotes near ATM scores 0 (fail closed: missing liquidity is not liquidity).
    """
    strikes = sorted({r["strike"] for r in rows}, key=lambda s: abs(s - spot))[: LIQUIDITY_STRIKES_EACH_SIDE * 2]
    spreads = []
    for r in rows:
        if r["strike"] not in strikes:
            continue
        bid, ask = r["bid"], r["ask"]
        if bid > 0 and ask >= bid:
            mid = (bid + ask) / 2.0
            spreads.append((ask - bid) / mid * 100.0)
    if not spreads:
        return 0.0
    spreads.sort()
    median = spreads[len(spreads) // 2]
    return max(0.0, min(100.0, 100.0 - median * 10.0))


def analytics(spot: float, rows: list[dict[str, Any]], expiry: str | None = None) -> dict[str, Any]:
    calls = [r for r in rows if r["side"] == "CE"]
    puts = [r for r in rows if r["side"] == "PE"]
    call_oi = sum(r["oi"] for r in calls)
    put_oi = sum(r["oi"] for r in puts)
    call_doi = sum(r["oi"] - r["previous_oi"] for r in calls)
    put_doi = sum(r["oi"] - r["previous_oi"] for r in puts)
    pcr = put_oi / call_oi if call_oi else None
    call_iv = [r["iv"] for r in calls if r["iv"] > 0]
    put_iv = [r["iv"] for r in puts if r["iv"] > 0]
    avg_call_iv = sum(call_iv) / len(call_iv) if call_iv else None
    avg_put_iv = sum(put_iv) / len(put_iv) if put_iv else None
    iv_skew = avg_put_iv - avg_call_iv if avg_put_iv is not None and avg_call_iv is not None else None
    atm = min((r for r in rows if r["iv"] > 0), key=lambda r: abs(r["strike"] - spot), default=None)
    atm_iv = atm["iv"] if atm else None
    # GEX keeps the project's historical sign convention (calls negative,
    # puts positive) so stored regimes stay comparable; see docs.
    gex = sum(r["gamma"] * r["oi"] * spot * spot * 0.01 * (-1 if r["side"] == "CE" else 1) for r in rows)
    dex, dex_gross = dealer_delta_exposure(rows)
    vanna_proxy = sum(r["vega"] * r["oi"] * (-1 if r["side"] == "CE" else 1) for r in rows)
    liquidity = near_atm_liquidity_score(spot, rows)
    by_strike: dict[float, float] = {}
    for r in rows:
        by_strike[r["strike"]] = by_strike.get(r["strike"], 0.0) + r["gamma"] * r["oi"] * spot * spot * 0.01 * (-1 if r["side"] == "CE" else 1)
    points = sorted(by_strike.items())
    gamma_flip = None
    for (a, ea), (b, eb) in zip(points, points[1:]):
        if ea == 0:
            gamma_flip = a
            break
        if ea * eb < 0:
            gamma_flip = a + (b - a) * (abs(ea) / (abs(ea) + abs(eb)))
            break
    if gamma_flip is None and points:
        gamma_flip = min(points, key=lambda p: abs(p[1]))[0]
    walls = []
    for side in ("CE", "PE"):
        side_rows = [r for r in rows if r["side"] == side]
        if side_rows:
            w = max(side_rows, key=lambda r: r["oi"] * abs(r["gamma"]))
            walls.append({"side": side, "strike": w["strike"], "exposure": w["oi"] * abs(w["gamma"])})
    # Key levels are option-chain OI/liquidity walls strictly below (PE) and
    # above (CE) spot, not merely the nearest strikes, so support and
    # resistance can never both equal spot.
    support_wall = _pick_level(rows, "PE", spot, "BULLISH")
    resistance_wall = _pick_level(rows, "CE", spot, "BEARISH")
    support = support_wall["strike"] if support_wall else None
    resistance = resistance_wall["strike"] if resistance_wall else None
    structure = "ABOVE_GAMMA_FLIP" if gamma_flip is not None and spot > gamma_flip else "BELOW_GAMMA_FLIP" if gamma_flip is not None else "UNAVAILABLE"
    dealer_flow = "PUT_SUPPORT" if put_doi > call_doi else "CALL_RESISTANCE" if call_doi > put_doi else "BALANCED"
    score = 50.0
    reasons = []
    if pcr is not None:
        if pcr > 1.15:
            score += 15; reasons.append("put OI dominance")
        elif pcr < 0.85:
            score -= 15; reasons.append("call OI dominance")
    if iv_skew is not None:
        if iv_skew < -2:
            score += 10; reasons.append("lower put IV")
        elif iv_skew > 2:
            score -= 10; reasons.append("higher put IV")
    if put_doi > call_doi:
        score += 10; reasons.append("positive put OI flow")
    elif call_doi > put_doi:
        score -= 10; reasons.append("positive call OI flow")
    if gamma_flip is not None:
        score += 5 if spot > gamma_flip else -5
    score = max(0.0, min(100.0, score))
    bias = "BULLISH" if score >= 60 else "BEARISH" if score <= 40 else "NEUTRAL"
    confidence = 50.0 if bias == "NEUTRAL" else min(99.0, 50.0 + abs(score - 50.0))
    expected_move = expected_move_value(spot, atm_iv, expiry)
    return {
        "spot": spot, "pcr": pcr, "call_oi": call_oi, "put_oi": put_oi,
        "call_oi_change": call_doi, "put_oi_change": put_doi,
        "gex": gex, "dex": dex, "dex_gross": dex_gross, "vanna_proxy": vanna_proxy,
        "iv_skew": iv_skew, "atm_iv": atm_iv, "gamma_flip": gamma_flip, "gamma_walls": walls,
        "max_pain": max_pain(rows),
        "expected_move": {"move": expected_move, "lower": spot - expected_move, "upper": spot + expected_move} if expected_move else None,
        "support": support, "resistance": resistance,
        "support_wall": support_wall, "resistance_wall": resistance_wall,
        "structure": structure, "dealer_flow": dealer_flow,
        "liquidity_score": round(liquidity, 1),
        "bullish_score": round(score, 1), "bearish_score": round(100 - score, 1),
        "bias": bias, "confidence": round(confidence, 1), "rationale": reasons,
        "strike_selection": select_strikes(spot, rows, bias, expected_move=expected_move),
        "data_integrity": "LIVE_PROVIDER", "rows": len(rows), "option_chain": rows,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


class IndstocksClient:
    """Minimal read-only INDstocks market-data client (GET requests only)."""

    def __init__(self, token: str, base: str = INDSTOCKS_BASE, timeout: float = 15.0) -> None:
        self.token = (token or "").strip()
        self.base = base
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.token)

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.token:
            raise RuntimeError("INDSTOCKS_API_TOKEN is not configured")
        headers = {"Authorization": self.token, "Accept": "application/json"}
        last = "provider request failed"
        for attempt in range(4):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.get(self.base + path, params=params, headers=headers)
                if response.status_code == 429 or response.status_code >= 500:
                    last = f"HTTP {response.status_code}"
                    await asyncio.sleep(0.5 * (2 ** attempt))
                    continue
                if response.status_code >= 400:
                    try:
                        payload = response.json()
                    except Exception:
                        payload = {}
                    detail = payload.get("debug_info") or payload.get("message") or payload.get("error")
                    raise RuntimeError(f"HTTP {response.status_code}: {detail or 'provider rejected request'}")
                return response.json()
            except RuntimeError:
                raise
            except Exception as exc:
                last = str(exc)
                await asyncio.sleep(0.5 * (2 ** attempt))
        raise RuntimeError(last)

    async def nearest_expiry(self) -> str:
        response = await self.get("/market/instruments/expiries", {"underlying": "NIFTY", "segment": "DERIVATIVE"})
        values = response.get("data") or []
        if not isinstance(values, list) or not values:
            raise RuntimeError("provider returned no upcoming NIFTY expiries")
        return str(values[0].get("expiry") if isinstance(values[0], dict) else values[0])

    async def option_chain(self, security_id: str, expiry: str, strike_count: int = 20) -> tuple[float, list[dict[str, Any]]]:
        raw = await self.get("/market/option-chain", {"exchange": "NSE", "segment": "INDEX", "underlying-scrip": security_id, "expiry": expiry, "strike_count": strike_count})
        spot, rows = flatten_chain(raw)
        if spot <= 0:
            raise RuntimeError("provider returned invalid NIFTY spot")
        if len(rows) < 2:
            raise RuntimeError("provider returned an empty or incomplete option chain")
        return spot, rows


async def _client_get_text(client: "IndstocksClient", path: str, params: dict[str, Any] | None = None) -> str:
    if not client.token:
        raise RuntimeError("INDSTOCKS_API_TOKEN is not configured")
    async with httpx.AsyncClient(timeout=max(client.timeout, 60.0)) as http:
        response = await http.get(client.base + path, params=params, headers={"Authorization": client.token})
    if response.status_code >= 400:
        raise RuntimeError(f"HTTP {response.status_code}: instruments download failed")
    return response.text


def nearest_nifty_future(csv_text: str, today: str | None = None) -> str | None:
    """Scrip code (NFO_<id>) of the nearest unexpired NIFTY index future in the
    provider's F&O instruments CSV. Read-only lookup; nothing is written."""
    import csv
    import io
    from zoneinfo import ZoneInfo

    day = today or datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    best: tuple[str, str] | None = None
    for row in csv.DictReader(io.StringIO(csv_text)):
        if str(row.get("INSTRUMENT_NAME") or "").strip() != "FUTIDX":
            continue
        if str(row.get("UNDERLYING_SCRIP_NAME") or "").strip().upper() != "NIFTY":
            continue
        raw = str(row.get("EXPIRY_DATE") or "").strip()
        try:
            expiry = datetime.strptime(raw.split(" ")[0], "%m/%d/%Y").date().isoformat()
        except ValueError:
            continue
        if expiry < day:
            continue
        if best is None or expiry < best[0]:
            best = (expiry, str(row.get("SECURITY_ID") or "").strip())
    return f"NFO_{best[1]}" if best and best[1] else None


async def resolve_nifty_future(client: "IndstocksClient") -> str | None:
    return nearest_nifty_future(await _client_get_text(client, "/market/instruments", {"source": "fno"}))


async def futures_quote(client: "IndstocksClient", scrip: str) -> dict[str, Any]:
    """Last price and cumulative day volume of a futures contract."""
    raw = await client.get("/market/quotes/full", {"scrip-codes": scrip})
    data = (raw.get("data") or {}).get(scrip) if isinstance(raw.get("data"), dict) else None
    if not isinstance(data, dict):
        raise RuntimeError(f"provider returned no quote for {scrip}")
    price = num(data.get("live_price"))
    if price <= 0:
        raise RuntimeError(f"provider returned invalid price for {scrip}")
    return {"scrip": scrip, "ltp": price, "volume": num(data.get("volume")), "day_open": num(data.get("day_open")), "day_high": num(data.get("day_high")), "day_low": num(data.get("day_low"))}


async def futures_candles(client: "IndstocksClient", scrip: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Historical 1-minute candles ({ts seconds, o, h, l, c, v}) for a contract."""
    params = {"scrip-codes": scrip, "start_time": int(start.timestamp() * 1000), "end_time": int(end.timestamp() * 1000)}
    raw = await client.get("/market/historical/1minute", params)
    block = (raw.get("data") or {}).get(scrip) if isinstance(raw.get("data"), dict) else None
    candles = (block or {}).get("candles") if isinstance(block, dict) else None
    return [c for c in (candles or []) if isinstance(c, dict)]
