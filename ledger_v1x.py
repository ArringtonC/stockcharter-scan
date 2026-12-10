#!/usr/bin/env python3
"""Version 1 lifecycle engine (experimental paper tracks "v1x"). PAPER ONLY. It sends no message and places no order.
The control (ledger_v1.py, rules v1.0) is not changed by this file. The engine can run the control's rules too, so every track is
described in the same words:

  WATCH   a plan exists for the day (complete, with a source)
  WAIT    price is near the trigger, but something else is not in place yet (contract, quote, market state)
  READY   price is near the trigger and everything except the trigger is in place; the contract was chosen and quoted BEFORE the trigger
  NOW     the entry condition is met -> paper fill at the ask
  ACTIVE  the paper position is open and watched every step
  EXIT    closed, with a reason and a result

A day that does not end in EXIT ends in exactly one of:
  MISSED    an EXECUTION failure: the entry could not be made in time (gap past the window, ran past it, stale price or quote data)
  REJECTED  a DELIBERATE decision: the trigger came but a rule said no (market state, contract cost, spread, earnings, risk)
  EXPIRED   no trigger that day: nothing to take

Every paper entry also gets a TWIN: a random stock from a fixed list, same side, same minute, same contract rules, same exits.
The twin is the control that tells an edge from luck. It is recorded under "<track>-twin".

Pure functions (no network, no clock): the live loop or a replay passes in bars, the market state and quotes through `io`.
Self-test: python3 ledger_v1x.py test"""
import datetime as dt, random, sys, time

WATCH, WAIT, READY, NOW, ACTIVE, EXIT, MISSED, REJECTED, EXPIRED = "WATCH", "WAIT", "READY", "NOW", "ACTIVE", "EXIT", "MISSED", "REJECTED", "EXPIRED"
FINAL = (EXIT, MISSED, REJECTED, EXPIRED); FEE = 0.66
M = lambda n: dt.timedelta(minutes=n)


class Late(Exception):
    """The pass is over its time budget: no new data request is made."""

# The control's rules, in engine terms (ledger_v1.py v1.0). An experimental track is a copy of this dict with named changes.
CONTROL = dict(name="1.0-control", bar=5, first_check=(8, 35), last_entry=(15, 0), vol_x=1.2, window_atr=0.25, missed_final=True, skip_first_bar=False,
               wait_atr=2.0, ready_atr=0.5, dte=(3, 9), strike_at="spot", max_cost=400.0, max_loss=200.0, max_loss_pct=0.02, max_spread=0.10,
               quote_max_age=300, take=1.5, cut=0.5, open_check=False)

# Experimental track 1.1x, from the independent review of 2026-12-03 (thesis/secondlook/v1). Each line is one named change:
#   strike_at       the contract is chosen at the trigger price, so it is known and quoted before the trigger
#   ready_atr       READY as soon as price is near the trigger and everything else is in place
#   open_check      once, at the first check of the day: does a contract fit the limits at today's price? A LABEL only. It never ends a
#                   plan: a plan refused at the open can still be taken later (29 of 68 such plan-days had a fitting contract later)
#   skip_first_bar  the 08:30 bar cannot confirm (it has no volume test and its breaks were the worst); a gap open waits for a later bar
#   window_atr None the distance past the trigger is RECORDED as a tag, not used as a gate (every distance band tested equal to chance,
#                   and the 0.25 ATR window is smaller than one normal bar)
# The dollar limits, the market gate, the contract rules and the exits are the control's. What the evidence expects from this track:
# trades, at about the cost of trading (-7% of premium each). It exists to prove the engine and to collect a forward record.
X11 = dict(CONTROL, name="1.1x", strike_at="trigger", ready_atr=2.0, open_check=True, skip_first_bar=True, window_atr=None, missed_final=False)
# RESEARCH ONLY: the same track with no dollar limit on the contract. It shows what the $400 / $200 limits keep out. Never a trading rule.
X11R = dict(X11, name="1.1x-research", max_cost=None, max_loss=None)
# The same track with the market gate as a TAG, not a filter (owner, 2026-12-04). On 23,803 breaks the entries the gate blocked did no
# worse than the ones it allowed (research repo, thesis/firstwin/engine): the gate only lowers the count. Every other rule is 1.1x's.
# An entry the gate would have refused is taken and marked market_against=True, so 1.1x (gate refuses) and this track (gate tags) can be
# compared trade by trade on paper. The original stays as it is.
X11T = dict(X11, name="1.1x-gate-tag", market_gate="tag")
BANDS = ((0.25, "0-0.25"), (1.0, "0.25-1"), (2.0, "1-2"), (4.0, "2-4"), (1e9, "over 4"))
band = lambda d: next(lab for hi, lab in BANDS if d <= hi)
iso = lambda t: t.isoformat(timespec="seconds")


# RECORDS ONLY (owner, 2026-12-05: "classify every refusal and record all blockers; no behavior change"). The class of each rule, as the
# Decision Standard has it (research repo, thesis/proof/standard/rules.json). Nothing below decides: step() still acts on the first reason alone.
RULES = dict(PREP_MISSING=("hard operational", "a plan must be complete"), NO_SOURCE=("hard operational", "a plan must have a source"),
             DATA_STALE=("hard operational", "price data must be current"), NO_QUOTE=("hard operational", "the option quote must be two-sided"),
             QUOTE_STALE=("hard operational", "the option quote must be at most quote_max_age seconds old"),
             COST_FAIL=("configured capital limit", "one contract costs at most max_cost"), RISK_FAIL=("hard portfolio risk", "planned loss at most max_loss and max_loss_pct of the account"),
             SPREAD_FAIL=("execution parameter", "option spread at most max_spread of the mid price"), ENTRY_WINDOW=("execution parameter", "entry window: trigger to trigger + window_atr"),
             MARKET_GATE=("strategy rule", "market direction gate"), EARNINGS_FAIL=("strategy rule", "no earnings before the option expires"), DTE_FAIL=("strategy rule", "expiry inside the day range"),
             NONE_LISTED=("strategy rule", "expiry inside the day range: no contract is listed there"), CONFIRMATION=("strategy rule", "a 5-minute close through the trigger, right side of VWAP, volume vol_x times the average, not the first bar"))


def blk(rule, detail, evaluated=True): return {"rule": rule, "class": RULES[rule][0], "detail": detail if evaluated else "not evaluated: " + detail, "evaluated": evaluated}


def block_list(market, hard, c, seen, now, data_age, R, equity):
    """EVERY rule that says no at this look, in the order the engine itself asks them (so the first one is today's reason text). A rule that
    could not be judged (no quote, no contract) is listed as not evaluated, with the reason; it is never guessed. Uses only what the look has."""
    B = []; name = lambda o: f"{o['exp']} {o['k']:g}{o.get('right', '')}"; quoted = [o for o in seen if o.get("ask") and o.get("bid")]
    def say(code, o):
        if code == "SPREAD_FAIL": return f"{name(o)}: spread {200 * (o['ask'] - o['bid']) / (o['ask'] + o['bid']):.1f}% over {100 * R['max_spread']:g}%"
        if code == "COST_FAIL": return f"{name(o)}: ${o['ask'] * 100:,.0f} over ${R['max_cost']:,.0f}"
        if code == "RISK_FAIL": return f"{name(o)}: planned loss ${o['ask'] * 100 * (1 - R['cut']):,.0f} over ${min(R['max_loss'], R['max_loss_pct'] * equity):,.0f}"
        return name(o) + {"NO_QUOTE": ": no two-sided quote", "EARNINGS_FAIL": ": earnings on or before the expiry", "DTE_FAIL": f": outside {R['dte'][0]} to {R['dte'][1]} days"}[code]
    if hard: B.append(blk("MARKET_GATE", f"market {market} is against this side"))
    if not seen:
        B.append(blk("NONE_LISTED", f"no contract with {R['dte'][0]} to {R['dte'][1]} days is listed near the price")); B += [blk(r, "no contract to judge", False) for r in ("EARNINGS_FAIL", "NO_QUOTE", "QUOTE_STALE", "SPREAD_FAIL", "COST_FAIL", "RISK_FAIL")]
    elif not c:
        for code in ("DTE_FAIL", "EARNINGS_FAIL", "NO_QUOTE", "SPREAD_FAIL", "COST_FAIL", "RISK_FAIL"):
            hit = [o for o in seen if code in o["codes"]]
            if hit: B.append(blk(code, "; ".join(say(code, o) for o in hit)))
        if not quoted: B += [blk(r, "no two-sided quote for any contract looked at", False) for r in ("QUOTE_STALE", "SPREAD_FAIL", "COST_FAIL", "RISK_FAIL")]
    old = [o for o in ([c] if c else quoted) if o.get("t") and (now - o["t"]).total_seconds() > R["quote_max_age"]]
    if old and (c or len(old) == len(quoted)): B.append(blk("QUOTE_STALE", "; ".join(f"{name(o)}: quote {round((now - o['t']).total_seconds())} s old, limit {R['quote_max_age']} s" for o in old)))
    if data_age > 600: B.append(blk("DATA_STALE", f"the newest stock bar is {round(data_age)} s old, limit 600 s"))
    return B


def blockers(B):
    """The three record fields for a list from block_list: all blockers, the first one that was judged, the classes of those that were judged."""
    said = [b for b in B if b["evaluated"]]
    return dict(blockers=B, first_blocker=said[0]["rule"] if said else None, blocker_classes=sorted({b["class"] for b in said}))


def safe_blockers(*a, first=()):
    """block_list for a record. A fault here is written down and never raised: recording must not change what the engine does."""
    try: return blockers(list(first) + block_list(*a))
    except Exception as ex: return dict(blockers_error=str(ex)[:80])


def price_kind(src):
    """The kind of an option price, from the name its data function gives its source (owner, 2026-12-05: indicative prices, modelled prices
    and official exchange quotes are labelled apart). indicative · print (a trade print, as in the replay) · modelled · official (reserved: no
    data function of the Ledger names such a source today) · unnamed (the data function named no source: nothing is guessed)."""
    s = str(src or "").lower()
    return "indicative" if "indicative" in s else "print" if "print" in s else "modelled" if "model" in s else "official" if ("official" in s or "opra" in s) else "unnamed"


def agg(b1, n):
    """Bars -> n-minute bars on clock buckets (bars that are already n minutes long come back unchanged)."""
    out = {}
    for t, o, h, l, c, v in b1:
        k = t.replace(minute=t.minute - t.minute % n, second=0, microsecond=0)
        if k not in out: out[k] = [k, o, h, l, c, v]
        else: x = out[k]; x[2] = max(x[2], h); x[3] = min(x[3], l); x[4] = c; x[5] += v
    return [tuple(out[k]) for k in sorted(out)]


def vwap(bs):
    pv = v = 0.0; out = []
    for b in bs: tp = (b[2] + b[3] + b[4]) / 3; pv += tp * (b[5] or 1); v += b[5] or 1; out.append(pv / v)
    return out


def confirm(bs, m, now, R):
    """The confirmation rule on closed bars of R['bar'] minutes. -> (code, index of the confirming bar)
    WAITING: no confirmed break (or price is back through the level) · INSIDE: confirmed and the last close can be taken · PAST: beyond the window."""
    sg = 1 if m["direction"] == "CALLS" else -1; vw = vwap(bs); w = R["bar"]
    edge = None if R["window_atr"] is None else m["chase"] if R["window_atr"] == 0.25 and m.get("chase") is not None else m["trigger"] + sg * R["window_atr"] * m["atr"]
    closed = [i for i, b in enumerate(bs) if b[0] + M(w) <= now]; hit = None
    for i in closed:
        b = bs[i]; prev = [x[5] for x in bs[max(0, i - 20):i]]; avg = sum(prev) / len(prev) if prev else 0
        if R["skip_first_bar"] and (b[0].hour, b[0].minute) == (8, 30): continue
        if sg * (b[4] - m["trigger"]) > 0 and sg * (b[4] - vw[i]) > 0 and (avg == 0 or b[5] >= R["vol_x"] * avg): hit = i; break
    if hit is None: return "WAITING", None
    last = bs[closed[-1]][4]
    if edge is not None and sg * (last - edge) > 0: return "PAST", hit
    if sg * (last - m["trigger"]) <= 0: return "WAITING", hit
    return "INSIDE", hit


def confirm_parts(bs, m, now, R):
    """RECORDS ONLY (owner, 2026-12-05: "record the individual components of entry confirmation separately: candle close, volume, VWAP and
    first-bar restrictions"). The parts of the rule in confirm(), for every closed bar, each judged on its own with its values. confirm()
    is not changed and still decides; a bar confirms there exactly when no part here has failed.
      close      the bar closed through the trigger
      vwap       the close is on the right side of the day's VWAP at that bar
      volume     the bar's volume is at least R['vol_x'] times the average of the (up to 20) bars before it; with no bar before it the engine
                 lets it pass: "not evaluated"
      first_bar  the 08:30 bar cannot confirm (only where the rule set has that restriction; else "not evaluated")
    Each part: "passed", "failed" or "not evaluated: <reason>"."""
    sg = 1 if m["direction"] == "CALLS" else -1; vw = vwap(bs); out = []
    for i, b in enumerate(bs):
        if b[0] + M(R["bar"]) > now: continue
        prev = [x[5] for x in bs[max(0, i - 20):i]]; avg = sum(prev) / len(prev) if prev else 0; yn = lambda x: "passed" if x else "failed"
        P = dict(close=yn(sg * (b[4] - m["trigger"]) > 0), vwap=yn(sg * (b[4] - vw[i]) > 0),
                 volume=yn(b[5] >= R["vol_x"] * avg) if avg else "not evaluated: no earlier bar to compare with (the engine lets it pass)",
                 first_bar=yn((b[0].hour, b[0].minute) != (8, 30)) if R["skip_first_bar"] else "not evaluated: this rule set has no first-bar restriction")
        out.append(dict(t=b[0].isoformat(timespec="minutes"), close=round(b[4], 4), trigger=m["trigger"], vwap=round(vw[i], 4), volume=b[5], reference=round(avg, 1), factor=R["vol_x"],
                        parts=P, failed=[k for k in ("close", "vwap", "volume", "first_bar") if P[k] == "failed"]))
    return out


def confirm_note(tr, bs, m, now, R, code, hit):
    """RECORDS ONLY. Called at every look where step() judges the confirmation, with confirm()'s own answer (code, hit). It keeps a tally of
    the day in tr['confirm'] (each closed bar once) and returns what this look saw. It decides nothing; a fault is written down, never raised.
      tr['confirm']: bars (closed bars judged) · close_failed (bars that did not close through the trigger) · nearest (the best of those:
        its close and how far it was short) · through_n and failed_together (the bars that DID close through the trigger, and how many of
        them failed which parts) · through (3 of them at most, with all parts and values; the best one is always among them) · best (the
        time of the one with the fewest failed parts) · trigger, factor (the same for every bar, so written once) ·
        confirmed (the first bar with no failed part; after it the tally of bars that closed through stops: the question is answered) ·
        now (this look: result, still_through, window). Kept small on purpose: it sits in the state file.
      still_through  after a bar confirmed, the newest closed bar must still close through the trigger (else the engine waits)
      window         the control's entry window (rule sets without a window: "not evaluated")"""
    try:
        sg = 1 if m["direction"] == "CALLS" else -1; C = tr.setdefault("confirm", dict(trigger=m["trigger"], factor=R["vol_x"], bars=0, close_failed=0, nearest=None, through_n=0, failed_together={}, through=[], best=None, confirmed=None, last=None)); rows = confirm_parts(bs, m, now, R)
        for x in rows:
            if C["last"] and x["t"] <= C["last"]: continue
            C["bars"] += 1; C["last"] = x["t"]
            if x["parts"]["close"] == "passed":
                if C["confirmed"]: continue
                C["through_n"] += 1; k = " + ".join(x["failed"]) or "none"; C["failed_together"][k] = C["failed_together"].get(k, 0) + 1
                row = {k: v for k, v in x.items() if k not in ("trigger", "factor")}; old = next((y for y in C["through"] if y["t"] == C["best"]), None)
                if old is None or len(x["failed"]) < len(old["failed"]):       # a better bar: it is kept, in the last place when the list is full
                    C["best"] = x["t"]; C["through"] = C["through"][:2] + [row]
                elif len(C["through"]) < 3: C["through"].append(row)
                if not x["failed"]: C["confirmed"] = x["t"]
            else:
                C["close_failed"] += 1; short = round(sg * (m["trigger"] - x["close"]), 4)
                if C["nearest"] is None or short < C["nearest"]["short_by"]: C["nearest"] = dict(t=x["t"], close=x["close"], short_by=short)
        none = "not evaluated: no bar has confirmed yet"
        C["now"] = dict(t=iso(now), result=code, still_through=none if hit is None else "failed" if sg * (rows[-1]["close"] - m["trigger"]) <= 0 else "passed",
                        window="not evaluated: this rule set has no entry window" if R["window_atr"] is None else none if hit is None else "failed" if code == "PAST" else "passed")
        return dict(C["now"], bar=None if hit is None else next((x for x in rows if x["t"] == bs[hit][0].isoformat(timespec="minutes")), None))
    except Exception as ex: return dict(confirm_error=str(ex)[:80])


def confirm_day(C):
    """RECORDS ONLY. Which part kept a day from a confirmed entry, from the day's tally: -> (parts of the best bar, the parts that failed).
    No bar closed through the trigger -> ["close"]. Else the bar that closed through with the fewest failed parts (the first such) says which
    of volume, vwap, first_bar failed. A bar that did confirm while the engine was not looking, with the price back through the level at every
    later look -> ["still_through"]."""
    if not C: n = "not evaluated: the confirmation was never judged at a look"; return dict(close=n, vwap=n, volume=n, first_bar=n, still_through=n), []
    if not C["best"]: n = "not evaluated: no 5-minute bar closed through the trigger"; return dict(close="failed", vwap=n, volume=n, first_bar=n, still_through=n), ["close"]
    best = next(x for x in C["through"] if x["t"] == C["best"]); st = (C.get("now") or {}).get("still_through", "not evaluated: no look")
    return dict(best["parts"], still_through=st, bar=best["t"]), (best["failed"] or (["still_through"] if st == "failed" else []))


def contract_codes(o, earn, today, equity, R):
    """The hard contract rules that fail for one quoted contract o = dict(exp, k, bid, ask)."""
    codes = []; dte = (dt.date.fromisoformat(o["exp"]) - today).days
    if not R["dte"][0] <= dte <= R["dte"][1]: codes.append("DTE_FAIL")
    if earn and earn <= o["exp"]: codes.append("EARNINGS_FAIL")
    if not o.get("ask") or not o.get("bid"): return codes + ["NO_QUOTE"]
    mid = (o["bid"] + o["ask"]) / 2
    if (o["ask"] - o["bid"]) / mid > R["max_spread"]: codes.append("SPREAD_FAIL")
    if R["max_cost"] is not None and o["ask"] * 100 > R["max_cost"]: codes.append("COST_FAIL")
    if R["max_loss"] is not None and o["ask"] * 100 * (1 - R["cut"]) > min(R["max_loss"], R["max_loss_pct"] * equity): codes.append("RISK_FAIL")
    return codes


def preselect(m, chain, quote, earn, today, equity, R, spot):
    """Choose the contract BEFORE the trigger. chain = [(expiry, strike)] listed for the right side; quote(exp, k) -> (bid, ask, time) or None.
    Order as in the control: earliest expiry first; at the money, then one strike in the money. The strike is taken at the trigger price
    (R['strike_at'] == 'trigger') or at the stock price. -> (contract or None, [every candidate looked at, with its codes])"""
    right = "C" if m["direction"] == "CALLS" else "P"; ref = m["trigger"] if R["strike_at"] == "trigger" else spot; seen = []
    for e in sorted({e for e, _ in chain}):
        dte = (dt.date.fromisoformat(e) - today).days
        if not R["dte"][0] <= dte <= R["dte"][1]: continue
        ks = sorted({k for x, k in chain if x == e}); atm = min(ks, key=lambda k: abs(k - ref)); i = ks.index(atm)
        itm = ks[i - 1] if right == "C" and i > 0 else ks[i + 1] if right == "P" and i + 1 < len(ks) else None
        for k in [atm] + ([itm] if itm is not None else []):
            q = quote(e, k); o = dict(exp=e, k=k, right=right, bid=q[0] if q else None, ask=q[1] if q else None, t=q[2] if q else None)
            o["quote_source"] = q[3] if q and len(q) > 3 else None; o["quote_label"] = price_kind(o["quote_source"]) if q and (q[0] or q[1]) else "missing"
            o["codes"] = contract_codes(o, earn, today, equity, R); seen.append(o)
            if not o["codes"]: return o, seen
            if set(o["codes"]) <= {"COST_FAIL", "RISK_FAIL"}: return None, seen       # too dear: the in-the-money strike and every later expiry cost more
    return None, seen


def blocked(market, direction):
    return market == "CHOPPY" or (market == "BEARISH" and direction == "CALLS") or (market == "BULLISH" and direction == "PUTS")


def new_track(sym, plan, R, now):
    ok = bool(plan.get("complete") and plan.get("source"))
    tr = dict(sym=sym, rules=R["name"], state=WATCH if ok else REJECTED, plan=plan["m15"] if ok else None, source=(plan.get("source") or {}).get("type"),
              events=[], pos=None, contract=None, times={})
    ev(tr, None, tr["state"], now, "plan ready" if ok else "no complete plan or no source",
       **({} if ok else blockers(([] if plan.get("complete") else [blk("PREP_MISSING", "the plan is not complete")]) + ([] if plan.get("source") else [blk("NO_SOURCE", "the plan has no source")]))))
    return tr


def ev(tr, a, b, now, why, **data):
    tr["events"].append(dict(t=iso(now), frm=a, to=b, why=why, **data)); tr["state"] = b


def fresh(c, now, R): return bool(c and c.get("t") and (now - c["t"]).total_seconds() <= R["quote_max_age"])


def step(tr, now, b1, market, chain, quote, earn, equity, R):
    """One pass for one stock. b1 = today's bars up to now (bar start times; 1-minute bars, or 5-minute bars while the stock is only watched).
    Mutates and returns tr."""
    if tr["state"] in FINAL or not b1: return tr
    if tr["state"] == ACTIVE: return manage(tr, now, b1, quote, R)
    m = tr["plan"]; sg = 1 if m["direction"] == "CALLS" else -1; last = round(b1[-1][4], 4); st = tr["state"]; T = tr["times"]
    data_age = (now - b1[-1][0]).total_seconds()                             # age of the newest bar's START: a forming 5-minute bar is at most 5 minutes old
    dist = sg * (m["trigger"] - last) / m["atr"]                              # ATRs still to go; negative = beyond the trigger
    ext = lambda b: b[2] if sg > 0 else b[3]
    touched = next((b[0] for b in b1 if sg * (ext(b) - m["trigger"]) > 0), None)
    if touched and "touch" not in T: T["touch"] = touched.isoformat(timespec="minutes")
    if R["open_check"] and "open_check" not in T and chain:                   # a label, never a decision: does a contract fit at today's price?
        c0, seen0 = preselect(m, chain, quote, earn, now.date(), equity, dict(R, strike_at="spot"), last); quoted = [o for o in seen0 if o.get("ask")]
        if c0 or quoted or (now.hour, now.minute) >= (R["first_check"][0], R["first_check"][1] + 10):
            T["open_check"] = "fits" if c0 else ",".join(sorted({x for o in seen0 for x in o["codes"]}) or ["NONE_LISTED"])
            tr["events"].append(dict(t=iso(now), frm=st, to=st, why="contract check at the open: " + ("a contract fits the limits" if c0 else "no contract fits now (" + T["open_check"] + "); it is checked again near the trigger"),
                                     cost=min((round(o["ask"] * 100) for o in quoted), default=None), **dict(zip(("quote_label", "quote_source"), min(((o["ask"], o["quote_label"], o["quote_source"]) for o in quoted), default=(0, "missing", None))[1:]))))
    near = dist <= R["wait_atr"] or touched is not None
    if st == WATCH and near: ev(tr, WATCH, WAIT, now, f"price is {max(dist, 0):.1f} ATR from the trigger"); st = WAIT
    if st not in (WAIT, READY): return tr
    c, seen = preselect(m, chain, quote, earn, now.date(), equity, R, last); tr["contract"] = c; tr["candidates"] = seen
    cand = c or min((o for o in seen if o.get("ask")), key=lambda o: o["ask"], default=None)      # the contract it would take, or the cheapest one it looked at
    if touched is not None and "ask_first" not in T and cand and cand.get("ask"):   # the REAL ask when the level was first reached: no price history can give this later
        T["ask_first"] = cand["ask"]; T["ask_first_t"] = iso(now); T["ask_first_label"] = cand.get("quote_label")
    gate = blocked(market, m["direction"]); hard = gate and R.get("market_gate") != "tag"          # "tag": the market read is recorded, never a reason to refuse
    why_not = ("market " + str(market)) if hard else ("no eligible contract: " + ",".join(sorted({x for o in seen for x in o["codes"]}) or ["NONE_LISTED"])) if not c else \
              "option quote is stale" if not fresh(c, now, R) else "price data is stale" if data_age > 600 else None
    ready = why_not is None and dist <= (R["wait_atr"] if st == READY else R["ready_atr"])       # once READY it stays READY until price leaves the WAIT zone
    said_no = lambda first=(): safe_blockers(market, hard, c, seen, now, data_age, R, equity, first=first)   # records only: every rule that says no at this look
    if st == WAIT and ready:
        ev(tr, WAIT, READY, now, "contract eligible, quote fresh, market " + ("against it (tagged, not refused)" if gate else "allows it"), occ=occ(tr["sym"], c), ask=c["ask"], quote_label=c["quote_label"], quote_source=c["quote_source"]); st = READY; T.setdefault("ready", iso(now))
    elif st == READY and not ready: ev(tr, READY, WAIT, now, why_not or "price moved away from the trigger", **said_no()); st = WAIT
    if (now.hour, now.minute) < R["first_check"] or (now.hour, now.minute) >= R["last_entry"]: return tr
    code, i = confirm(agg(b1, R["bar"]), m, now, R)
    cp = confirm_note(tr, agg(b1, R["bar"]), m, now, R, code, i)                 # records only: the parts of the confirmation at this look
    if code in ("INSIDE", "PAST") and "signal" not in T: T["signal"] = iso(now)
    if code == "INSIDE":
        if st == READY:
            past = round(sg * (last - m["trigger"]) / m["atr"], 2)
            tr["pos"] = dict(exp=c["exp"], k=c["k"], right=c["right"], fill=c["ask"], stop=m["stop"], opened=iso(now), take=round(c["ask"] * R["take"], 2), cut=round(c["ask"] * R["cut"], 2),
                             quote_age=round((now - c["t"]).total_seconds()), data_age=round(data_age), best=c["bid"], worst=c["bid"],
                             past_atr=past, band=band(past), stock_in=last, stock_for_take=round(last + sg * c["ask"], 2), market=market, market_against=gate,
                             tags=entry_tags(m, sg, last, b1, c, T, now),
                             entry_bid=c["bid"], entry_ask=c["ask"], entry_quote_t=iso(c["t"]), entry_quote_label=c["quote_label"], entry_quote_source=c["quote_source"])
            ev(tr, READY, NOW, now, "entry condition met", fill=c["ask"], cost=round(c["ask"] * 100), stock=last, band=band(past), market=market, market_against=gate, confirmation=cp); ev(tr, NOW, ACTIVE, now, "paper position open")
        elif "refused" not in T:                                              # the trigger came and something was not in place: logged once, with the reason
            T["refused"] = why_not or "not ready"; tr["refusal"] = said_no()
            tr["events"].append(dict(t=iso(now), frm=st, to=st, why="entry refused: " + T["refused"], tags=entry_tags(m, sg, last, b1, cand, T, now), ask_label=cand.get("quote_label") if cand else "missing", confirmation=cp, **tr["refusal"]))
    elif code == "PAST" and R["missed_final"] and not hard:
        gap = sg * (b1[0][1] - m["trigger"]) > R["window_atr"] * m["atr"]
        ev(tr, st, MISSED, now, "opened beyond the entry window (gap)" if gap else "ran past the entry window before a bar closed inside it", stock=last,
           confirmation=cp, **said_no([blk("ENTRY_WINDOW", f"the last 5-minute close is more than {R['window_atr']} ATR past the trigger")]))
    return tr


def entry_tags(m, sg, last, b1, c, T, now):
    """What is written down at every entry and at every refused entry (owner, 2026-12-04: entry ranges). TAGS, NEVER GATES: on 47,000
    past breaks no entry zone took better trades than it refused (research repo, thesis/firstwin/entryzone), so nothing here decides.
    dist, dist_pct   how far past the level the entry is, in dollars and in % of the level
    in_old_window    would the control's 0.25 ATR window have allowed it
    rr_plan          what is left to the plan's far target against the distance to the plan's stop
    gap_open         the day opened past the level
    mins_from_touch  minutes since price first traded at the level today
    ask_first, ask_mult   the contract's real ask when the level was first reached, and today's ask as a multiple of it
    Distances in the stock's own 15-minute range or in its daily range can be rebuilt later from public bars; the asks cannot."""
    d = sg * (last - m["trigger"]); risk = sg * (last - m["stop"]); tg = m.get("targets") or []
    t0 = dt.datetime.fromisoformat(T["touch"]) if T.get("touch") else None
    return dict(dist=round(d, 2), dist_pct=round(100 * d / m["trigger"], 3), in_old_window=d <= 0.25 * m["atr"],
                rr_plan=round(sg * (tg[-1] - last) / risk, 2) if tg and risk > 0 else None,
                gap_open=bool(b1) and sg * (b1[0][1] - m["trigger"]) > 0,
                mins_from_touch=None if t0 is None else round((now - t0).total_seconds() / 60),
                ask_first=T.get("ask_first"), ask_first_t=T.get("ask_first_t"),
                ask_mult=round(c["ask"] / T["ask_first"], 3) if c and c.get("ask") and T.get("ask_first") else None)


def quote_view(q, now, R):
    """EXIT LOGGING. What one look saw of an option quote, q = (bid, ask, quote time[, source]) or None. Nothing is invented: what was not
    there is None.
    label = the KIND of price (price_kind): indicative · print · modelled · official · unnamed, or missing (no quote, no quote time, or
    neither bid nor ask). state = fresh · stale (older than the engine's own freshness rule, R['quote_max_age']) · missing."""
    t = q[2] if q and len(q) > 2 else None; src = q[3] if q and len(q) > 3 else None; age = None if t is None else round((now - t).total_seconds())
    if not q or t is None or not (q[0] or q[1]): return dict(bid=None, ask=None, t=iso(t) if t else None, age=age, source=src, label="missing", state="missing")
    return dict(bid=q[0], ask=q[1], t=iso(t), age=age, source=src, label=price_kind(src), state="stale" if age > R["quote_max_age"] else "fresh")


def look_log(p, sg, now, b1, v):
    """EXIT LOGGING ONLY (owner, 2026-12-05). Called at every look at an open position, with the bars and the quote view that look already
    has: no data request, no decision. It writes into the position:
      stop_touch_t, stop_touch_px   the FIRST bar that began at or after the entry look whose low (calls) or high (puts) is at or through the
                                    stop: the crossing MINUTE (the bar's start) and that low/high. Not a tick: finer data is not read.
      stop_touch_evidence           "1-minute bar" (the width of the bars read), or "last price at the look" when no bar shows the crossing
                                    and the engine's last price is through the stop (then the time is the look itself)
      stop_worst_px                 the worst low (calls) / high (puts) from that bar up to this look
      stop_touch_bid (+ _t, _label) the option bid of a look whose quote is stamped inside the crossing minute; None + stop_touch_bid_why when
                                    no fresh quote has such a stamp. The engine looks once a minute, so often there is none.
      quote_seen                    this look's bid, its stamp and label, kept for the next look only"""
    t0 = dt.datetime.fromisoformat(p["opened"]); since = [b for b in b1 if b[0] >= t0]; ext = lambda b: b[3] if sg > 0 else b[2]; last = round(b1[-1][4], 4)
    if "stop_touch_t" not in p:
        hit = next((b for b in since if sg * (ext(b) - p["stop"]) <= 0), None); seen = [x for x in (p.get("quote_seen"), v) if x and x["state"] == "fresh"]; near = None
        if hit is not None:
            gaps = [(b[0] - a[0]).total_seconds() / 60 for a, b in zip(b1, b1[1:])]; w = max(1, round(min(gaps))) if gaps else 1
            p.update(stop_touch_t=hit[0].isoformat(timespec="minutes"), stop_touch_px=round(ext(hit), 4), stop_touch_evidence=f"{w}-minute bar")
            near = [x for x in seen if 0 <= (dt.datetime.fromisoformat(x["t"]) - hit[0]).total_seconds() < 60 * w]
        elif sg * (last - p["stop"]) <= 0:
            p.update(stop_touch_t=iso(now), stop_touch_px=last, stop_touch_evidence="last price at the look"); near = [x for x in seen if x is v]
        if near: c = min(near, key=lambda x: dt.datetime.fromisoformat(x["t"])); p.update(stop_touch_bid=c["bid"], stop_touch_bid_t=c["t"], stop_touch_bid_label=c["label"])
        elif near is not None: p.update(stop_touch_bid=None, stop_touch_bid_why="no usable option quote is stamped inside the crossing minute")
    if "stop_touch_t" in p:
        T = dt.datetime.fromisoformat(p["stop_touch_t"]); vals = [ext(b) for b in since if b[0] >= T.replace(second=0)] + [last] + ([p["stop_worst_px"]] if "stop_worst_px" in p else [])
        p["stop_worst_px"] = round(min(vals) if sg > 0 else max(vals), 4)
    p["quote_seen"] = {k: v[k] for k in ("bid", "t", "label", "state")}


def exit_log(p, now, b1, v, gone):
    """EXIT LOGGING ONLY. The fields of the exit record (they sit in the position, which every record carries). Observed values only.
      exit_bid, exit_ask, exit_quote_t, exit_quote_source, exit_quote_label (the kind of price), exit_quote_state (fresh / stale / missing)
                                    the quote of the exact contract at the look that acted; exit_price_label = the kind of the closing
                                    price itself ("modelled" when an expired option is valued from the stock price)
                                    (exit_quote_age, its age at that look, was already there)
      exit_data_age                 seconds since the start of the newest stock bar at that look (None for an expired option: its value
                                    comes from the stock price of an earlier look)
      acted_t, touch_to_act_s       the look that acted; seconds from the START of the crossing minute to it (None: the stop was never touched)
      available_price_change        exit_bid minus stop_touch_bid: the change in the price that was on offer. None, with
                                    available_price_change_why, when either quote is not there. This is NOT realized slippage: a paper
                                    position has no fill price."""
    for k in ("stop_touch_t", "stop_touch_px", "stop_touch_evidence", "stop_worst_px", "stop_touch_bid", "stop_seen_t", "stop_seen_stock"): p.setdefault(k, None)
    T, tb = p["stop_touch_t"], p["stop_touch_bid"]; firm = not gone and v["state"] == "fresh" and v["bid"] is not None
    chg = round(v["bid"] - tb, 2) if firm and tb is not None else None
    why = None if chg is not None else "no option quote at the exit: the value comes from the stock price" if not firm else "the stop was never touched" if not T else p.get("stop_touch_bid_why")
    p.update(exit_bid=v["bid"], exit_ask=v["ask"], exit_quote_t=v["t"], exit_quote_source=v["source"], exit_quote_label=v["label"], exit_quote_state=v["state"],
             exit_price_label="modelled" if gone else v["label"],            # the price the position was closed at: the bid of that kind, or a value worked out from the stock price
             exit_data_age=None if gone else round((now - b1[-1][0]).total_seconds()), acted_t=iso(now),
             touch_to_act_s=round((now - dt.datetime.fromisoformat(T)).total_seconds()) if T else None, available_price_change=chg, available_price_change_why=why)
    p.pop("quote_seen", None)


LOOKS = []    # LOOK LOGGING: what each look at an open position saw, in the pass that is running. live_tick empties it at its start; the live pass (ledger_v1.v1x_pass) writes it to its own file. Nothing reads it to decide


def look_rec(tr, sg, now, b1, v, spot, bid, why, gone):
    """LOOK LOGGING ONLY (owner, 2026-12-09: "Record the exact price, source, timestamp, trade size, quote age, bid, ask, stop, target,
    decision and reason at every relevant position check, where those fields are available"). Called once at every look at an open
    position, AFTER the decision is made, with what that look already has: no data request, no decision. It writes nothing into the
    position or the track: one row goes into LOOKS. It never raises. Observed values only: what was not there is None.
      t                 the look: the START of the pass (second 25). The bars and the quote are read up to 25 seconds after it
      wall              the computer's clock (UTC) when this row was made, straight after the price and the quote were read: the latest
                        moment the price can be from. Never compared in a replay
      sym, track, twin_of, right, exp, k, opened: which position
      stock             the ONE stock price the decision used (the close of the newest row, 4 decimals; the last seen price when expired)
      bar, bar_age      the newest row [start, open, high, low, close, volume] and the seconds from its start to the look
      prev_bar          the row before it (the last finished one)
      size              None: the rows the engine reads hold no size of the last trade (the row's volume is bar[5])
      quote             this look's option quote: bid, ask, t, age, source, label, state (quote_view) · bid_used: the bid the engine
                        accepted as fresh, else None
      stop, take, cut   the stock stop, the premium target, the premium stop · targets: the plan's stock targets
      stop_margin       sign x (stock - stop): at or under 0 the chart stop is through
      pending           an exit that an earlier look decided and that waits for a quote
      decision, reason  hold · exit · wait (an exit is decided, no fresh option quote to close at); the engine's own reason, None on hold"""
    try:
        if len(LOOKS) >= 2000: return                                        # shortcut: a caller that never empties the list (a replay that calls step directly) stops at 2,000 rows; the live pass empties it every minute
        p = tr["pos"]; row = lambda b: [b[0].isoformat(timespec="seconds")] + [x for x in b[1:6]]
        LOOKS.append(dict(t=iso(now), wall=dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"), sym=tr.get("sym"), track=tr.get("rules"), twin_of=tr.get("parent"), right=p["right"], exp=p["exp"], k=p["k"], opened=p.get("opened"),
                          stock=spot, bar=row(b1[-1]), bar_age=round((now - b1[-1][0]).total_seconds()), prev_bar=row(b1[-2]) if len(b1) > 1 else None, size=None,
                          quote=dict(v) if v else None, bid_used=bid, stop=p["stop"], take=p.get("take"), cut=p.get("cut"), targets=list((tr.get("plan") or {}).get("targets") or []) or None,
                          stop_margin=round(sg * (spot - p["stop"]), 4), pending=p.get("exit_pending"), expired=gone,
                          decision="hold" if not why else "exit" if gone or bid else "wait", reason=why))
    except Exception as ex:
        try: LOOKS.append(dict(t=str(now), sym=tr.get("sym"), track=tr.get("rules"), error=str(ex)[:80]))
        except Exception: pass


def manage(tr, now, b1, quote, R):
    """An open paper position: out at the chart stop, the premium target, the premium stop, or 14:45 CT on expiry day (the control's exits).
    Data freshness is part of the rule here: a premium target or stop needs a FRESH quote (an old bid proves nothing); a chart stop or the
    expiry-day exit with no fresh quote waits for one and says so; an option past its expiry is closed at what it is worth.
    Exit logging (quote_view, look_log, exit_log) only writes fields. It decides nothing, and a fault in it is noted (exit_log_error), never raised."""
    p = tr["pos"]; sg = 1 if p["right"] == "C" else -1; spot = round(b1[-1][4], 4); q = quote(p["exp"], p["k"])
    age = (now - q[2]).total_seconds() if q and q[2] else None; live = q is not None and q[0] and age is not None and age <= R["quote_max_age"]; bid = q[0] if live else None
    if bid: p["best"] = max(p["best"] or 0, bid); p["worst"] = min(p["worst"] or 9e9, bid)
    today = now.date().isoformat(); gone = today > p["exp"]
    if gone: spot = p.get("stock_seen", spot)                                # past its expiry: worth what the stock was at the last pass up to the expiry day, not today's price
    else: p["stock_seen"] = spot
    v = None
    try:
        v = quote_view(q, now, R)
        if not gone: look_log(p, sg, now, b1, v)
    except Exception as ex: p["exit_log_error"] = str(ex)[:80]
    why = p.get("exit_pending") or ("chart stop" if sg * (spot - p["stop"]) <= 0 else "premium target" if bid and bid >= p["take"] else "premium stop" if bid and bid <= p["cut"] else
                                     "expiry day" if gone or (today == p["exp"] and (now.hour, now.minute) >= (14, 45)) else None)
    look_rec(tr, sg, now, b1, v, spot, bid, why, gone)                       # look logging: one row, after the decision; it changes nothing here
    if not why: return tr
    if today > p["exp"]: px, why, age = round(max(0.0, sg * (spot - p["k"])), 2), "expired (valued at stock price minus strike)", None
    elif bid: px = bid
    else:
        if "exit_pending" not in p:
            p["exit_pending"] = why; tr["events"].append(dict(t=iso(now), frm=ACTIVE, to=ACTIVE, why=f"{why}: waiting for a fresh option quote to close"))
            if why == "chart stop": p.update(stop_seen_t=iso(now), stop_seen_stock=spot)       # exit logging: the stop was seen at this look and waits for a quote
        return tr
    p.update(exit=px, closed=iso(now), pl=round((px - p["fill"]) * 100 - 2 * FEE, 2), stock_out=spot, exit_quote_age=None if age is None else round(age)); p.pop("exit_pending", None)
    try: exit_log(p, now, b1, v, gone)
    except Exception as ex: p["exit_log_error"] = str(ex)[:80]
    ev(tr, ACTIVE, EXIT, now, why, exit=px, pl=p["pl"], stock=spot)
    return tr


def close_day(tr, now):
    """End of the session for a track with no position: EXPIRED (no trigger), REJECTED (a rule refused the entry) or MISSED (an execution failure)."""
    if tr["state"] in FINAL or tr["state"] == ACTIVE: return tr
    T = tr["times"]; r = T.get("refused")
    if r and "stale" in r: ev(tr, tr["state"], MISSED, now, "the break came but the " + r + " (data)", **(tr.get("refusal") or {}))
    elif r: ev(tr, tr["state"], REJECTED, now, r, **(tr.get("refusal") or {}))
    elif "signal" in T: ev(tr, tr["state"], MISSED, now, "the break came but no valid entry followed (back through the level before it could be taken)")
    elif "touch" not in T: ev(tr, tr["state"], EXPIRED, now, "no trigger today")
    else:
        try: parts, failed = confirm_day(tr.get("confirm")); b = dict(blk("CONFIRMATION", "price touched the level and no 5-minute bar confirmed the break; failed: " + (", ".join(failed) or "not known")), parts=parts, failed=failed); extra = dict(blockers([b]), confirmation=dict(tr.get("confirm") or {}, day_failed=failed))
        except Exception as ex: extra = dict(confirm_error=str(ex)[:80])
        ev(tr, tr["state"], EXPIRED, now, "no trigger today (price touched the level but the break was not confirmed)", **extra)
    return tr


def twin(parent, pid, now, io, equity, R):
    """The randomized control for one paper entry: a random stock from io['pool'](), the same side, the same minute, the same contract
    rules and exits. Its chart stop is as many of ITS OWN 15-minute ATRs away as the parent's stop was from the parent's entry.
    MATCHED (owner, 2026-12-05): the order of the candidates is seeded by the day, the stock and the side only (twin_seed), never by the
    track, so tracks that enter the same stock on the same side in the same minute look at the same candidates and get the same twin
    (as long as the same candidate passes each track's own contract rules). The seed is written in the twin's record: sort the pool,
    shuffle it with random.Random(seed), and the draw is repeated. -> an ACTIVE track, or None when no stock qualifies."""
    p, m = parent["pos"], parent["plan"]; sg = 1 if m["direction"] == "CALLS" else -1; right = p["right"]; seed = twin_seed(pid, right)
    k = max(0.25, sg * (p["stock_in"] - m["stop"]) / m["atr"]); pool = sorted(s for s in io["pool"]() if s != parent["sym"]); random.Random(seed).shuffle(pool)
    for n, sym in enumerate(pool[:8], 1):
        try:
            b1 = io["bars"](sym, True); a = io["atr"](sym)
            if not b1 or not a or (now - b1[-1][0]).total_seconds() > 600: continue
            last = round(b1[-1][4], 4); tm = dict(direction=m["direction"], trigger=last, atr=round(a, 4), stop=round(last - sg * k * a, 2))
            c, _ = preselect(tm, io["chain"](sym, right, last), lambda e, kk: io["quote"](sym, e, kk, right), io["earn"](sym), now.date(), equity, dict(R, strike_at="spot"), last)
            if not fresh(c, now, R): continue
        except Late: raise
        except Exception: continue
        tw = dict(sym=sym, rules=R["name"] + "-twin", state=ACTIVE, plan=tm, source="random control", events=[], contract=None, times={}, parent=pid, seed=seed,
                  pos=dict(exp=c["exp"], k=c["k"], right=right, fill=c["ask"], stop=tm["stop"], opened=iso(now), take=round(c["ask"] * R["take"], 2), cut=round(c["ask"] * R["cut"], 2),
                           quote_age=round((now - c["t"]).total_seconds()), best=c["bid"], worst=c["bid"], stock_in=last, stop_atrs=round(k, 2),
                           entry_bid=c["bid"], entry_ask=c["ask"], entry_quote_t=iso(c["t"]), entry_quote_label=c["quote_label"], entry_quote_source=c["quote_source"]))
        ev(tw, None, ACTIVE, now, f"random control for {parent['sym']} (stock {n} of the shuffled list)", fill=c["ask"], cost=round(c["ask"] * 100), stock=last, seed=seed)
        return tw
    return None


def twin_seed(pid, right): return f"{pid}:{right}"


def occ(sym, c): return f"{sym}{dt.date.fromisoformat(c['exp']):%y%m%d}{c['right']}{int(round(c['k'] * 1000)):08d}"


def rollover(S, R, record, when):
    """A new day (or the end of a replay): give every unfinished track of the day before its final state; carry open positions."""
    for sym, tr in S.get("tracks", {}).items():
        if tr["state"] == ACTIVE: S.setdefault("open", {})[sym] = tr
        elif tr["state"] not in FINAL:
            close_day(tr, when); record(dict(kind="v1x", rule_version=R["name"], track=R["name"], sym=sym, day=S.get("day"), event=tr["events"][-1], plan=tr["plan"], pos=None, times=tr["times"]))
    S["tracks"] = {}


def live_tick(st, plans, market, now, equity, io, record, tracks, deadline=None, clock=time.monotonic, max_requests=None):
    """The live wrapper: one call a minute, AFTER the control and everything else has done its own work. It keeps its own state in
    st['v1x'] (never the control's), writes each state change with record(kind='v1x'), and sends nothing.
    io = dict of data functions (the live loop and the replay supply the same six):
      bars(sym, fine) -> today's regular-session bars (5-minute when fine is False, 1-minute when True)
      chain(sym, right, ref) -> [(expiry, strike)] near price ref · quote(sym, expiry, strike, right) -> (bid, ask, time) or None
      pool() -> the stocks a twin may be drawn from · atr(sym) -> its 15-minute ATR · earn(sym) -> next earnings day or None
    Only stocks near the trigger or in a position are read at 1 minute and quoted, so a quiet day costs almost nothing.
    One stock's failure never stops the others; failures are counted in st['v1x']['errors'].
    Order inside a pass: exits of the tracks' own positions, exits of the random controls, then entries, then the twin draws.
    deadline (a clock() value; None = no limit): past it NO new data request is made. What is already read this pass is still used, so
    tracks that look at the same stock stay together. Twin draws come last, so they are given up first (recorded as
    "twin skipped: over the time budget"); a stock that still needs data waits for the next pass (one record says how many).
    A request that is running when the deadline passes is not cut: the pass can run over by one request.
    max_requests (None = no limit): the most data requests one pass may make (the price-data account is shared with production). Over it:
    the same handling as over the deadline. st['v1x']['pass'] says how many requests the last pass made; a pass that left work says it too."""
    day = now.date().isoformat(); V = st.setdefault("v1x", {}); memo = {}; errs = V.setdefault("errors", []); left = []; draws = []; done = set(); asked = [0]
    del LOOKS[:]                                                              # look logging: this pass's rows only
    stop = lambda: "over the time budget" if deadline is not None and clock() > deadline else f"over the request limit ({max_requests})" if max_requests is not None and asked[0] >= max_requests else None
    def ask():                                                                # called before every data request
        why = stop()
        if why: raise Late(why)
        asked[0] += 1
    if V.get("day") != day:
        prev = V.get("day")
        for R in tracks:
            S = V.setdefault("tracks", {}).setdefault(R["name"], {})
            if prev: rollover(S, R, record, dt.datetime.fromisoformat(prev + "T15:00:00").replace(tzinfo=now.tzinfo))
            S["day"] = day
        V.update(day=day, chains={}); del errs[:-20]
    def get(kind, *a):
        if (kind,) + a not in memo:
            ask()
            try: memo[(kind,) + a] = (io[kind](*a), None)
            except Exception as ex: memo[(kind,) + a] = (None, ex)             # a failed request is not asked again by the next track in the same pass
        r, ex = memo[(kind,) + a]
        if ex: raise ex
        return r
    def chain(sym, right, ref):
        if f"{sym}:{right}" not in V["chains"]:
            ask()
            V["chains"][f"{sym}:{right}"] = [list(x) for x in io["chain"](sym, right, ref)]
        return [tuple(x) for x in V["chains"][f"{sym}:{right}"]]
    mio = dict(io, bars=lambda s, f: get("bars", s, f), chain=chain, quote=lambda s, e, k, r: get("quote", s, e, k, r), atr=lambda s: get("atr", s), earn=lambda s: get("earn", s))
    def rec(R, sym, tr, n, track=None):
        for e in tr["events"][n:]: record(dict(kind="v1x", rule_version=R["name"], track=track or R["name"], sym=sym, day=tr.get("day", day), event=e, plan=tr["plan"], pos=tr["pos"], times=tr["times"], parent=tr.get("parent")))
    def one(R, S, sym, tr, earn):
        m = tr["plan"]; right = "C" if m["direction"] == "CALLS" else "P"; n = len(tr["events"]); had = tr["pos"] is not None
        fine = tr["state"] in (WAIT, READY, ACTIVE); b = get("bars", sym, fine)
        if not b: return
        # the contract list (asked for once a day) goes into every pass before the entry: a stock can go from WATCH through its trigger inside one pass
        try: step(tr, now, b, market, chain(sym, right, m["trigger"]) if tr["state"] != ACTIVE else [], lambda e, k: get("quote", sym, e, k, right), earn, equity, R)
        finally: rec(R, sym, tr, n)                                           # a request that fails in the middle of a step must not lose the state changes made before it
        if tr["pos"] is not None and not had: draws.append((R, S, sym, tr))   # a fresh paper entry: its random control is drawn at the end of this pass, at the same minute
    over = []
    def guard(R, sym, fn, track=None):                                        # one stock on one track: a failure is counted, an over-budget stock waits for the next pass
        try: fn()
        except Late as ex: left.append(f"{track or R['name']}:{sym}"); over.append(str(ex))
        except Exception as ex: errs.append([iso(now), track or R["name"], sym, str(ex)[:120]])
    for R in tracks: S = V["tracks"].setdefault(R["name"], {"day": day}); S.setdefault("tracks", {}); S.setdefault("open", {}); S.setdefault("twins", {})
    for R in tracks:                                                          # 1. exits first: positions carried from an earlier day, then today's
        S = V["tracks"][R["name"]]
        for sym, tr in list(S["open"].items()):
            guard(R, sym, lambda: one(R, S, sym, tr, None))
            if tr["state"] == EXIT: S["open"].pop(sym); S["tracks"][sym] = tr      # closed today: no new plan for this stock until tomorrow
        for sym, tr in S["tracks"].items():
            if tr["state"] == ACTIVE: done.add((R["name"], sym)); guard(R, sym, lambda: one(R, S, sym, tr, None))
    def twin_exit(R, tw):
        n = len(tw["events"]); b = get("bars", tw["sym"], True)
        if b: manage(tw, now, b, lambda e, k: get("quote", tw["sym"], e, k, tw["pos"]["right"]), R); rec(R, tw["sym"], tw, n, R["name"] + "-twin")
    for R in tracks:                                                          # 2. open random controls
        S = V["tracks"][R["name"]]
        for pid, tw in list(S["twins"].items()):
            guard(R, tw["sym"], lambda: twin_exit(R, tw), R["name"] + "-twin")
            if tw["state"] == EXIT: S["twins"].pop(pid)
    def plan_step(R, S, sym, p):
        tr = S["tracks"].get(sym)
        if tr is None:
            tr = S["tracks"][sym] = new_track(sym, p, R, now); tr["day"] = day; rec(R, sym, tr, 0)
        if tr["state"] not in FINAL and (R["name"], sym) not in done: one(R, S, sym, tr, (p.get("daily") or {}).get("earnings"))
    for R in tracks:                                                          # 3. the day's plans: watching and entries
        S = V["tracks"][R["name"]]
        for sym, p in plans.items():
            if sym not in S["open"]: guard(R, sym, lambda: plan_step(R, S, sym, p))
    for R, S, sym, tr in draws:                                               # 4. the random controls of this pass's entries: last, so they are the first thing given up
        pid = f"{day}:{sym}"; tw = None; why = "no random control found (no listed stock passed the contract rules at this minute)"
        try:
            if stop(): raise Late(stop())
            tw = twin(tr, pid, now, mio, equity, R)
        except Late as ex: why = f"twin skipped: {ex}"
        if tw: tw["day"] = day; S["twins"][pid] = tw; rec(R, tw["sym"], tw, 0, R["name"] + "-twin")
        else: record(dict(kind="v1x", rule_version=R["name"], track=R["name"] + "-twin", sym=None, day=day, parent=pid, event=dict(t=iso(now), frm=None, to=None, why=why, seed=twin_seed(pid, tr["pos"]["right"]))))
    if left: record(dict(kind="v1x", rule_version=tracks[0]["name"], track="pass", sym=None, day=day, event=dict(t=iso(now), frm=None, to=None, why=f"{over[0]}: {len(left)} stock checks wait for the next pass", left=left[:40], requests=asked[0])))
    V["pass"] = dict(t=iso(now), requests=asked[0], left=len(left))             # the last pass, for a look at the state file
    for R in tracks:                                                          # the state file is JSON: no datetime objects, no bulky candidate lists
        S = V["tracks"][R["name"]]
        for tr in list(S["tracks"].values()) + list(S["open"].values()) + list(S["twins"].values()):
            tr.pop("candidates", None)
            if tr.get("contract") and not isinstance(tr["contract"].get("t"), (str, type(None))): tr["contract"] = dict(tr["contract"], t=tr["contract"]["t"].isoformat())
    del errs[:-20]                                                            # a stock that fails every minute must not grow the state file all day
    return V


def selftest():
    import json, ledger_v1 as L
    CT = L.CT; t0 = dt.datetime(2026, 12, 1, 8, 30, tzinfo=CT); day = t0.date()
    m = dict(direction="CALLS", trigger=100.0, atr=1.0, stop=99.0, targets=[102.0, 103.0], chase=100.25); plan = dict(complete=True, source=dict(type="level"), m15=m)
    flat = [(t0 + M(i), 97.0, 97.1, 96.9, 97.0, 100) for i in range(10)]
    near = [(t0 + M(10 + i), 99.6, 99.8, 99.5, 99.7, 100) for i in range(5)]
    brk = [(t0 + M(15 + i), 99.9, 100.2, 99.9, 100.1 + 0.02 * i, 500) for i in range(5)]
    chain = [("2026-12-04", 99.0), ("2026-12-04", 100.0), ("2026-12-04", 101.0), ("2026-12-08", 100.0)]
    def q(now, bid=2.0, ask=2.1): return lambda e, k: (bid, ask, now - dt.timedelta(seconds=30))
    def run(bars, R=CONTROL, market="MIXED", quote=q):
        tr = new_track("X", plan, R, t0 - M(90))
        for n in range(1, len(bars) + 1):
            now = bars[n - 1][0] + M(1); step(tr, now, bars[:n], market, chain, quote(now), None, 15000, R)
        return tr
    seq = lambda tr: [e["to"] for e in tr["events"] if e["frm"] != e["to"]]
    # parity with the live code: the same confirmation answer on every close of the made-up day, and the same contract codes
    b1 = flat + near + brk + [(t0 + M(20 + i), 100.3, 100.9, 100.2, 100.8, 400) for i in range(5)]
    for n in range(5, len(b1) + 1, 5):
        now = b1[n - 1][0] + M(1); mine = confirm(agg(b1[:n], 5), m, now, CONTROL)[0]; live = L.trigger_state(agg(b1[:n], 5), dict(m15=m), now)[0]
        assert live == {"WAITING": "TRIGGER_WAITING", "INSIDE": "TRIGGER_CONFIRMED", "PAST": "CHASE_EXCEEDED"}[mine], (n, mine, live)
    assert agg(agg(b1, 5), 5) == agg(b1, 5)                                   # 5-minute bars pass through unchanged
    o = dict(exp="2026-12-04", k=100, bid=1.5, ask=1.6); assert contract_codes(o, None, day, 12000, CONTROL) == L.contract_codes(dict(o, right="C"), None, day, 12000) == []
    o = dict(exp="2026-12-04", k=100, bid=4.4, ask=4.5); assert contract_codes(o, None, day, 12000, CONTROL) == L.contract_codes(dict(o, right="C"), None, day, 12000) == ["COST_FAIL", "RISK_FAIL"]
    asked = []; preselect(m, chain, lambda e, k: (asked.append((e, k)), (4.4, 4.5, t0))[1], None, day, 15000, CONTROL, 100.0); assert asked == [("2026-12-04", 100.0)]   # too dear: one quote, then stop
    # the whole lifecycle: WATCH -> WAIT -> READY -> NOW -> ACTIVE -> EXIT, with the contract chosen before the entry
    win = flat + near + brk + [(t0 + M(20), 100.2, 100.5, 100.1, 100.4, 300)]
    tr = run(win, quote=lambda now: (lambda e, k: (3.3, 3.4, now) if now >= t0 + M(21) else (2.0, 2.1, now)))
    assert seq(tr) == [WATCH, WAIT, READY, NOW, ACTIVE, EXIT], [(e["frm"], e["to"], e["why"]) for e in tr["events"]]
    assert tr["pos"]["fill"] == 2.1 and tr["events"][-1]["why"] == "premium target" and tr["pos"]["pl"] == round((3.3 - 2.1) * 100 - 1.32, 2) and tr["pos"]["quote_age"] == 0
    assert tr["contract"]["k"] == 100.0 and tr["times"]["touch"] and tr["times"]["ready"] <= tr["pos"]["opened"]
    # MISSED = execution: the confirming bar closes past the window, or the day opens past it
    fast = flat + near + [(t0 + M(15 + i), 100.0, 100.9, 100.0, 100.5 + 0.1 * i, 900) for i in range(5)]
    tr = close_day(run(fast), t0 + M(390)); assert tr["state"] == MISSED and "ran past" in tr["events"][-1]["why"]
    gapd = [(t0 + M(i), 101.0, 101.2, 100.9, 101.1, 500) for i in range(6)]
    tr = close_day(run(gapd), t0 + M(390)); assert tr["state"] == MISSED and "gap" in tr["events"][-1]["why"]
    # REJECTED = deliberate: the same good break with the market against it, or with a contract over the limit
    tr = close_day(run(flat + near + brk, market="BEARISH"), t0 + M(390)); assert tr["state"] == REJECTED and "market BEARISH" in tr["events"][-1]["why"]
    tr = close_day(run(flat + near + brk, quote=lambda now: q(now, 5.0, 5.2)), t0 + M(390)); assert tr["state"] == REJECTED and "COST_FAIL" in tr["events"][-1]["why"]
    assert any(e["why"].startswith("entry refused") for e in tr["events"]) and all(e["to"] != NOW for e in tr["events"])
    # EXPIRED = nothing to take; stale data is an execution failure and can never become an entry; READY does not flap
    tr = close_day(run(flat), t0 + M(390)); assert tr["state"] == EXPIRED and seq(tr) == [WATCH, EXPIRED]
    tr = close_day(run(flat + near + brk, quote=lambda now: (lambda e, k: (2.0, 2.1, now - M(30)))), t0 + M(390)); assert tr["state"] == MISSED and "option quote is stale" in tr["events"][-1]["why"]
    wob = flat + near + [(t0 + M(15 + i), 99.6, 99.7, 98.9 if i % 2 else 99.6, 99.0 if i % 2 else 99.7, 100) for i in range(8)]
    tr = run(wob); assert sum(1 for e in tr["events"] if e["to"] == READY) == 1 and tr["state"] == READY
    # exits and data freshness: an old bid cannot trigger a premium exit; a chart stop with no fresh quote waits, then closes at the first fresh bid
    old_bid = lambda now: (lambda e, k: (2.0, 2.1, now) if now <= t0 + M(20) else (9.9, 10.0, t0 - M(60)) if now <= t0 + M(60) else (3.3, 3.4, now))
    long_ = win + [(t0 + M(21 + i), 100.4, 100.5, 100.3, 100.4, 100) for i in range(45)]
    tr = run(long_, quote=old_bid); assert tr["state"] == EXIT and tr["pos"]["closed"][11:16] == "09:31" and tr["pos"]["exit"] == 3.3 and tr["pos"]["exit_quote_age"] == 0, tr["events"][-1]
    drop = win + [(t0 + M(21 + i), 99.0, 99.1, 98.5, 98.6, 100) for i in range(3)]
    stale_then = lambda now: (lambda e, k: (2.0, 2.1, now) if now <= t0 + M(21) else (2.0, 2.1, t0) if now <= t0 + M(23) else (1.5, 1.6, now))
    tr = run(drop, quote=stale_then); assert tr["state"] == EXIT and tr["events"][-1]["why"] == "chart stop" and tr["pos"]["exit"] == 1.5 and any("waiting for a fresh option quote" in e["why"] for e in tr["events"])
    # track 1.1x: a strong break far past the old window is TAKEN and tagged; the open check is a label and never ends the plan;
    # a contract over the limit is refused AT THE BREAK (deliberate); the 08:30 bar cannot confirm, a gap waits for a later bar
    tr = run(fast, X11); assert tr["state"] == ACTIVE and tr["pos"]["band"] == "0.25-1" and tr["pos"]["stock_for_take"] == round(tr["pos"]["stock_in"] + 2.1, 2) and tr["times"]["open_check"] == "fits"
    tr = close_day(run(fast, X11, quote=lambda now: q(now, 5.0, 5.2)), t0 + M(390)); assert tr["state"] == REJECTED and "COST_FAIL" in tr["events"][-1]["why"] and tr["times"]["open_check"] == "COST_FAIL,RISK_FAIL"
    cheap_later = lambda now: (lambda e, k: (5.0, 5.2, now) if now < t0 + M(12) else (2.0, 2.1, now))
    tr = run(fast, X11, quote=cheap_later); assert tr["state"] == ACTIVE and tr["times"]["open_check"] != "fits"       # refused at the open, tradable later: still taken
    tr = run(fast, X11R, quote=lambda now: q(now, 5.0, 5.2)); assert tr["state"] == ACTIVE and tr["pos"]["fill"] == 5.2    # research track: no dollar limit
    tr = close_day(run(gapd, X11), t0 + M(390)); assert tr["state"] == EXPIRED and all(e["to"] != NOW for e in tr["events"])
    late = gapd + [(t0 + M(6 + i), 101.1, 101.6, 101.0, 101.5, 900) for i in range(4)]
    tr = run(late, X11); assert tr["state"] == ACTIVE and tr["pos"]["opened"][11:16] == "08:40" and tr["pos"]["band"] == "1-2", [(e["t"][11:16], e["to"], e["why"]) for e in tr["events"]]
    assert new_track("X", dict(complete=False), CONTROL, t0)["state"] == REJECTED
    # entry tags: written at every entry and every refused entry; they never decide anything
    tr = run(fast, X11); g = tr["pos"]["tags"]
    assert g["in_old_window"] is False and g["dist"] == round(tr["pos"]["stock_in"] - 100.0, 2) and g["dist_pct"] == round(g["dist"], 3) and g["gap_open"] is False, g
    assert g["rr_plan"] == round((103.0 - tr["pos"]["stock_in"]) / (tr["pos"]["stock_in"] - 99.0), 2) and g["ask_first"] == 2.1 and g["ask_mult"] == 1.0 and g["mins_from_touch"] >= 0, g
    tr = run(fast, X11, quote=cheap_later); g = tr["pos"]["tags"]; assert g["ask_first"] in (5.2, 2.1) and g["ask_mult"] == round(2.1 / g["ask_first"], 3), g
    tr = run(late, X11); assert tr["pos"]["tags"]["gap_open"] is True                                                            # the day opened past the level
    tr = close_day(run(fast, X11, quote=lambda now: q(now, 5.0, 5.2)), t0 + M(390)); rf = next(e for e in tr["events"] if e["why"].startswith("entry refused"))
    assert rf["tags"]["in_old_window"] is False and rf["tags"]["ask_first"] == 5.2 and rf["tags"]["ask_mult"] == 1.0 and rf["tags"]["dist"] > 0   # a refused entry carries the same tags, with the ask of the contract that was too dear
    a0, b0 = run(win, CONTROL), run(win, X11); assert a0["pos"]["tags"]["in_old_window"] is True and {k: v for k, v in a0["pos"].items() if k != "tags"}.keys() == {k: v for k, v in b0["pos"].items() if k != "tags"}.keys()
    # the market gate as a tag (1.1x-gate-tag): the same break with the market against it is TAKEN and tagged; 1.1x itself still refuses it;
    # with the market on its side the two tracks do the same thing
    tr = run(fast, X11T, market="BEARISH"); assert tr["state"] == ACTIVE and tr["pos"]["market_against"] is True and tr["pos"]["market"] == "BEARISH", tr["events"][-1]
    assert any("tagged, not refused" in e["why"] for e in tr["events"]) and next(e for e in tr["events"] if e["to"] == NOW)["market_against"] is True
    tr = close_day(run(fast, X11, market="BEARISH"), t0 + M(390)); assert tr["state"] == REJECTED and "market BEARISH" in tr["events"][-1]["why"]
    tr = close_day(run(fast, X11T, market="CHOPPY"), t0 + M(390)); assert tr["state"] == ACTIVE and tr["pos"]["market_against"] is True
    a, b = run(fast, X11), run(fast, X11T); assert a["state"] == b["state"] == ACTIVE and b["pos"]["market_against"] is False and {k: v for k, v in a["pos"].items()} == {k: v for k, v in b["pos"].items()}
    tr = close_day(run(fast, X11T, market="BEARISH", quote=lambda now: q(now, 5.0, 5.2)), t0 + M(390)); assert tr["state"] == REJECTED and "COST_FAIL" in tr["events"][-1]["why"]   # the dollar limits still hold
    # the live wrapper, called the way the server calls it: from 08:35, two tracks, a chain fetched once, 5-minute bars while only watching,
    # a twin for each entry, a position carried to the next day, final states written at the day change, a JSON-safe state, one bad stock isolated
    st = {}; rec = []; calls = dict(chain=0, fine=0, coarse=0); other = [(b[0], b[1] - 50, b[2] - 50, b[3] - 50, b[4] - 50, b[5]) for b in win]
    def io_for(n, now, bid, ask):
        def bars(sym, fine):
            calls["fine" if fine else "coarse"] += 1
            if sym == "BAD": raise RuntimeError("no data")
            src = win if sym == "X" else other
            return agg(src[:n], 1 if fine else 5)
        def ch(sym, right, ref): calls["chain"] += 1; return chain if sym == "X" else [("2026-12-04", 50.0), ("2026-12-04", 49.0)]
        return dict(bars=bars, chain=ch, quote=lambda s, e, k, r: (bid, ask, now), pool=lambda: ["X", "TWN", "BAD"], atr=lambda s: 0.5, earn=lambda s: None)
    plans = {"X": plan, "BAD": dict(complete=True, source=dict(type="level"), m15=dict(m, trigger=10.0))}
    for n in range(6, len(win) + 1):                                         # 08:36 onward, as the server loop does
        now = win[n - 1][0] + M(1); live_tick(st, plans, "MIXED", now, 15000, io_for(n, now, 2.0, 2.1), rec.append, [X11, X11R])
    S = st["v1x"]["tracks"]["1.1x"]; tx = S["tracks"]["X"]
    assert tx["state"] == ACTIVE and seq(tx)[:5] == [WATCH, WAIT, READY, NOW, ACTIVE] and calls["chain"] == 2, (seq(tx), calls)     # one chain a stock and side a day, shared by both tracks (X and the twin)
    tw = S["twins"]["2026-12-01:X"]; assert tw["sym"] == "TWN" and tw["pos"]["stop_atrs"] == round((tx["pos"]["stock_in"] - 99.0) / 1.0, 2) and tw["pos"]["stop"] == round(tw["pos"]["stock_in"] - tw["pos"]["stop_atrs"] * 0.5, 2)
    assert st["v1x"]["tracks"]["1.1x-research"]["tracks"]["X"]["state"] == ACTIVE and any(e[2] == "BAD" for e in st["v1x"]["errors"]) and st["v1x"]["tracks"]["1.1x"]["tracks"]["BAD"]["state"] == WATCH
    json.loads(json.dumps(st)); st = json.loads(json.dumps(st))               # the state survives the round trip through the state file
    d2 = t0 + dt.timedelta(days=1); bars2 = [(d2 + M(i), 100.4, 100.5, 100.3, 100.4, 100) for i in range(8)]; n_before = len(rec)
    for n in range(6, 9):
        now = bars2[n - 1][0] + M(1)
        io2 = dict(bars=lambda s, f: bars2[:n] if s in ("X", "TWN") else [], chain=lambda *a: chain, quote=lambda s, e, k, r: (3.3, 3.4, now), pool=lambda: [], atr=lambda s: 0.5, earn=lambda s: None)
        live_tick(st, {}, "MIXED", now, 15000, io2, rec.append, [X11, X11R])
    S = st["v1x"]["tracks"]["1.1x"]; new = rec[n_before:]
    assert not S["open"] and not S["twins"] and S["tracks"]["X"]["state"] == EXIT and S["tracks"]["X"]["day"] == "2026-12-01", S   # the carried position and its twin were closed on day 2
    assert sum(1 for r in new if r["event"]["to"] == EXIT and r["track"] == "1.1x") == 1 and sum(1 for r in new if r["event"]["to"] == EXIT and r["track"] == "1.1x-twin") == 1
    assert all(r["day"] == "2026-12-01" for r in new if r["event"]["to"] == EXIT)                             # an exit is filed under the day the trade was opened
    live_tick(st, {"X": plan}, "MIXED", bars2[-1][0] + M(2), 15000, io2, rec.append, [X11, X11R]); assert st["v1x"]["tracks"]["1.1x"]["tracks"]["X"]["state"] == EXIT   # no new plan for X on the day its position closed
    assert any(r["sym"] == "BAD" and r["event"]["to"] == EXPIRED and r["day"] == "2026-12-01" for r in new)   # day 1's unfinished track got its final state at the day change
    assert all(r["kind"] == "v1x" and r["rule_version"] in ("1.1x", "1.1x-research") for r in rec) and json.dumps(rec, default=str) and json.dumps(st)
    # the job misses minutes while a far-away stock jumps through its trigger: the first pass back takes the break; no "NONE_LISTED" refusal is written
    far = [(t0 + M(i), 95.0, 95.1, 94.9, 95.0, 100) for i in range(15)]; jump = far + [(t0 + M(15 + i), 99.9, 100.4, 99.9, 100.3, 900) for i in range(5)]
    iof = lambda bars, now: dict(bars=lambda s, f: agg(bars, 1 if f else 5), chain=lambda *a: chain, quote=lambda s, e, k, r: (2.0, 2.1, now), pool=lambda: [], atr=lambda s: 0.5, earn=lambda s: None)
    st = {}
    for n in (6, 7): live_tick(st, {"X": plan}, "MIXED", t0 + M(n), 15000, iof(far[:n], t0 + M(n)), rec.append, [X11])
    assert st["v1x"]["tracks"]["1.1x"]["tracks"]["X"]["state"] == WATCH
    live_tick(st, {"X": plan}, "MIXED", t0 + M(20), 15000, iof(jump, t0 + M(20)), rec.append, [X11]); tx = st["v1x"]["tracks"]["1.1x"]["tracks"]["X"]
    assert tx["state"] == ACTIVE and "refused" not in tx["times"] and not any("NONE_LISTED" in e["why"] for e in tx["events"]), [e["why"] for e in tx["events"]]
    # an option past its expiry is closed at the first pass after it, at the stock price last seen up to the expiry day (the next day's price does not count)
    e1 = dt.datetime(2026, 12, 4, 14, 50, tzinfo=CT); e2 = dt.datetime(2026, 12, 7, 8, 36, tzinfo=CT); mon = [(e2 - M(1), 104.0, 104.1, 103.9, 104.0, 100)]; noq = lambda e, k: None
    tr = run(fast, X11); assert tr["state"] == ACTIVE and tr["pos"]["exp"] == "2026-12-04" and tr["pos"]["k"] == 100.0
    manage(tr, e1, [(e1 - M(1), 99.5, 99.6, 99.4, 99.5, 100)], noq, X11); assert tr["state"] == ACTIVE and tr["pos"]["exit_pending"] == "expiry day"      # expiry afternoon with no quote: it waits
    manage(tr, e2, mon, noq, X11); assert tr["state"] == EXIT and tr["pos"]["exit"] == 0.0 and tr["pos"]["stock_out"] == 99.5 and tr["events"][-1]["why"].startswith("expired"), tr["events"][-1]
    tr = run(fast, X11); manage(tr, e1 - M(30), [(e1 - M(31), 100.6, 100.7, 100.5, 100.6, 100)], q(e1 - M(30)), X11); assert tr["state"] == ACTIVE          # no pass at all after 14:20 on expiry day
    manage(tr, e2, mon, noq, X11); assert tr["state"] == EXIT and tr["pos"]["exit"] == 0.6 and tr["pos"]["closed"][11:16] == "08:36", tr["events"][-1]
    # a stock whose data fails every minute: the error list in the state file keeps the last 20 lines, not one line a minute a track
    st = {}
    for n in range(30): live_tick(st, {"BAD": plans["BAD"]}, "MIXED", t0 + M(6 + n), 15000, io_for(6, t0 + M(6 + n), 2.0, 2.1), rec.append, [X11, X11R])
    assert len(st["v1x"]["errors"]) == 20 and st["v1x"]["errors"][-1][0][11:16] == "09:05", len(st["v1x"]["errors"])
    # the time budget, with a made-up clock that moves 10 seconds at every data request: past the deadline no new request is made (the pass
    # runs over by one request at most); the twin draw is given up first; an open position's exit is checked before anything else; a stock
    # that still needs data waits for the next pass
    T = [0.0]; slow = lambda f: (lambda *a: (T.__setitem__(0, T[0] + 10), f(*a))[1])
    def sio(n, now, bid=2.0, ask=2.1):
        fs = dict(bars=lambda s, f: agg(win[:n], 1 if f else 5), chain=lambda *a: chain, quote=lambda s, e, k, r: (bid, ask, now), atr=lambda s: 0.5, earn=lambda s: None)
        return dict({k: slow(f) for k, f in fs.items()}, pool=lambda: ["TWN"])
    st = {}; rec = []; tick_ = lambda n, pl, dl=None, **q: live_tick(st, pl, "MIXED", win[n - 1][0] + M(1), 15000, sio(n, win[n - 1][0] + M(1), **q), rec.append, [X11], deadline=dl, clock=lambda: T[0])
    for n in range(6, 20): tick_(n, {"X": plan})
    T[0] = 0; tick_(20, {"X": plan}, 25); S = st["v1x"]["tracks"]["1.1x"]                                      # the entry is made; its twin draw runs into the deadline
    assert S["tracks"]["X"]["state"] == ACTIVE and not S["twins"] and T[0] <= 25 + 10 and rec[-1]["event"]["why"] == "twin skipped: over the time budget", (T[0], rec[-1]["event"])
    T[0] = 0; tick_(21, {"Y": plan, "X": plan}, 15, bid=3.3, ask=3.4)                                           # X's exit comes first although Y is first in the plans
    assert S["tracks"]["X"]["state"] == EXIT and S["tracks"]["Y"]["state"] == WATCH and T[0] <= 15 + 10 and rec[-1]["track"] == "pass" and rec[-1]["event"]["left"] == ["1.1x:Y"], (T[0], rec[-1])
    tick_(21, {"Y": plan, "X": plan}); assert S["tracks"]["Y"]["state"] != WATCH and S["tracks"]["Y"]["events"][-1]["t"][11:16] == "08:51"   # the next pass picks Y up
    # a request that fails in the middle of a step: the state change made before it is still recorded, and the next track does not ask again in the same pass
    st = {}; rec = []; asks = []
    def fio(n, now, down):
        def qf(s, e, k, r):
            if down: asks.append(now); raise RuntimeError("quote down")
            return (2.0, 2.1, now)
        return dict(bars=lambda s, f: agg((flat + near)[:n], 1 if f else 5), chain=lambda *a: chain, quote=qf, pool=lambda: [], atr=lambda s: 0.5, earn=lambda s: None)
    live_tick(st, {"X": plan}, "MIXED", t0 + M(8), 15000, fio(8, t0 + M(8), False), rec.append, [X11, X11R]); n0 = len(rec)        # far away, the open check is made
    live_tick(st, {"X": plan}, "MIXED", t0 + M(12), 15000, fio(12, t0 + M(12), True), rec.append, [X11, X11R])                     # near: WATCH -> WAIT, then the quote fails
    assert [(r["track"], r["event"]["to"]) for r in rec[n0:]] == [("1.1x", WAIT), ("1.1x-research", WAIT)] and len(asks) == 1 and len(st["v1x"]["errors"]) == 2, ([r["event"] for r in rec[n0:]], len(asks))
    # the request limit (the price-data account is shared with production): at most N data requests in one pass; over it, the same handling as over the time budget
    st = {}; rec = []; n_ask = [0]
    def cio(n, now):
        fs = dict(bars=lambda s, f: agg(win[:n], 1 if f else 5), chain=lambda *a: chain, quote=lambda s, e, k, r: (2.0, 2.1, now), atr=lambda s: 0.5, earn=lambda s: None)
        return dict({k: (lambda f: lambda *a: (n_ask.__setitem__(0, n_ask[0] + 1), f(*a))[1])(f) for k, f in fs.items()}, pool=lambda: [])
    live_tick(st, {"A": plan, "B": plan, "C": plan}, "MIXED", t0 + M(12), 15000, cio(12, t0 + M(12)), rec.append, [X11], max_requests=4)
    assert n_ask[0] == 4 and st["v1x"]["pass"] == dict(t=iso(t0 + M(12)), requests=4, left=2) and rec[-1]["event"]["requests"] == 4 and rec[-1]["event"]["why"] == "over the request limit (4): 2 stock checks wait for the next pass", (n_ask, rec[-1]["event"])
    live_tick(st, {"A": plan, "B": plan, "C": plan}, "MIXED", t0 + M(13), 15000, cio(13, t0 + M(13)), rec.append, [X11], max_requests=60); assert st["v1x"]["pass"]["left"] == 0 and st["v1x"]["tracks"]["1.1x"]["tracks"]["C"]["state"] != WATCH
    # matched twins: the seed holds the day, the stock and the side, not the track, so two tracks that enter the same stock in the same minute get the same twin;
    # the seed is in the twin's record and repeats the draw
    st = {}; rec = []; names = [f"T{i}" for i in range(9)]
    def mio_(n, now): return dict(bars=lambda s, f: agg(win[:n], 1 if f else 5), chain=lambda *a: chain, quote=lambda s, e, k, r: (2.0, 2.1, now), pool=lambda: names, atr=lambda s: 0.5, earn=lambda s: None)
    for n in range(6, 21): live_tick(st, {"X": plan}, "MIXED", win[n - 1][0] + M(1), 15000, mio_(n, win[n - 1][0] + M(1)), rec.append, [X11, X11R, X11T])
    tws = [st["v1x"]["tracks"][R["name"]]["twins"]["2026-12-01:X"] for R in (X11, X11R, X11T)]; order = sorted(names); random.Random("2026-12-01:X:C").shuffle(order)
    assert {t["sym"] for t in tws} == {order[0]} and all(t["seed"] == "2026-12-01:X:C" == t["events"][0]["seed"] for t in tws), [(t["sym"], t["seed"]) for t in tws]
    assert sum(1 for r in rec if r["track"].endswith("-twin") and r["event"].get("seed") == "2026-12-01:X:C") == 3
    # EXIT LOGGING (owner, 2026-12-05): fields only, the same exits as before. A chart stop that waits for a quote: the first bar through the stop, when it was
    # seen, when the engine acted, the bid and ask of the exact contract with the quote's own time, and the change in the bid on offer since the crossing minute
    tr = run(drop, quote=stale_then); p = tr["pos"]; hm_ = lambda s: s[11:16]
    assert tr["state"] == EXIT and tr["events"][-1]["why"] == "chart stop" and p["exit"] == 1.5 and "exit_log_error" not in p and "quote_seen" not in p
    assert hm_(p["stop_touch_t"]) == "08:51" and p["stop_touch_px"] == 98.5 and p["stop_touch_evidence"] == "1-minute bar" and p["stop_worst_px"] == 98.5, p
    assert hm_(p["stop_seen_t"]) == "08:52" and p["stop_seen_stock"] == 98.6 and hm_(p["acted_t"]) == "08:54" == hm_(p["closed"]) and p["touch_to_act_s"] == 180 and p["exit_data_age"] == 60, p
    assert (p["exit_bid"], p["exit_ask"], p["exit_quote_label"], p["exit_quote_state"], p["exit_price_label"], p["exit_quote_source"], hm_(p["exit_quote_t"]), p["exit_quote_age"]) == (1.5, 1.6, "unnamed", "fresh", "unnamed", None, "08:54", 0), p
    assert (p["stop_touch_bid"], hm_(p["stop_touch_bid_t"]), p["available_price_change"], p["available_price_change_why"]) == (2.0, "08:51", -0.5, None), p   # the 08:51 look's quote is stamped in the crossing minute
    assert not [k for k in list(p) + [k for e in tr["events"] for k in e] if "slip" in k.lower()]                    # nothing is named slippage: a paper position has no fill
    # the label is the KIND of price (indicative, print, modelled, official, unnamed; missing when there is no quote); freshness is its own field; a missing value stays None
    qn = t0 + M(30); qv = lambda q: quote_view(q, qn, X11)
    assert qv(None) == dict(bid=None, ask=None, t=None, age=None, source=None, label="missing", state="missing") and qv((0.0, 0.0, None))["label"] == "missing" and qv((0.0, 0.0, qn))["bid"] is None
    assert (qv((1.0, 1.1, qn - M(6)))["state"], qv((1.0, 1.1, qn - M(6)))["age"], qv((1.0, 1.1, qn - M(5)))["state"], qv((1.0, 1.1, qn))["label"]) == ("stale", 360, "fresh", "unnamed")
    assert qv((1.0, 1.1, qn, "alpaca, indicative feed")) == dict(bid=1.0, ask=1.1, t=iso(qn), age=0, source="alpaca, indicative feed", label="indicative", state="fresh") and qv((1.0, 1.1, qn - M(9), "indicative"))["state"] == "stale"
    assert [price_kind(x) for x in (None, "x", "Alpaca INDICATIVE", "trade print (replay)", "Black-Scholes model", "OPRA official exchange quote")] == ["unnamed", "unnamed", "indicative", "print", "modelled", "official"]
    assert qv((0.0, 0.05, qn))["bid"] == 0.0 and qv((0.0, 0.05, qn))["state"] == "fresh"                              # a stamped zero bid is a value, not a gap
    ind = lambda now: (lambda e, k: (2.0, 2.1, now, "alpaca indicative") if now <= t0 + M(21) else (1.5, 1.6, now, "alpaca indicative"))
    p = run(drop, quote=ind)["pos"]; assert p["exit_quote_label"] == "indicative" and p["exit_quote_source"] == "alpaca indicative" and p["stop_touch_bid_label"] == "indicative" and p["exit"] == 1.5 and hm_(p["acted_t"]) == "08:52"
    assert p["touch_to_act_s"] == 60 and p["stop_seen_t"] is None and p["available_price_change"] == -0.5                 # acted at the first look after the crossing minute: nothing waited
    # an exit that is not a stop: the stop fields are None with the reason; an expired option: no quote, labelled missing, nothing invented
    p = run(win, quote=lambda now: (lambda e, k: (3.3, 3.4, now) if now >= t0 + M(21) else (2.0, 2.1, now)))["pos"]
    assert p["stop_touch_t"] is None and p["touch_to_act_s"] is None and p["available_price_change"] is None and p["available_price_change_why"] == "the stop was never touched" and p["exit_bid"] == 3.3 and p["exit_ask"] == 3.4
    tr = run(fast, X11); manage(tr, e1, [(e1 - M(1), 99.5, 99.6, 99.4, 99.5, 100)], noq, X11); manage(tr, e2, mon, noq, X11); p = tr["pos"]
    assert tr["state"] == EXIT and (p["exit_bid"], p["exit_ask"], p["exit_quote_t"], p["exit_quote_label"], p["exit_data_age"], p["available_price_change"]) == (None, None, None, "missing", None, None) and "no option quote at the exit" in p["available_price_change_why"], p
    assert (p["exit_price_label"], p["exit_quote_state"], p["exit"]) == ("modelled", "missing", 0.0)                                      # the closing price of an expired option is worked out from the stock price: labelled so
    # no bar shows the crossing (the only bar began before the entry look): the evidence is the last price at the look, and the time is the look
    tr = run(fast, X11); lk = dt.datetime.fromisoformat(tr["pos"]["opened"]) + M(1); manage(tr, lk, [(lk - M(3), 99.2, 99.3, 98.8, 98.9, 100)], q(lk), X11); p = tr["pos"]
    assert tr["state"] == EXIT and p["stop_touch_evidence"] == "last price at the look" and p["stop_touch_t"] == iso(lk) and p["stop_touch_px"] == 98.9 and p["touch_to_act_s"] == 0 and p["available_price_change"] == 0.0, p
    # a fault in the logging is noted and never stops the exit
    tr = run(fast, X11); tr["pos"]["opened"] = "not a time"; manage(tr, lk, [(lk - M(3), 99.2, 99.3, 98.8, 98.9, 100)], q(lk), X11); assert tr["state"] == EXIT and tr["pos"]["exit"] == 2.0 and "exit_log_error" in tr["pos"]
    # LOOK LOGGING: every look leaves one row (the price the decision used, the quote, the levels, the decision, the reason); the track is the same with and without it
    import copy; tr = run(fast, X11); a, b = copy.deepcopy(tr), copy.deepcopy(tr); hold = [(lk - M(2), 100.1, 100.2, 100.0, 100.1, 90), (lk - M(1), 100.3, 100.4, 100.2, 100.3, 100)]; del LOOKS[:]
    manage(a, lk, hold, q(lk), X11); real = globals()["look_rec"]; globals()["look_rec"] = lambda *x: None; manage(b, lk, hold, q(lk), X11); globals()["look_rec"] = real; r = LOOKS[-1]
    assert a == b and a["state"] == ACTIVE and len(LOOKS) == 1 and (r["decision"], r["reason"], r["stock"], r["stop"], r["take"], r["cut"], r["bar_age"], r["size"], r["targets"]) == ("hold", None, 100.3, 99.0, 3.15, 1.05, 60, None, [102.0, 103.0]) and r["wall"].endswith("+00:00") and r["quote"] is not a["pos"].get("quote_seen"), r
    assert (r["sym"], r["track"], r["quote"]["bid"], r["quote"]["ask"], r["quote"]["age"], r["bid_used"], r["bar"][4], r["prev_bar"][4], r["stop_margin"], r["t"]) == ("X", "1.1x", 2.0, 2.1, 30, 2.0, 100.3, 100.1, 1.3, iso(lk)), r
    thru = hold + [(lk, 98.9, 99.0, 98.8, 98.9, 100)]; manage(a, lk + M(1), thru, noq, X11); r = LOOKS[-1]; assert a["state"] == ACTIVE and (r["decision"], r["reason"], r["bid_used"], r["quote"]["state"]) == ("wait", "chart stop", None, "missing"), r
    manage(a, lk + M(2), thru, q(lk + M(2)), X11); r = LOOKS[-1]; assert a["state"] == EXIT and (r["decision"], r["reason"], r["pending"], r["stop_margin"]) == ("exit", "chart stop", "chart stop", -0.1) and len(LOOKS) == 3, r
    look_rec({}, 1, lk, [], None, 1.0, None, None, False); assert "error" in LOOKS[-1] and len(LOOKS) == 4                                # a fault in it leaves an error row and never raises
    json.dumps(LOOKS)                                                                                                                      # every row is plain JSON
    # RECORDS ONLY: every refusal lists ALL the rules that say no, each with its class from the Decision Standard; today's one reason text stays as it is.
    # The market gate AND a contract over both dollar limits: one reason text ("market BEARISH"), three blockers, three classes
    tr = close_day(run(fast, X11, market="BEARISH", quote=lambda now: q(now, 5.0, 5.2)), t0 + M(390)); rf = next(e for e in tr["events"] if e["why"].startswith("entry refused"))
    assert rf["why"] == "entry refused: market BEARISH" and [b["rule"] for b in rf["blockers"]] == ["MARKET_GATE", "COST_FAIL", "RISK_FAIL"] and all(b["evaluated"] for b in rf["blockers"]), rf["blockers"]
    assert rf["first_blocker"] == "MARKET_GATE" and rf["blocker_classes"] == ["configured capital limit", "hard portfolio risk", "strategy rule"] and "$520 over $400" in rf["blockers"][1]["detail"] and "planned loss $260 over $200" in rf["blockers"][2]["detail"]
    assert tr["state"] == REJECTED and tr["events"][-1]["why"] == "market BEARISH" and tr["events"][-1]["blockers"] == rf["blockers"] and rf["ask_label"] == "unnamed"      # the day's final state carries the same list
    tr = run(fast, X11T, market="BEARISH", quote=lambda now: q(now, 5.0, 5.2)); rf = next(e for e in tr["events"] if e["why"].startswith("entry refused"))
    assert [b["rule"] for b in rf["blockers"]] == ["COST_FAIL", "RISK_FAIL"] and rf["first_blocker"] == "COST_FAIL"                              # on the gate-tag track the gate is a tag, not a blocker
    # a wide spread on every contract looked at: one blocker, class execution parameter, each contract in the detail
    tr = run(flat + near + brk, X11, quote=lambda now: q(now, 1.0, 1.4)); rf = next(e for e in tr["events"] if e["why"].startswith("entry refused"))
    assert [b["rule"] for b in rf["blockers"]] == ["SPREAD_FAIL"] and rf["blocker_classes"] == ["execution parameter"] and rf["blockers"][0]["detail"].count("spread 33.3% over 10%") == 3, rf["blockers"]     # the three contracts it looked at
    # no quote at all: the quote rule says no; the spread and the dollar limits could NOT be judged and are listed as not evaluated (never guessed)
    tr = run(flat + near + brk, X11, quote=lambda now: (lambda e, k: None)); rf = next(e for e in tr["events"] if e["why"].startswith("entry refused"))
    assert [(b["rule"], b["evaluated"]) for b in rf["blockers"]] == [("NO_QUOTE", True), ("QUOTE_STALE", False), ("SPREAD_FAIL", False), ("COST_FAIL", False), ("RISK_FAIL", False)] and rf["blocker_classes"] == ["hard operational"], rf["blockers"]
    assert all(b["detail"].startswith("not evaluated: ") for b in rf["blockers"][1:]) and rf["ask_label"] == "missing"
    # an old quote: hard operational; earnings before the expiry: strategy rule; no contract listed; an incomplete plan; the control's window; a touch with no confirmation
    tr = run(flat + near + brk, quote=lambda now: (lambda e, k: (2.0, 2.1, now - M(30)))); rf = next(e for e in tr["events"] if e["why"].startswith("entry refused"))
    assert [(b["rule"], b["class"]) for b in rf["blockers"]] == [("QUOTE_STALE", "hard operational")] and "1800 s old, limit 300 s" in rf["blockers"][0]["detail"], rf["blockers"]
    B = block_list("MIXED", False, None, [dict(exp="2026-12-04", k=100.0, right="C", bid=2.0, ask=2.1, t=t0, codes=["EARNINGS_FAIL"])], t0, 0, X11, 15000)
    assert [(b["rule"], b["class"]) for b in B] == [("EARNINGS_FAIL", "strategy rule")] and [b["rule"] for b in block_list("MIXED", False, None, [], t0, 700, X11, 15000) if b["evaluated"]] == ["NONE_LISTED", "DATA_STALE"]
    e0 = new_track("X", dict(complete=False), CONTROL, t0)["events"][0]; assert [b["rule"] for b in e0["blockers"]] == ["PREP_MISSING", "NO_SOURCE"] and e0["blocker_classes"] == ["hard operational"]
    tr = run(fast); assert tr["state"] == MISSED and tr["events"][-1]["first_blocker"] == "ENTRY_WINDOW" and tr["events"][-1]["blocker_classes"] == ["execution parameter"], tr["events"][-1]
    tr = close_day(run(flat + near + [(t0 + M(15 + i), 99.9, 100.2, 99.9, 99.95, 100) for i in range(5)], X11), t0 + M(390))
    assert tr["state"] == EXPIRED and tr["events"][-1]["first_blocker"] == "CONFIRMATION" and "blockers" not in close_day(run(flat, X11), t0 + M(390))["events"][-1]             # no trigger at all: nothing said no
    assert set(b[0] for b in RULES.values()) == {"hard operational", "hard portfolio risk", "configured capital limit", "strategy rule", "execution parameter"}
    assert safe_blockers("MIXED", False, None, [dict(codes=["SPREAD_FAIL"])], t0, 0, X11, 15000).keys() == {"blockers_error"}                    # a fault in the recording is written down, never raised
    # every option price carries the kind of its source: at the contract check, at READY, at the entry (bid, ask and quote time at the fill), on the twin
    src = lambda now: (lambda e, k: (2.0, 2.1, now, "alpaca indicative")); tr = run(fast, X11, quote=src); p = tr["pos"]
    assert (p["entry_bid"], p["entry_ask"], p["entry_quote_label"], p["entry_quote_source"], p["entry_quote_t"]) == (2.0, 2.1, "indicative", "alpaca indicative", p["opened"]) and tr["times"]["ask_first_label"] == "indicative", p
    assert [(e.get("quote_label"), e.get("quote_source")) for e in tr["events"] if e["to"] == READY or "contract check" in e["why"]] == [("indicative", "alpaca indicative")] * 2
    assert run(fast, X11)["pos"]["entry_quote_label"] == "unnamed" and run(fast, X11, quote=lambda now: (lambda e, k: (2.0, 2.1, now, "trade print (replay)")))["pos"]["entry_quote_label"] == "print"
    # RECORDS ONLY: the parts of the confirmation, each on its own (close, VWAP side, volume, first bar), with the values. confirm() still decides:
    # a bar confirms there exactly when no part has failed here
    lowv = flat + near + [(t0 + M(15 + i), 99.9, 100.2, 99.9, 100.1, 100) for i in range(5)]                  # closes through the trigger, on ordinary volume
    high = [(t0 + M(i), 103.0, 103.1, 102.9, 103.0, 100) for i in range(10)] + [(t0 + M(10 + i), 100.5, 100.6, 100.1, 100.2, 900) for i in range(5)]   # falls to just over the trigger: under the day's VWAP
    for bars_, R_ in ((win, CONTROL), (win, X11), (fast, X11), (gapd, X11), (gapd, CONTROL), (lowv, X11), (high, X11), (late, X11), (wob, CONTROL)):
        for n in range(5, len(bars_) + 1):
            now_ = bars_[n - 1][0] + M(1); b5 = agg(bars_[:n], 5); rows = confirm_parts(b5, m, now_, R_); hit_ = confirm(b5, m, now_, R_)[1]
            mine = next((x["t"] for x in rows if not x["failed"]), None); assert mine == (None if hit_ is None else b5[hit_][0].isoformat(timespec="minutes")), (n, mine, hit_)
    x = confirm_parts(agg(lowv, 5), m, t0 + M(20), X11)[-1]
    assert x["failed"] == ["volume"] and x["parts"] == dict(close="passed", vwap="passed", volume="failed", first_bar="passed") and (x["close"], x["trigger"], x["volume"], x["reference"], x["factor"]) == (100.1, 100.0, 500, 500.0, 1.2), x
    x = confirm_parts(agg(high, 5), m, t0 + M(15), X11); assert [r["failed"] for r in x] == [["vwap", "first_bar"], ["vwap", "volume"], ["vwap"]] and x[2]["vwap"] > x[2]["close"] > 100 and x[0]["parts"]["volume"].startswith("not evaluated: no earlier bar"), x
    assert confirm_parts(agg(gapd, 5), m, t0 + M(5), CONTROL)[0]["parts"]["first_bar"] == "not evaluated: this rule set has no first-bar restriction"
    # a day that ends with a touch and no confirmation says which part failed: the close · the volume · the VWAP side · the first bar; the day's tally is on the record
    def day_end(bars_, R_=X11): e = close_day(run(bars_, R_), t0 + M(390))["events"][-1]; return e["blockers"][0]["failed"], e["blockers"][0]["parts"], e["confirmation"]
    f, P_, C_ = day_end(flat + near + [(t0 + M(15 + i), 99.9, 100.2, 99.9, 99.95, 100) for i in range(5)])
    assert f == ["close"] and P_["close"] == "failed" and P_["volume"].startswith("not evaluated: no 5-minute bar closed") and C_["through"] == [] and C_["through_n"] == 0 and C_["nearest"] == dict(t=iso(t0 + M(15))[:16] + "-06:00", close=99.95, short_by=0.05) and (C_["trigger"], C_["factor"]) == (100.0, 1.2) and C_["day_failed"] == ["close"], (f, P_, C_)
    f, P_, C_ = day_end(lowv); assert f == ["volume"] and P_["close"] == "passed" and P_["vwap"] == "passed" and len(C_["through"]) == 1 and C_["bars"] == 4 and C_["close_failed"] == 3 and C_["failed_together"] == {"volume": 1} and C_["best"][11:16] == "08:45" and C_["confirmed"] is None, (f, C_)
    f, P_, C_ = day_end(high); assert f == ["vwap"] and P_["volume"] == "passed" and [len(r["failed"]) for r in C_["through"]] == [2, 2, 1] and C_["failed_together"] == {"vwap + first_bar": 1, "vwap + volume": 1, "vwap": 1} and C_["best"][11:16] == "08:40", (f, C_)       # three bars closed through the trigger; the best one (one failed part) says why the day did not confirm
    f, P_, C_ = day_end(gapd); assert f == ["first_bar"] and P_["first_bar"] == "failed" and P_["close"] == "passed", (f, P_)
    # the entry, a refusal and the control's MISSED carry the parts of the confirming bar and what the look saw; the tally is JSON
    tr = run(fast, X11); cf = next(e for e in tr["events"] if e["to"] == NOW)["confirmation"]
    assert cf["result"] == "INSIDE" and cf["bar"]["failed"] == [] and cf["bar"]["parts"]["volume"] == "passed" and cf["still_through"] == "passed" and cf["window"].startswith("not evaluated: this rule set has no entry window") and json.dumps(tr["confirm"]), cf
    assert tr["confirm"]["confirmed"] == cf["bar"]["t"] and tr["confirm"]["through_n"] == 1 and len(json.dumps(run(win + [(t0 + M(21 + i), 100.4, 100.5, 100.3, 100.4, 100) for i in range(60)], X11T, market="BEARISH", quote=lambda now: q(now, 5.0, 5.2))["confirm"])) < 1500   # after a bar confirmed the tally stops growing
    tr = run(fast); assert tr["events"][-1]["confirmation"]["window"] == "failed" and tr["events"][-1]["confirmation"]["result"] == "PAST"
    rf = next(e for e in run(fast, X11, market="BEARISH")["events"] if e["why"].startswith("entry refused")); assert rf["confirmation"]["bar"]["failed"] == [] and rf["first_blocker"] == "MARKET_GATE"
    assert confirm_day(None)[1] == [] and confirm_day(None)[0]["close"].startswith("not evaluated: the confirmation was never judged") and "confirm_error" in confirm_note({}, [], m, t0, X11, "WAITING", 0)
    print("v1x ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]: selftest()
