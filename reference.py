#!/usr/bin/env python3
"""Reference for the daily report (2026-12-01): the long test history that used to sit inside every message.
  python3 reference.py         print it
  python3 reference.py html    write docs/reference.html (the page the report footer links to)
Text only. No rule, number or threshold lives here."""
import html as _h, os, sys
REF = [
 ("Direction check", [
  "What it is: the 10-day average against the 30-day average, on finished daily closes. UP = the 10 is above the 30.",
  "It is a label for your own trades, not a rule and not a forecast.",
  "Tested 2013 to 2026: QQQ rose over the next 5 days 61% of the time after a DOWN day and 60% after an UP day.",
  "Moves are bigger in a down trend.",
  "NEW TREND marks the first finished close on the new side."]),
 ("EMA trend flag", [
  "A different rule from the direction check: the 10/30 EMA on the daily AND the 4-hour chart, held 3 days.",
  "Your Oct to Nov 2026 record: calls bought while this flag was down went 4 wins in 20.",
  "It says where the trend is now. In tests it did not forecast the next 60 sessions."]),
 ("AI bubble plan", [
  "A 4-step plan for a possible AI bubble: ride it, one warning sign, both signs, the drop.",
  "Each report shows the current phase, its rule, what to do, and the distance to the next phase.",
  "Phase 4 is the buy-back stage: all of its checks must be true at once. Until then the Phase 3 rules stand."]),
 ("Gaps", [
  "Tested 2016 to 2026: a premarket gap does not tell which way the day goes.",
  "1 to 2% gaps fill back to yesterday's close on about 45% of days. 4%+ gaps fill on only about 15%."]),
 ("Weekly trend (weekend report)", [
  "Where the trend is, not a forecast. The weekly cross is late: in Nov 2026 it came at the low.",
  "The daily cross is earlier and wrong more often."]),
]


def text(): return "\n\n".join(t.upper() + "\n" + "\n".join("· " + x for x in L) for t, L in REF)


def page():
    body = "".join(f"<h2>{_h.escape(t)}</h2><ul>" + "".join(f"<li>{_h.escape(x)}</li>" for x in L) + "</ul>" for t, L in REF)
    return ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Report reference</title>'
            '<style>body{font:16px/1.5 system-ui;max-width:640px;margin:0 auto;padding:16px;background:#0f1115;color:#e6e6e6}h1{font-size:22px}h2{font-size:17px;margin-top:24px}'
            'li{margin:6px 0}@media(prefers-color-scheme:light){body{background:#fff;color:#111}}</style>'
            f"<h1>Report reference</h1><p>Background and test history for the daily report. Not a signal.</p>{body}")


if __name__ == "__main__":
    if sys.argv[1:] == ["html"]:
        open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "reference.html"), "w").write(page()); print("wrote docs/reference.html")
    else: print(text())
