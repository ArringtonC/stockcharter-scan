#!/usr/bin/env python3
"""Builds market_calendar.json (NYSE sessions, Central time) from the free library exchange_calendars.
Run it on a laptop, never on the server: the library pulls in pandas and the box has 1 GB. The Ledger reads only the
JSON file, through mkt_calendar.py (standard library).
  python3 -m venv venv && venv/bin/pip install exchange_calendars
  venv/bin/python tools/make_market_calendar.py [first] [last]      default 2016-01-01 2028-12-31
Run it again before the last date, or when the exchange adds a closure (the file then changes; commit it)."""
import datetime as dt, json, os, sys
import exchange_calendars as xc
FIRST, LAST = (sys.argv[1:3] + ["2016-01-01", "2028-12-31"][len(sys.argv[1:3]):])
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "market_calendar.json")
STD = ["08:30", "15:00"]                                   # the usual NYSE day in Central time

cal = xc.get_calendar("XNYS", start=FIRST, end=LAST)
sch = cal.schedule.loc[FIRST:LAST]
ct = lambda ts: ts.tz_convert("America/Chicago").strftime("%H:%M")
days, special = [], {}
for day, row in sch.iterrows():
    d = day.strftime("%Y-%m-%d"); oc = [ct(row["open"]), ct(row["close"])]; days.append(d)
    if oc != STD: special[d] = oc                          # half days (and any late open): only these carry their own times
json.dump(dict(source=f"exchange_calendars {xc.__version__} XNYS", generated=dt.date.today().isoformat(), tz="America/Chicago",
               first=FIRST, last=LAST, open=STD[0], close=STD[1], special=special, sessions=days), open(OUT, "w"), separators=(",", ":"))
print(f"{OUT}: {len(days)} sessions {days[0]}..{days[-1]}, {len(special)} with their own times (half days)")
