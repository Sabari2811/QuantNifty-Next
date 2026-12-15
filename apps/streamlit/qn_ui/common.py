"""Shared setup for the QuantNifty Streamlit app.

Environment is configured before any quantnifty module touches storage, so the
paper manager recovers state from the local SQLite file on first use.
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import streamlit as st

REPO_ROOT = Path(__file__).resolve().parents[3]
IST = ZoneInfo("Asia/Kolkata")
SECRET_NAMES = {"INDSTOCKS_API_TOKEN", "INDSTOCKS_TOKEN", "DATABASE_URL", "QUANTNIFTY_DATABASE_URL"}


def load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines from .env.local without overriding real env vars."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name, value = name.strip(), value.strip().strip('"').strip("'")
        if name and value and name not in os.environ:
            os.environ[name] = value


def configure_environment() -> None:
    load_env_file(REPO_ROOT / ".env.local")
    # Local durable store. Postgres is only used if a DATABASE_URL is set explicitly.
    os.environ.setdefault("QUANTNIFTY_SQLITE_PATH", str(REPO_ROOT / ".quantnifty" / "quantnifty.sqlite3"))
    os.environ.setdefault("QUANTNIFTY_LEARNING_ROOT", str(REPO_ROOT / ".quantnifty" / "jsonl"))


@st.cache_resource(show_spinner=False)
def get_engine():
    """One live engine per Streamlit server process (shared by all browser tabs)."""
    from quantnifty.live_engine import LiveEngine
    from quantnifty.market_data import IndstocksClient

    token = os.getenv("INDSTOCKS_API_TOKEN") or os.getenv("INDSTOCKS_TOKEN") or ""
    engine = LiveEngine(
        IndstocksClient(token),
        security_id=os.getenv("NIFTY_SECURITY_ID", "40000001"),
        expiry=os.getenv("NIFTY_EXPIRY", ""),
        poll_seconds=float(os.getenv("POLL_SECONDS", "15")),
        lookback_seconds=float(os.getenv("CONFIRMATION_LOOKBACK_SECONDS", "60")),
    )
    if os.getenv("QUANTNIFTY_AUTOSTART", "1") == "1" and engine.client.configured:
        engine.start()
    return engine


# ---------- formatting helpers ----------
def fmt(value: Any, digits: int = 2, suffix: str = "") -> str:
    if value is None or value == "":
        return "—"
    try:
        return f"{float(value):,.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return str(value)


def fmt_inr_scale(value: Any) -> str:
    """Short Indian-scale number for narrow metric tiles: Cr, L, or plain. Missing stays "—"."""
    if value is None or value == "":
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    size = abs(number)
    if size >= 1e7:
        crores = number / 1e7
        return f"{crores:,.0f} Cr" if abs(crores) >= 100 else f"{crores:,.2f} Cr"
    if size >= 1e5:
        return f"{number / 1e5:,.1f} L"
    return f"{number:,.0f}"


def ist_time(value: Any) -> str:
    if value in (None, ""):
        return "—"
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(float(value), IST)
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(IST)
        return dt.strftime("%d %b %H:%M:%S IST")
    except (TypeError, ValueError, OSError):
        return str(value)


def today_ist() -> str:
    return datetime.now(IST).date().isoformat()


def badge(ok: bool | None) -> str:
    return "✅" if ok is True else "❌" if ok is False else "➖"


ACTION_COLOURS = {"TAKE_TRADE": "green", "HOLD_ACTIVE_TRADE": "blue", "WAIT_CONFIRMATION": "orange", "NO_TRADE": "gray"}


def read_only_banner() -> None:
    st.caption("READ-ONLY · paper trades are simulations, never broker orders · trading = DISABLED")
