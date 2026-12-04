#!/usr/bin/env python3
"""REPLAY PROOF. Runs the scans this repo already committed (git history of docs/data.json and docs/f_full.json)
through the new Setup F alert memory (f_signals.track) and prints every signal that starts, its kind and its card
decision, beside what the OLD memory (the symbol for 30 days) did. It sends nothing: no sender is called, and the
memory, record, settings and id files it writes are in a temp folder. Settings = the defaults.
  python3 tools/replay_setup_f.py [first] [last]        default 2026-10-19 2026-12-03
Before 2026-12-02 the scan read LIVE bars in market hours; those scans are skipped for the new memory (a run is
made of finished closes) but still feed the old-memory column, because the old code did send from them.
A scan whose own date is not the Central date came from the GitHub backup runner (UTC clock); it is replayed and marked."""
import datetime as dt, json, os, subprocess, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
import f_signals as FS, mkt_calendar as MC
FIRST, LAST = (sys.argv[1:3] + ["2026-10-19", "2026-12-03"][len(sys.argv[1:3]):])
T = tempfile.mkdtemp(); FS.LOG, FS.PROOF, FS.CFG, FS.MEM = (os.path.join(T, x) for x in ("signals.jsonl", "proof.json", "no-settings.json", "sent.json"))
git = lambda *a: subprocess.run(("git", "-C", ROOT) + a, capture_output=True, text=True, check=True).stdout
M15 = dt.timedelta(minutes=15)


def versions(path):
    """Every committed version of one docs file, oldest first."""
    for h in git("log", "--reverse", "--format=%H", "--", path).split():
        try: yield h, json.loads(git("show", f"{h}:{path}"))
        except Exception: continue


def bar_of(t):
    """The last session whose close, plus the scan's own 15 minutes, is at or before t."""
    d = t.date()
    while not (MC.is_session(d) and t >= MC.close_ct(d) + M15): d -= dt.timedelta(days=1)
    return d.isoformat()


ev = []                                                             # (time, list, date, rows, live?)
for h, d in versions("docs/data.json"):
    if not FIRST <= d.get("date", "") <= LAST or "stamp" not in d: continue
    t = dt.datetime.strptime(d["stamp"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=dt.timezone.utc).astimezone(FS.CT)
    live = d["date"] < "2026-12-02" and MC.is_session(t.date()) and MC.open_ct(t.date()) <= t < MC.close_ct(t.date()) + M15
    ev.append((t, "66", d["date"], d.get("F", []), live))
for h, f in versions("docs/f_full.json"):
    if FIRST <= f.get("date", "") <= LAST: ev.append((dt.datetime.fromisoformat(f["generated"]).astimezone(FS.CT), "sp500", f["date"], f.get("F", []), False))
ev.sort(key=lambda e: e[0])

try: old = {k: v for k, v in json.loads(git("show", f"{git('log', '--reverse', '--format=%H', '--since', FIRST, '--', 'docs/.sent-trades.json').split()[0]}~1:docs/.sent-trades.json"))["F"].items()}
except Exception: old = {}
old_cards, n, skipped, was = {}, {"66": 0, "sp500": 0}, 0, {"66": None, "sp500": None}
print(f"REPLAY {FIRST} .. {LAST} · settings: {FS.cfg()} · nothing is sent\n")
print(f"{'detected (CT)':17} {'list':6} {'stock':6} {'event':12} {'close':11} card decision")
for t, lst, day, F, live in ev:
    if lst == "66" and t.weekday() < 5:                             # the old memory: the symbol, 30 days, marked at any weekday scan
        for r in F:
            if r["sym"] not in old or (dt.date.fromisoformat(day) - dt.date.fromisoformat(old[r["sym"]])).days > 30: old[r["sym"]] = day; old_cards.setdefault(r["sym"], []).append(day)
    if live: skipped += 1; continue
    n[lst] += 1; bar = bar_of(t) if lst == "66" else day; seen = len(FS.rows())
    need = FS.track(lst, F, bar, hold="weekend" if t.weekday() >= 5 else None, now=t)
    syms = FS._mem(FS.MEM)["runs"][lst]["syms"]; now_on = {s for s, x in syms.items() if not x.get("end")}
    if was[lst] is None: print(f"{t:%Y-%m-%d %H:%M}  {lst:6} {'':6} {'CARRIED IN':12} {bar:11} already on the list at the first scan: {', '.join(sorted(now_on)) or 'none'}")
    else:
        for s in sorted(was[lst] - now_on): print(f"{t:%Y-%m-%d %H:%M}  {lst:6} {s:6} {'run ended':12} {bar:11}")
    was[lst] = now_on
    for r in FS.rows()[seen:]:
        a = r["alert"]; card = [x for x in need if x["sym"] == r["symbol"]]
        what = (f"CARD · {'RE-QUALIFIED, last signal ended ' + r['last_run_ended'] if r['kind'] == 'REQUALIFIED' else 'NEW'} · buy from {r['entry_earliest'][:16]}" if card
                else f"card waits for Monday ({a['reason']})" if a["reason"] == "weekend" else f"NO CARD · {a['reason']}")
        print(f"{t:%Y-%m-%d %H:%M}  {lst:6} {r['symbol']:6} {r['kind']:12} {r['bar']:11} {what}" + (" · [GitHub backup run, UTC clock]" if lst == "66" and day != str(t.date()) else ""))
    if need: FS.sent(lst, {r["sym"]: None for r in need}, now=t)    # the replay takes every send as accepted; no sender exists here

R = FS.rows(); k = lambda lst, kind: sum(1 for r in R if r["list"] == lst and r["kind"] == kind)
print(f"\nscans replayed: 66-name list {n['66']} (+{skipped} live market-hours scans before 2026-12-02 skipped) · full S&P 500 list {n['sp500']}")
for lst in ("66", "sp500"):
    print(f"{lst:6} signals that started: {sum(1 for r in R if r['list'] == lst)} · NEW {k(lst, 'NEW')} · REQUALIFIED {k(lst, 'REQUALIFIED')} · FLICKER {k(lst, 'FLICKER')}"
          f" · cards {sum(1 for r in R if r['list'] == lst and r['alert']['decision'] == 'sent')}")
print(f"old memory (the symbol for 30 days), cards it sent in the window: {', '.join(f'{s} {d}' for s, ds in sorted(old_cards.items()) for d in ds) or 'none'}")
zs = [r for r in R if r["symbol"] == "ZS" and r["list"] == "66"]
print("\nZS on the 66-name list:")
for r in zs: print(f"  close {r['bar']} · {r['kind']} · last run ended {r['last_run_ended']} · alert: {r['alert']['decision']}" + (f" ({r['alert']['reason']})" if r['alert']['reason'] else "") + f" · detected {r['detected_at'][:16]}")
z = next((r for r in zs if r["bar"] == "2026-11-25"), None)
assert z, "no ZS run start at the 2026-11-25 close in the replay"
want = "sent" if z["kind"] in ("NEW", "REQUALIFIED") else "not sent"
assert z["alert"]["decision"] == want and ("2026-11-25" not in old_cards.get("ZS", [])), z
print(f"CHECK ok · ZS 2026-11-25: old code = no card, no record (its memory held ZS since {([d for d in old_cards.get('ZS', []) if d < '2026-11-25'] or [old.get('ZS')])[-1]}, under 30 days) · "
      f"new code = {z['kind']}: " + ("a card, and a row in the record" if want == "sent" else f"no card by design ({z['alert']['reason']}), and a row in the record"))
