#!/usr/bin/env python3
"""NYSE market calendar from market_calendar.json (built by tools/make_market_calendar.py). Standard library only:
the server has 1 GB and must not import pandas. Days are date objects or "YYYY-MM-DD"; times are Central.
  is_session(day)   close_ct(day)   open_ct(day)   next_session(day)   is_half_day(day)
A day outside the file raises CalendarError: the file must be rebuilt, never guessed.
Self-test: python3 mkt_calendar.py test"""
import datetime as dt, json, os, sys
from zoneinfo import ZoneInfo
FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "market_calendar.json"); CT = ZoneInfo("America/Chicago")
_c = None


class CalendarError(Exception): pass


def _cal():
    global _c
    if _c is None:
        try: j = json.load(open(FILE))
        except Exception as e: raise CalendarError(f"market calendar file missing or unreadable ({FILE}): {str(e)[:60]}. Run tools/make_market_calendar.py")
        _c = dict(j, days=set(j["sessions"]))
    return _c


def _d(day):
    d = day.isoformat()[:10] if hasattr(day, "isoformat") else str(day)[:10]; c = _cal()
    if not c["first"] <= d <= c["last"]:
        raise CalendarError(f"market calendar covers {c['first']} to {c['last']}; {d} is outside it. Run tools/make_market_calendar.py and commit the new file")
    return d


def is_session(day): return _d(day) in _cal()["days"]


def _at(day, k):
    d = _d(day); c = _cal()
    if d not in c["days"]: raise CalendarError(f"{d} is not a market session")
    t = c["special"].get(d, [c["open"], c["close"]])[k]
    return dt.datetime.fromisoformat(f"{d}T{t}").replace(tzinfo=CT)


def open_ct(day): return _at(day, 0)


def close_ct(day): return _at(day, 1)


def is_half_day(day): return is_session(day) and close_ct(day).strftime("%H:%M") < _cal()["close"]


def next_session(day):
    """The first session AFTER `day` (a date)."""
    d = dt.date.fromisoformat(_d(day))
    while True:
        d += dt.timedelta(days=1)
        if is_session(d): return d


if __name__ == "__main__" and sys.argv[1:2] == ["test"]:
    assert is_session("2026-12-03") and not is_session("2026-11-26") and not is_session("2026-12-05")          # Thanksgiving, a Saturday
    assert is_half_day("2026-11-27") and is_half_day("2026-12-24") and not is_half_day("2026-12-03") and not is_half_day("2026-11-26")
    assert close_ct("2026-11-27").strftime("%H:%M %Z") == "12:00 CST" and close_ct("2026-12-24").hour == 12
    assert close_ct("2026-07-02").strftime("%H:%M %Z") == "15:00 CDT" and open_ct(dt.date(2026, 12, 3)).isoformat() == "2026-12-03T08:30:00-06:00"
    assert next_session("2026-11-25") == dt.date(2026, 11, 27) and next_session("2026-12-24") == dt.date(2026, 12, 28)   # over the holiday, over Christmas + a weekend
    assert next_session(dt.date(2026, 12, 31)) == dt.date(2027, 1, 4)
    for bad in ("2029-01-02", "2015-12-31"):
        try: is_session(bad); raise SystemExit("a day outside the file must raise")
        except CalendarError as e: assert "make_market_calendar" in str(e)
    try: close_ct("2026-11-26"); raise SystemExit("a holiday has no close")
    except CalendarError: pass
    c = _cal(); print(f"calendar ok · {len(c['sessions'])} sessions {c['first']}..{c['last']} · {len(c['special'])} half days · {c['source']}")
