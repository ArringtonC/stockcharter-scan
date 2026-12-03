#!/usr/bin/env python3
"""High-priority catalyst reminders -> Telegram + the Discord updates channel (delivery.alert). INFORMATION ONLY: a dated research check
from catalysts.json is sent once, on its day (or on the next run, up to 7 days late). It places no order and changes no rule.

  catalysts.py          send what is due and not yet sent; exit 1 if a send failed (it is tried again on the next run)
  catalysts.py test     assert-based self-check, sends nothing
LEDGER_ALERT_DRY=1 prints instead of sending and marks nothing as sent."""
import datetime as dt, json, os, sys
from zoneinfo import ZoneInfo
H = os.path.dirname(os.path.abspath(__file__)); SENT = os.environ.get("LEDGER_CATALYSTS_SENT", os.path.expanduser("~/.ledger-catalysts-sent.json"))
key = lambda c: f"{c['date']}|{c['text']}"


def due(items, today, sent, late=7):
    """Items dated today or up to `late` days back that were not sent. Pure."""
    lo = str(dt.date.fromisoformat(today) - dt.timedelta(days=late))
    return [c for c in items if lo <= c["date"] <= today and key(c) not in sent]


def test():
    it = [dict(date="2026-12-04", text="a"), dict(date="2026-12-09", text="b"), dict(date="2026-11-01", text="old")]
    assert due(it, "2026-12-03", set()) == [] and due(it, "2026-12-04", set()) == [it[0]] and due(it, "2026-12-10", set()) == it[:2]
    assert due(it, "2026-12-10", {key(it[0])}) == [it[1]] and due(it, "2026-12-12", set()) == [it[1]]      # sent once; over 7 days late is dropped
    for c in json.load(open(os.path.join(H, "catalysts.json"))): dt.date.fromisoformat(c["date"]); assert c["text"].strip()
    print("catalysts ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]: test(); sys.exit()
    try:
        import delivery
        items = json.load(open(os.path.join(H, "catalysts.json"))); sent = json.load(open(SENT)) if os.path.exists(SENT) else []
        today = str(dt.datetime.now(ZoneInfo("America/Chicago")).date()); dry = bool(os.environ.get("LEDGER_ALERT_DRY")); bad = 0
        for c in due(items, today, set(sent)):
            if delivery.alert(f"CATALYST CHECK · HIGH PRIORITY\n{c['date']}: {c['text']}\nResearch reminder only. Not a trade signal."):
                print("catalyst sent:" if not dry else "catalyst (dry, not marked):", c["date"], c["text"][:70])
                if not dry: sent.append(key(c)); json.dump(sent, open(SENT + ".tmp", "w")); os.replace(SENT + ".tmp", SENT)   # saved after each send: a crash cannot cause a repeat
            else: bad += 1; print("catalyst NOT sent, will retry:", c["date"])
        sys.exit(1 if bad else 0)
    except Exception as e:
        print(f"catalysts FAILED: {type(e).__name__}: {str(e)[:200]}"); sys.exit(1)
