"""Gemensam bedömning av vilken amerikansk börssession som är avslutad.

USA-börsen stänger 16:00 New York-tid (13:00 på halvdagar). En dagsstapel med
dagens datum räknas som ofullständig (intradag) fram till 16:30 New York-tid,
så att ingen körning – oavsett när GitHub startar den – publicerar
intradagsdata.
"""
import datetime as dt
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

# Tidpunkt (New York) då dagens stapel räknas som avslutad.
COMPLETE_AFTER = dt.time(16, 30)

# NYSE-helgdagar (börsen stängd hela dagen).
NYSE_HOLIDAYS = {
    "2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27", "2024-06-19",
    "2024-07-04", "2024-09-02", "2024-11-28", "2024-12-25",
    "2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26",
    "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25",
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19",
    "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
    "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19",
    "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25",
}


def is_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d.isoformat() not in NYSE_HOLIDAYS


def today_bar_complete(now_ny: dt.datetime | None = None) -> bool:
    """Är dagens (New York-datum) dagsstapel avslutad?"""
    now_ny = now_ny or dt.datetime.now(NY)
    return now_ny.time() >= COMPLETE_AFTER


def last_allowed_date(now_ny: dt.datetime | None = None) -> dt.date:
    """Senaste datum som en dagsstapel får ha för att räknas som avslutad.

    Före 16:30 New York-tid är det gårdagens datum (New York), därefter dagens.
    """
    now_ny = now_ny or dt.datetime.now(NY)
    d = now_ny.date()
    if not today_bar_complete(now_ny):
        d -= dt.timedelta(days=1)
    return d


def last_completed_session(now_ny: dt.datetime | None = None) -> dt.date:
    """Senaste avslutade handelsdag på USA-börsen (kalenderbaserad uppskattning)."""
    d = last_allowed_date(now_ny)
    while not is_trading_day(d):
        d -= dt.timedelta(days=1)
    return d


def trading_days_between(start: dt.date, end: dt.date) -> int:
    """Antal handelsdagar efter start fram till och med end (0 om end <= start)."""
    n = 0
    d = start
    while d < end:
        d += dt.timedelta(days=1)
        if is_trading_day(d):
            n += 1
    return n
