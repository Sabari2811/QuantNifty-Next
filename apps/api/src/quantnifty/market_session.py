from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from quantnifty.exchange_calendar import calendar_status, holiday_name

IST = ZoneInfo("Asia/Kolkata")
# Paid application runtime window. The live market-provider window is narrower.
RUNTIME_OPEN = time(9, 0)
RUNTIME_CLOSE = time(16, 0)
# QuantNifty-Next policy: live NIFTY provider access stops at 15:30 IST.
MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)


def application_runtime_state(now: datetime | None = None) -> dict[str, object]:
    """Return the intended weekday application runtime window in IST."""
    current = (now or datetime.now(IST)).astimezone(IST)
    if current.weekday() >= 5:
        return {"open": False, "phase": "CLOSED", "reason": "weekend", "local_time": current.isoformat()}
    holiday = holiday_name(current.date())
    if holiday:
        return {"open": False, "phase": "CLOSED", "reason": "exchange_holiday", "holiday": holiday, "local_time": current.isoformat()}
    if current.time() < RUNTIME_OPEN:
        return {"open": False, "phase": "PRE_RUNTIME", "reason": "before_09:00", "local_time": current.isoformat()}
    if current.time() >= RUNTIME_CLOSE:
        return {"open": False, "phase": "CLOSED", "reason": "after_16:00", "local_time": current.isoformat()}
    return {"open": True, "phase": "RUNTIME", "reason": "weekday_runtime_window", "local_time": current.isoformat()}


def is_application_runtime_window(now: datetime | None = None) -> bool:
    return bool(application_runtime_state(now)["open"])


def market_session_state(now: datetime | None = None) -> dict[str, object]:
    """Return the QuantNifty live-provider window in IST.

    Provider access is deliberately closed at 15:30 so the independent
    post-market research window can start at 15:30. Cash-session strategy
    entries are limited to 15:15-15:27 and positions are force-closed by 15:29.
    """
    current = (now or datetime.now(IST)).astimezone(IST)
    if current.weekday() >= 5:
        return {"open": False, "phase": "CLOSED", "reason": "weekend", "local_time": current.isoformat()}
    holiday = holiday_name(current.date())
    if holiday:
        return {"open": False, "phase": "CLOSED", "reason": "exchange_holiday", "holiday": holiday, "local_time": current.isoformat()}
    if current.time() < MARKET_OPEN:
        return {"open": False, "phase": "PRE_OPEN", "reason": "before_09:15", "local_time": current.isoformat()}
    if current.time() >= MARKET_CLOSE:
        return {"open": False, "phase": "CLOSED", "reason": "after_15:30", "local_time": current.isoformat()}
    return {"open": True, "phase": "LIVE", "reason": "quantnifty_nifty_provider_window", "local_time": current.isoformat(), "holiday_calendar": calendar_status(current.date())}


def is_live_market_session(now: datetime | None = None) -> bool:
    return bool(market_session_state(now)["open"])


def seconds_until_next_open(now: datetime | None = None) -> float:
    """Return seconds until the next trading-day 09:15 IST (skips NSE holidays)."""
    current = (now or datetime.now(IST)).astimezone(IST)
    if current.weekday() < 5 and current.time() < MARKET_OPEN and not holiday_name(current.date()):
        candidate = current.replace(hour=9, minute=15, second=0, microsecond=0)
    else:
        candidate = (current + timedelta(days=1)).replace(hour=9, minute=15, second=0, microsecond=0)
        while candidate.weekday() >= 5 or holiday_name(candidate.date()):
            candidate += timedelta(days=1)
    return max(1.0, (candidate - current).total_seconds())


def closed_payload(now: datetime | None = None) -> dict[str, object]:
    state = market_session_state(now)
    runtime = application_runtime_state(now)
    return {
        "data_integrity": "MARKET_CLOSED",
        "mode": "READ_ONLY",
        "provider": "INDstocks",
        "live_provider_connected": False,
        "application_runtime": runtime,
        "market_session": state,
        "message": "QuantNifty NIFTY live-provider session is closed. Live provider polling is stopped.",
        "timestamp": datetime.now(IST).isoformat(),
    }
