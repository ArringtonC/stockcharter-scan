#!/usr/bin/env python3
"""Refusals of the 1.1x paper tracks, by class and by rule (the owner, 2026-12-05: "classify every refusal and record all blockers").
A pure READER of the tracks' records, like v1x_account.py: no clock, no network, the same records give the same table.

What is counted as one refusal (each written once by the engine):
  refused at the trigger   the break came and a rule said no ("entry refused: ..."), once a track, stock and day
  plan rejected            the plan was not complete or had no source
  missed the window        the control's entry window (rules 1.0 only)
Counted apart, not as a refusal: "touched, not confirmed" (the day ended with a touch and no confirmed break).
Not counted again: the day's final REJECTED line (a copy of the refusal) and READY -> WAIT changes. Twins are left out.

For each day and over all days: refusals; in how many of them each CLASS and each RULE says no (a refusal with several blockers counts in
each); how often each rule is the first one the engine asks (today's reason text starts there); single blocker against several; and how often a rule could not be
judged ("not evaluated": no quote, no contract).
CONFIRMATION PARTS (owner, 2026-12-05: "which condition fails rather than one combined blocker"): for the days that ended "touched, not
confirmed", which part failed, alone and together: close (no 5-minute bar closed through the trigger), volume, vwap, first_bar (taken from
the bar that closed through the trigger with the fewest failed parts), still_through. A stock and day counts once for each track.
  python3 v1x_blockers.py [records file]      default: the tracks' own records file
  python3 v1x_blockers.py test"""
import collections, json, sys
CLASSES = ["hard operational", "hard portfolio risk", "configured capital limit", "strategy rule", "execution parameter"]


def refusals(records):
    out = []
    for r in records:
        e = r.get("event") or {}
        if r.get("kind") != "v1x" or "blockers" not in e or str(r.get("track", "")).endswith("-twin"): continue
        why = str(e.get("why", ""))
        kind = ("refused at the trigger" if why.startswith("entry refused") else "plan rejected" if e.get("frm") is None and e.get("to") == "REJECTED" else
                "missed the window" if e.get("to") == "MISSED" and e.get("first_blocker") == "ENTRY_WINDOW" else "touched, not confirmed" if e.get("to") == "EXPIRED" else None)
        if kind: out.append(dict(day=r.get("day") or e["t"][:10], track=r["track"], sym=r.get("sym"), kind=kind, blockers=e["blockers"], first=e.get("first_blocker")))
    return out


def table(rows):
    R = [x for x in rows if x["kind"] != "touched, not confirmed"]; C = collections.Counter
    said = lambda x: [b for b in x["blockers"] if b.get("evaluated", True)]
    return dict(refusals=len(R), by_kind=dict(C(x["kind"] for x in R)), by_track=dict(sorted(C(x["track"] for x in R).items())),
                by_class={c: sum(1 for x in R if any(b["class"] == c for b in said(x))) for c in CLASSES},
                by_rule=dict(C(b["rule"] for x in R for b in said(x)).most_common()), first=dict(C(x["first"] for x in R).most_common()),
                single=sum(1 for x in R if len(said(x)) == 1), several=sum(1 for x in R if len(said(x)) > 1), no_blocker_judged=sum(1 for x in R if not said(x)),
                classes_together=dict(C(" + ".join(sorted({b["class"] for b in said(x)})) for x in R if len({b["class"] for b in said(x)}) > 1).most_common()),
                not_evaluated=dict(C(b["rule"] for x in R for b in x["blockers"] if not b.get("evaluated", True)).most_common()),
                touched_not_confirmed=len(rows) - len(R))


def confirmation(records):
    """The days that ended with a touch and no confirmed break: which part failed. -> dict(days, alone_or_together, part, by_track, bars_through)"""
    D = [r for r in records if r.get("kind") == "v1x" and (r.get("event") or {}).get("to") == "EXPIRED" and "confirmation" in r["event"] and not str(r.get("track", "")).endswith("-twin")]
    C = collections.Counter; F = [tuple(r["event"]["confirmation"].get("day_failed") or ["not known"]) for r in D]; bars = [x for r in D for x in r["event"]["confirmation"].get("through", [])]
    return dict(days=len(D), alone_or_together=dict(C(" + ".join(f) for f in F).most_common()), part=dict(C(p for f in F for p in f).most_common()),
                by_track={t: dict(C(" + ".join(f) for r, f in zip(D, F) if r["track"] == t).most_common()) for t in sorted({r["track"] for r in D})},
                bars_through=dict(n=len(bars), failed=dict(C(p for x in bars for p in x["failed"]).most_common()), failed_together=dict(C(" + ".join(x["failed"]) or "none" for x in bars).most_common())))


def text(records):
    rows = refusals(records); L = []; c = confirmation(records)
    def block(name, t):
        L.append(f"{name}: {t['refusals']} refusals ({', '.join(f'{k} {v}' for k, v in t['by_kind'].items()) or 'none'}) · one blocker {t['single']} · several {t['several']} · touched, not confirmed {t['touched_not_confirmed']}")
        if not t["refusals"]: return
        L.append("  by class: " + " · ".join(f"{c} {n}" for c, n in t["by_class"].items()))
        L.append("  by rule (says no): " + " · ".join(f"{k} {v}" for k, v in t["by_rule"].items()))
        L.append("  first blocker (the first rule the engine asks): " + " · ".join(f"{k} {v}" for k, v in t["first"].items()))
        if t["classes_together"]: L.append("  classes together: " + " · ".join(f"{k}: {v}" for k, v in t["classes_together"].items()))
        if t["not_evaluated"]: L.append("  not evaluated: " + " · ".join(f"{k} {v}" for k, v in t["not_evaluated"].items()))
        L.append("  by track: " + " · ".join(f"{k} {v}" for k, v in t["by_track"].items()))
    block("ALL DAYS", table(rows))
    if c["days"]:
        L.append(f"CONFIRMATION PARTS: {c['days']} track-days ended touched, not confirmed · which part failed: " + " · ".join(f"{k} {v}" for k, v in c["alone_or_together"].items()))
        L.append("  any part: " + " · ".join(f"{k} {v}" for k, v in c["part"].items()))
        L += [f"  {t}: " + " · ".join(f"{k} {v}" for k, v in d.items()) for t, d in c["by_track"].items()]
        b = c["bars_through"]; L.append(f"  the {b['n']} bars that closed through the trigger on those days failed: " + (" · ".join(f"{k} {v}" for k, v in b["failed_together"].items()) or "none"))
    for d in sorted({x["day"] for x in rows}): block(d, table([x for x in rows if x["day"] == d]))
    return "\n".join(L)


def selftest():
    b = lambda rule, cls, ev=True: {"rule": rule, "class": cls, "detail": "x", "evaluated": ev}
    def rec(day, track, sym, why, B, frm="WAIT", to="WAIT"):
        said = [x for x in B if x["evaluated"]]
        return dict(kind="v1x", track=track, sym=sym, day=day, event=dict(t=day + "T10:00:00-06:00", frm=frm, to=to, why=why, blockers=B, first_blocker=said[0]["rule"] if said else None, blocker_classes=sorted({x["class"] for x in said})))
    gate, cost, risk, spread, noq = b("MARKET_GATE", "strategy rule"), b("COST_FAIL", "configured capital limit"), b("RISK_FAIL", "hard portfolio risk"), b("SPREAD_FAIL", "execution parameter"), b("NO_QUOTE", "hard operational")
    R = [rec("2026-12-07", "1.1x", "A", "entry refused: market BEARISH", [gate, cost, risk]), rec("2026-12-07", "1.1x", "A", "market BEARISH", [gate, cost, risk], to="REJECTED"),        # the day's final copy: not counted again
         rec("2026-12-07", "1.1x", "B", "entry refused: no eligible contract: SPREAD_FAIL", [spread]), rec("2026-12-07", "1.1x-twin", "T", "entry refused: x", [spread]),
         rec("2026-12-07", "1.1x", "B", "no eligible contract: SPREAD_FAIL", [spread], frm="READY"),                                                                                     # READY -> WAIT: not a refusal
         rec("2026-12-08", "1.1x-research", "C", "entry refused: no eligible contract: NO_QUOTE", [noq, b("SPREAD_FAIL", "execution parameter", False), b("COST_FAIL", "configured capital limit", False)]),
         rec("2026-12-08", "1.0-control", "D", "ran past the entry window before a bar closed inside it", [b("ENTRY_WINDOW", "execution parameter"), spread], to="MISSED"),
         rec("2026-12-08", "1.1x", "E", "no complete plan or no source", [b("PREP_MISSING", "hard operational")], frm=None, to="REJECTED"),
         rec("2026-12-08", "1.1x", "F", "no trigger today (price touched the level but the break was not confirmed)", [b("CONFIRMATION", "strategy rule")], to="EXPIRED"),
         dict(kind="v1x", track="1.1x", sym="G", day="2026-12-08", event=dict(t="x", frm="WATCH", to="EXPIRED", why="no trigger today")), dict(kind="market")]
    t = table(refusals(R))
    assert t["refusals"] == 5 and t["by_kind"] == {"refused at the trigger": 3, "missed the window": 1, "plan rejected": 1} and t["touched_not_confirmed"] == 1, t
    assert t["by_class"] == {"hard operational": 2, "hard portfolio risk": 1, "configured capital limit": 1, "strategy rule": 1, "execution parameter": 2}, t["by_class"]
    assert t["by_rule"]["SPREAD_FAIL"] == 2 and t["by_rule"]["COST_FAIL"] == 1 and t["first"] == {"MARKET_GATE": 1, "SPREAD_FAIL": 1, "NO_QUOTE": 1, "ENTRY_WINDOW": 1, "PREP_MISSING": 1}, t
    assert (t["single"], t["several"], t["no_blocker_judged"]) == (3, 2, 0) and t["not_evaluated"] == {"SPREAD_FAIL": 1, "COST_FAIL": 1} and t["classes_together"] == {"configured capital limit + hard portfolio risk + strategy rule": 1}, t
    assert table(refusals([x for x in R if x.get("day") == "2026-12-07"]))["refusals"] == 2 and text(R) == text(json.loads(json.dumps(R))) and text(R).splitlines()[0].startswith("ALL DAYS: 5 refusals")
    assert "2026-12-07: 2 refusals" in text(R) and "2026-12-08: 3 refusals" in text(R) and table(refusals([dict(kind="v1x", track="1.1x", sym="A", event=dict(t="t", why="entry refused: x"))]))["refusals"] == 0   # records from before this change hold no list
    # the confirmation parts of the days that ended touched, not confirmed
    def day(track, sym, failed, through=()):
        return dict(kind="v1x", track=track, sym=sym, day="2026-12-09", event=dict(t="2026-12-09T15:00:00-06:00", frm="WAIT", to="EXPIRED", why="no trigger today (price touched the level but the break was not confirmed)",
                    blockers=[dict(b("CONFIRMATION", "strategy rule"), failed=failed)], first_blocker="CONFIRMATION", confirmation=dict(day_failed=failed, through=[dict(failed=f) for f in through])))
    Q = [day("1.1x", "A", ["close"]), day("1.1x", "B", ["volume"], [["volume"], ["vwap", "volume"]]), day("1.1x", "C", ["vwap", "volume"], [["vwap", "volume"]]), day("1.1x", "D", ["first_bar"], [["first_bar"]]),
         day("1.0-control", "A", ["close"]), day("1.1x-twin", "T", ["close"]), R[8]]
    c = confirmation(Q)
    assert c["days"] == 5 and c["alone_or_together"] == {"close": 2, "volume": 1, "vwap + volume": 1, "first_bar": 1} and c["part"] == {"close": 2, "volume": 2, "vwap": 1, "first_bar": 1}, c
    assert c["by_track"] == {"1.0-control": {"close": 1}, "1.1x": {"close": 1, "volume": 1, "vwap + volume": 1, "first_bar": 1}} and c["bars_through"] == dict(n=4, failed={"volume": 3, "vwap": 2, "first_bar": 1}, failed_together={"volume": 1, "vwap + volume": 2, "first_bar": 1}), c
    assert "CONFIRMATION PARTS: 5 track-days" in text(Q) and "CONFIRMATION PARTS" not in text(R[:8]) and confirmation(R)["days"] == 0                 # records from before this change: no parts, no table
    print("v1x blockers ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]: selftest()
    else:
        if len(sys.argv) > 1: src = sys.argv[1]
        else: import ledger_v1 as V; src = V.V1X_DB
        print(text([json.loads(l) for l in open(src) if l.strip()]))
