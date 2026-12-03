#!/usr/bin/env python3
"""Permanent, dated log of every Ledger signal, traded or not -> docs/signal-changes.jsonl. INFORMATION ONLY: it reads the scan history
this repo already keeps (each scan commits docs/data.json) and appends one line per CHANGE: a signal that comes on, one that goes off, each
change of the market state. It changes no rule and sends nothing. Run after every scan (run-scan.sh); it continues after the last scan it read.

  signal_log.py          append the scans not yet read; exit 1 and print "signal log FAILED: ..." on any error
  signal_log.py check    exit 1 if a scan or a signal line is in the log twice
  signal_log.py test     assert-based self-check, no data, no network"""
import collections, json, os, subprocess, sys
H = os.path.dirname(os.path.abspath(__file__)); LOG = os.path.join(H, "docs", "signal-changes.jsonl")
KINDS = ("F", "D", "C", "S", "forming", "ihs", "levels", "watch", "blocked", "today")   # lists of signals in a scan
KEEP = ("px", "dd", "up", "tgt", "why", "kind", "plain", "pattern", "close", "base_high", "rsi", "tf")


def state(d):
    """One scan -> {(kind, sym): small dict} plus market keys under kind 'market'. Pure."""
    s = {}
    for k in KINDS:
        for x in d.get(k) or []:
            if isinstance(x, dict) and (x.get("sym") or x.get("symbol")): s[(k, x.get("sym") or x.get("symbol"))] = {f: x[f] for f in KEEP if f in x}
    for r in d.get("direction") or []: s[("direction", r[0])] = {"down": bool(r[1])}
    m = {"regime": d.get("regime"), "phase": (d.get("bubble") or {}).get("phase"), "trend": (d.get("trend") or {}).get("state")}
    for k, v in m.items():
        if v is not None: s[("market", k)] = {"value": v}
    return s


def diff(prev, cur):
    """[(kind, sym, event, data)]: 'on' for a new key, 'off' for a key that left, 'change' for direction or market keys whose value changed. Pure."""
    out = [(k, s, "on", v) for (k, s), v in cur.items() if (k, s) not in prev]
    out += [(k, s, "off", {}) for (k, s) in prev if (k, s) not in cur]
    out += [(k, s, "change", v) for (k, s), v in cur.items() if k in ("direction", "market") and (k, s) in prev and prev[(k, s)] != v]
    return sorted(out, key=lambda e: (e[0], e[1], e[2]))


def as_of(log, when):
    """State from log lines with at < when -> {(kind, sym): data}. Pure."""
    s = {}
    for e in log:
        if e.get("at", "9") >= when or "kind" not in e: continue
        if e["event"] == "off": s.pop((e["kind"], e["sym"]), None)
        else: s[(e["kind"], e["sym"])] = e["data"]
    return s


def dupes(log):
    """Lines that are in the log twice: a scan commit, or the same (commit, kind, sym, event). Pure."""
    c = collections.Counter((e.get("commit"), e.get("kind"), e.get("sym"), e["event"]) for e in log); return [k for k, n in c.items() if n > 1]


def append(old, scans):
    """old = log lines; scans = an ITERABLE of (commit, at, data dict or None), oldest first. Returns the NEW lines. A scan already in the log
    adds nothing. Pure. Only one scan is held at a time (2026-12-03: holding all 540 at once took 760 MB and the 1 GB server killed the scan run)."""
    done = {e["commit"] for e in old if e["event"] == "scan"}; prev = as_of(old, "9"); new = []
    for h, at, d in scans:
        if h in done or d is None: continue                   # read before, or a broken scan file: the next scan is compared with the last good one
        cur, stamp = state(d), d.get("stamp"); d = None
        new += [dict(at=at, scan=stamp, commit=h, kind=k, sym=s, event=ev, data=v) for k, s, ev, v in diff(prev, cur)]
        new.append(dict(at=at, scan=stamp, event="scan", commit=h)); prev = cur; done.add(h)
    return new


def test():
    a = state({"F": [{"sym": "ZS", "px": 1, "x": 9}], "direction": [["QQQ", True, 3, "d", ""]], "regime": "NORMAL", "bubble": {"phase": 3}})
    assert a == {("F", "ZS"): {"px": 1}, ("direction", "QQQ"): {"down": True}, ("market", "regime"): {"value": "NORMAL"}, ("market", "phase"): {"value": 3}}
    d2 = {"D": [{"sym": "TSLA"}], "direction": [["QQQ", False, 1, "d", ""]], "regime": "NORMAL", "bubble": {"phase": 4}}; b = state(d2); e = diff(a, b)
    assert ("F", "ZS", "off", {}) in e and ("D", "TSLA", "on", {}) in e and ("direction", "QQQ", "change", {"down": False}) in e and ("market", "phase", "change", {"value": 4}) in e and len(e) == 4 and diff(b, b) == []
    d1 = {"F": [{"sym": "ZS", "px": 1}], "direction": [["QQQ", True]], "regime": "NORMAL", "bubble": {"phase": 3}}
    L = append([], iter([("c1", "2026-01-01T10", d1), ("c2", "2026-01-02T10", d2)]))
    assert as_of(L, "2026-01-02") == a and as_of(L, "2026-01-03") == b and as_of(L, "2025") == {} and sum(x["event"] == "scan" for x in L) == 2
    assert append(L, [("c1", "2026-01-01T10", d1), ("c2", "2026-01-02T10", d2)]) == [] and dupes(L) == []          # a second run adds nothing
    assert append(L, [("c3", "2026-01-03T10", None)]) == [] and len(append(L, [("c4", "2026-01-04T10", d2)])) == 1  # a broken scan is skipped; no change = the scan line only
    assert dupes(L + [L[-1]]) and dupes(L + [L[0]])
    print("signal_log ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]: test(); sys.exit()
    try:
        import resource; resource.setrlimit(resource.RLIMIT_AS, (400 << 20, 400 << 20))   # a memory mistake fails HERE (MemoryError, exit 1), not in the whole scan run
    except Exception: pass
    try:
        old = [json.loads(x) for x in open(LOG) if x.strip()] if os.path.exists(LOG) else []
        if sys.argv[1:] == ["check"]:
            d = dupes(old); print(f"signal log check: {len(old)} lines, {sum(e['event'] == 'scan' for e in old)} scans, {len(d)} duplicates"); sys.exit(1 if d else 0)
        git = lambda *a: subprocess.run(["git", "-C", H, *a], capture_output=True, text=True, check=True).stdout
        done = {e["commit"] for e in old if e["event"] == "scan"}; n = [0, 0]                 # scans read, unreadable

        def scans():                                                                           # a generator: one scan in memory at a time
            for line in git("log", "HEAD", "--reverse", "--format=%H %cI", "--", "docs/data.json").split("\n"):
                if not line or line.split()[0] in done: continue
                h, at = line.split(); n[0] += 1
                try: yield h, at, json.loads(git("show", f"{h}:docs/data.json"))
                except (ValueError, subprocess.CalledProcessError): n[1] += 1; yield h, at, None
        new = append(old, scans())
        if dupes(old + new): raise RuntimeError("duplicate lines would be written; nothing was written")
        with open(LOG, "a") as f: f.write("".join(json.dumps(e) + "\n" for e in new))
        print(f"signal log ok: +{len(new)} lines from {n[0]} new scans ({n[1]} unreadable) · {len(old) + len(new)} lines in all")
    except BaseException as e:
        if isinstance(e, SystemExit): raise
        print(f"signal log FAILED: {type(e).__name__}: {str(e)[:200]}"); sys.exit(1)
