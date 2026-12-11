"""NSE F&O trading holidays.

Source: NSE circular NSE/FAOP/71777 (12 Dec 2025, F&O trading holidays for
2026) and NSE/FAOP/72262 (12 Jan 2026, Maharashtra municipal elections). Only
weekday closures are listed; weekends are closed anyway.

The calendar is deliberately not extrapolated: years NSE has not published are
reported as ``covered=False`` so the UI can warn instead of guessing. Add new
or ad-hoc closures with ``QUANTNIFTY_EXTRA_HOLIDAYS`` (comma separated ISO
dates, e.g. ``2027-01-26,2027-03-22``) until this file is updated.
"""
from __future__ import annotations

import os
from datetime import date

NSE_FO_HOLIDAYS: dict[date, str] = {
    date(2026, 1, 15): "Municipal Corporation Elections (Maharashtra)",
    date(2026, 1, 26): "Republic Day",
    date(2026, 3, 3): "Holi",
    date(2026, 3, 26): "Shri Ram Navami",
    date(2026, 3, 31): "Shri Mahavir Jayanti",
    date(2026, 4, 3): "Good Friday",
    date(2026, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
    date(2026, 5, 1): "Maharashtra Day",
    date(2026, 5, 28): "Bakri Id",
    date(2026, 6, 26): "Muharram",
    date(2026, 9, 14): "Ganesh Chaturthi",
    date(2026, 10, 2): "Mahatma Gandhi Jayanti",
    date(2026, 10, 20): "Dussehra",
    date(2026, 11, 10): "Diwali-Balipratipada",
    date(2026, 11, 24): "Prakash Gurpurb Sri Guru Nanak Dev",
    date(2026, 12, 25): "Christmas",
}
COVERED_YEARS = frozenset({2026})


def _extra_holidays() -> dict[date, str]:
    out: dict[date, str] = {}
    for raw in os.getenv("QUANTNIFTY_EXTRA_HOLIDAYS", "").split(","):
        raw = raw.strip()
        if not raw:
            continue
        try:
            out[date.fromisoformat(raw)] = "Configured holiday (QUANTNIFTY_EXTRA_HOLIDAYS)"
        except ValueError:
            continue
    return out


def holiday_name(day: date) -> str | None:
    return _extra_holidays().get(day) or NSE_FO_HOLIDAYS.get(day)


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and holiday_name(day) is None


def calendar_status(day: date) -> dict[str, object]:
    covered = day.year in COVERED_YEARS
    return {"year": day.year, "covered": covered, "source": "NSE/FAOP/71777, NSE/FAOP/72262",
            "warning": None if covered else f"NSE holiday list for {day.year} is not loaded; add closures via QUANTNIFTY_EXTRA_HOLIDAYS"}
