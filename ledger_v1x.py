#!/usr/bin/env python3
"""Version 1 lifecycle engine (experimental track "v1x"). PAPER ONLY. It sends no message and places no order.
The control (ledger_v1.py, rules v1.0) is not changed by this file. The same engine can run the control's rules, so both tracks are
described in the same words:

  WATCH   a plan exists for the day (complete, with a source)
  WAIT    price is near the trigger; the option contract is chosen and quoted BEFORE the trigger
  READY   everything except the trigger is in place: contract eligible, quote fresh, market state allows it
  NOW     the entry condition is met -> paper fill at the ask
  ACTIVE  the paper position is open and watched every step
  EXIT    closed, with a reason and a result

A day that does not end in EXIT ends in exactly one of:
  MISSED    an EXECUTION failure: the entry condition could not be met in time (gap past the window, ran past it, no retest, stale data)
  REJECTED  a DELIBERATE decision: the trigger came but a rule said no (market state, contract cost, spread, earnings, risk)
  EXPIRED   no trigger that day: nothing to take

Pure functions only (no network, no clock): the live loop or a replay passes in bars, the market state and quotes.
Self-test: python3 ledger_v1x.py test"""
import datetime as dt, sys

WATCH, WAIT, READY, NOW, ACTIVE, EXIT, MISSED, REJECTED, EXPIRED = "WATCH", "WAIT", "READY", "NOW", "ACTIVE", "EXIT", "MISSED", "REJECTED", "EXPIRED"
FINAL = (EXIT, MISSED, REJECTED, EXPIRED); FEE = 0.66
M = lambda n: dt.timedelta(minutes=n)

# The control's rules, in engine terms (ledger_v1.py v1.0). An experimental track is a copy of this dict with named changes.
CONTROL = dict(name="1.0-control", bar=5, first_check=(8, 35), last_entry=(15, 0), vol_x=1.2, window_atr=0.25, entry="confirm_close", missed_final=True,
               wait_atr=2.0, ready_atr=0.5, dte=(3, 9), strike_at="spot", max_cost=400.0, max_loss=200.0, max_loss_pct=0.02, max_spread=0.10,
               quote_max_age=300, exit="premium", take=1.5, cut=0.5, flat_by=None, skip_first_bar=False, precheck=False)

# Experimental track 1.1x, from the independent review of 2026-12-03 (thesis/secondlook/v1). Each line is one named change:
#   precheck        a plan is followed only when its contract can be bought under the SAME dollar limits (known before the trigger)
#   strike_at       the contract is chosen at the trigger price, so it is known and quoted before the trigger
#   skip_first_bar  the 08:30 bar cannot confirm (it has no volume test and its breaks were the worst); a gap open waits for a later bar
#   window_atr None the distance past the trigger is RECORDED as a tag, not used as a gate (every distance band tested equal to chance,
#                   and the 0.25 ATR window is smaller than one normal bar); so a break is taken when everything else is READY
# The dollar limits, the market gate, the contract rules and the exits are the control's. This track is silent and on paper.
# What the evidence expects from it: trades, at about the cost of trading (-7% of premium each). It exists to prove the engine and to
# collect a forward record, not because an edge was found.
X11 = dict(CONTROL, name="1.1x", strike_at="trigger", precheck=True, skip_first_bar=True, window_atr=None, missed_final=False)
BANDS = ((0.25, "0-0.25"), (1.0, "0.25-1"), (2.0, "1-2"), (4.0, "2-4"), (1e9, "over 4"))
band = lambda d: next(lab for hi, lab in BANDS if d <= hi)


def agg(b1, n):
    """1-minute bars -> n-minute bars on clock buckets."""
    if n == 1: return list(b1)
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
    WAITING: no confirmed break (or price is back through the level) · INSIDE: confirmed and the last close is inside the window · PAST: beyond it."""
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


def retest(b1, bs, m, now, R):
    """Break, retest and hold: after a confirmed break on R['bar']-minute bars, a later 1-minute bar that comes back into the window
    (its low for calls, its high for puts, inside trigger..edge or through the level) and CLOSES beyond the trigger. -> (code, index)"""
    sg = 1 if m["direction"] == "CALLS" else -1; code, hit = confirm(bs, m, now, R)
    if hit is None: return "WAITING", None
    edge = m["trigger"] + sg * (R["window_atr"] or 0.25) * m["atr"]; t_break = bs[hit][0] + M(R["bar"])
    for i, b in enumerate(b1):
        if b[0] < t_break or b[0] + M(1) > now: continue
        back = b[3] if sg > 0 else b[2]
        if sg * (back - edge) <= 0 and sg * (b[4] - m["trigger"]) > 0:
            return ("INSIDE", i) if b[0] + M(1) == now else ("WAITING", hit)           # only the bar that just closed can be acted on
    return "BROKE", hit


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
    (R['strike_at'] == 'trigger') or at the stock price. -> (contract or None, [every candidate with its codes])"""
    right = "C" if m["direction"] == "CALLS" else "P"; ref = m["trigger"] if R["strike_at"] == "trigger" else spot; seen = []
    for e in sorted({e for e, _ in chain}):
        dte = (dt.date.fromisoformat(e) - today).days
        if not R["dte"][0] <= dte <= R["dte"][1]: continue
        ks = sorted({k for x, k in chain if x == e}); atm = min(ks, key=lambda k: abs(k - ref)); i = ks.index(atm)
        itm = ks[i - 1] if right == "C" and i > 0 else ks[i + 1] if right == "P" and i + 1 < len(ks) else None
        for k in [atm] + ([itm] if itm is not None else []):
            q = quote(e, k); o = dict(exp=e, k=k, right=right, bid=q[0] if q else None, ask=q[1] if q else None, t=q[2] if q else None)
            o["codes"] = contract_codes(o, earn, today, equity, R); seen.append(o)
            if not o["codes"]: return o, seen
    return None, seen


def blocked(market, direction):
    return market == "CHOPPY" or (market == "BEARISH" and direction == "CALLS") or (market == "BULLISH" and direction == "PUTS")


def new_track(sym, plan, R, now):
    ok = bool(plan.get("complete") and plan.get("source"))
    tr = dict(sym=sym, rules=R["name"], state=WATCH if ok else REJECTED, plan=plan["m15"] if ok else None, events=[], pos=None, contract=None, times={})
    ev(tr, None, tr["state"], now, "plan ready" if ok else "no complete plan or no source")
    return tr


def ev(tr, a, b, now, why, **data):
    tr["events"].append(dict(t=now.isoformat(timespec="seconds"), frm=a, to=b, why=why, **data)); tr["state"] = b


def step(tr, now, b1, market, chain, quote, earn, equity, R):
    """One pass for one stock. b1 = today's 1-minute bars up to now (bar start times). Mutates and returns tr."""
    if tr["state"] in FINAL or not b1: return tr
    m = tr["plan"]; sg = 1 if m["direction"] == "CALLS" else -1; last = b1[-1][4]; st = tr["state"]; T = tr["times"]
    data_age = (now - b1[-1][0] - M(1)).total_seconds()
    if st == ACTIVE: return manage(tr, now, b1, quote, R)
    dist = sg * (m["trigger"] - last) / m["atr"]                              # ATRs still to go; negative = beyond the trigger
    touched = any(sg * ((b[2] if sg > 0 else b[3]) - m["trigger"]) > 0 for b in b1)
    if touched and "touch" not in T: T["touch"] = next(b[0] for b in b1 if sg * ((b[2] if sg > 0 else b[3]) - m["trigger"]) > 0).isoformat(timespec="minutes")
    if R["precheck"] and "precheck" not in T and (now.hour, now.minute) >= (8, 31):
        c0, seen0 = preselect(m, chain, quote, earn, now.date(), equity, R, last)        # can this plan be bought at all, under the same limits?
        quoted = [o for o in seen0 if o.get("ask")]
        if c0 or quoted or (now.hour, now.minute) >= (8, 45):
            T["precheck"] = "ok" if c0 else "no contract under the rules: " + ",".join(sorted({x for o in seen0 for x in o["codes"]}) or ["NONE_LISTED"])
            if not c0: ev(tr, st, REJECTED, now, "not tradable today — " + T["precheck"], cheapest=min((round(o["ask"] * 100) for o in quoted), default=None)); return tr
    if st == WATCH and (dist <= R["wait_atr"] or touched):
        ev(tr, WATCH, WAIT, now, f"price is {max(dist, 0):.1f} ATR from the trigger"); st = WAIT
    if st in (WAIT, READY):
        c, seen = preselect(m, chain, quote, earn, now.date(), equity, R, last); tr["contract"] = c; tr["candidates"] = seen
        fresh = bool(c and c.get("t") and (now - c["t"]).total_seconds() <= R["quote_max_age"]) and data_age <= 600
        gate = blocked(market, m["direction"])
        why_not = ("market " + str(market)) if gate else ("no eligible contract: " + ",".join(sorted({x for o in seen for x in o["codes"]}) or ["NONE_LISTED"])) if not c else "quote is stale" if not fresh else None
        ready = why_not is None and dist <= (R["wait_atr"] if st == READY else R["ready_atr"])     # once READY it stays READY until price leaves the WAIT zone: no flapping
        if st == WAIT and ready: ev(tr, WAIT, READY, now, "contract eligible, quote fresh, market allows it", occ=occ(tr["sym"], c), ask=c["ask"]); st = READY; T.setdefault("ready", now.isoformat(timespec="seconds"))
        elif st == READY and not ready: ev(tr, READY, WAIT, now, why_not or "price moved away from the trigger"); st = WAIT
        if (now.hour, now.minute) < R["first_check"] or (now.hour, now.minute) >= R["last_entry"]: return tr
        bs = agg(b1, R["bar"])
        code, i = retest(b1, bs, m, now, R) if R["entry"] == "retest" else confirm(bs, m, now, R)
        if code in ("INSIDE", "PAST", "BROKE") and "signal" not in T: T["signal"] = now.isoformat(timespec="seconds")
        if code == "INSIDE":
            if st == READY:
                tr["pos"] = dict(exp=c["exp"], k=c["k"], right=c["right"], fill=c["ask"], stop=m["stop"], target=m["targets"][0], opened=now.isoformat(timespec="seconds"),
                                 take=round(c["ask"] * R["take"], 2), cut=round(c["ask"] * R["cut"], 2), quote_age=round((now - c["t"]).total_seconds()), data_age=round(data_age), best=c["bid"], worst=c["bid"])
                past = round(sg * (last - m["trigger"]) / m["atr"], 2); tr["pos"].update(past_atr=past, band=band(past), stock_in=last, stock_for_take=round(last + sg * c["ask"], 2))
                ev(tr, READY, NOW, now, "entry condition met", fill=c["ask"], cost=round(c["ask"] * 100), stock=last, band=band(past)); ev(tr, NOW, ACTIVE, now, "paper position open")
            elif "rejected" not in T:                                         # the trigger came and a rule said no: a deliberate decision, logged once
                T["rejected"] = why_not or "not ready"; tr["events"].append(dict(t=now.isoformat(timespec="seconds"), frm=st, to=st, why="entry refused: " + T["rejected"]))
        elif code == "PAST" and R["missed_final"] and not gate:
            gap = sg * (b1[0][1] - m["trigger"]) > R["window_atr"] * m["atr"]
            ev(tr, st, MISSED, now, "opened beyond the entry window (gap)" if gap else "ran past the entry window before a bar closed inside it", stock=last)
    return tr


def manage(tr, now, b1, quote, R):
    p = tr["pos"]; sg = 1 if p["right"] == "C" else -1; spot = b1[-1][4]; q = quote(p["exp"], p["k"]); bid = q[0] if q else None
    if bid: p["best"] = max(p["best"] or 0, bid); p["worst"] = min(p["worst"] or 9e9, bid)
    why = None
    if sg * (spot - p["stop"]) <= 0: why = "chart stop"
    elif R["exit"] == "levels" and sg * (spot - p["target"]) >= 0: why = "stock target reached"
    elif R["exit"] == "premium" and bid and bid >= p["take"]: why = "premium target"
    elif bid and bid <= p["cut"]: why = "premium stop"
    elif R["flat_by"] and (now.hour, now.minute) >= R["flat_by"]: why = "end of day"
    elif now.date().isoformat() >= p["exp"] and (now.hour, now.minute) >= (14, 45): why = "expiry day"
    if why:
        px = bid or 0.0; p.update(exit=px, closed=now.isoformat(timespec="seconds"), pl=round((px - p["fill"]) * 100 - 2 * FEE, 2))
        ev(tr, ACTIVE, EXIT, now, why, exit=px, pl=p["pl"], stock=spot)
    return tr


def close_day(tr, now):
    """End of the session: a track that never got a trigger is EXPIRED; a refused entry is REJECTED; a break with no valid entry is MISSED."""
    if tr["state"] in FINAL or tr["state"] == ACTIVE: return tr
    T = tr["times"]
    if T.get("rejected") == "quote is stale": ev(tr, tr["state"], MISSED, now, "the break came but the option quote was stale (data)")
    elif "rejected" in T: ev(tr, tr["state"], REJECTED, now, T["rejected"])
    elif "signal" in T: ev(tr, tr["state"], MISSED, now, "the break came but no valid entry followed (no retest, or back through the level)")
    else: ev(tr, tr["state"], EXPIRED, now, "no trigger today" + ("" if "touch" not in T else " (price touched the level but the break was not confirmed)"))
    return tr


def live_tick(st, plans, market, now, equity, bars_fn, chain_fn, quote_fn, record, R):
    """The live wrapper: one call a minute from the control's loop, AFTER the control has done its own work. It keeps its own state in
    st['v1x'] (never the control's), writes each state change with record(), and sends nothing.
    bars_fn(sym, fine) -> today's regular-session bars (5-minute when fine is False, 1-minute when True): only stocks that are near
    the trigger or in a position are read at 1 minute, so a quiet day costs no extra requests.
    chain_fn(sym, right) -> [(expiry, strike)] (kept for the day); quote_fn(sym, expiry, strike, right) -> (bid, ask, time) or None."""
    day = now.date().isoformat(); S = st.setdefault("v1x", {})
    if S.get("day") != day:
        S.update(day=day, tracks={}, chains={}); S.setdefault("open", {})
    def one(sym, tr, plan_m15, earn):
        right = "C" if plan_m15["direction"] == "CALLS" else "P"; fine = tr["state"] in (WAIT, READY, ACTIVE)
        b = bars_fn(sym, fine)
        if not b: return
        if not fine: b = [x for x in b]                                 # 5-minute bars are enough to see the approach; step() only needs the last close here
        if tr["state"] in (WAIT, READY) and sym not in S["chains"]: S["chains"][sym] = chain_fn(sym, right)
        n = len(tr["events"])
        step(tr, now, b, market, [tuple(x) for x in S["chains"].get(sym, [])], lambda e, k: quote_fn(sym, e, k, right), earn, equity, R)
        if (now.hour, now.minute) >= (15, 0): close_day(tr, now)
        for e in tr["events"][n:]: record(dict(kind="v1x", track=R["name"], sym=sym, day=tr.get("day", day), event=e, plan=plan_m15, pos=tr["pos"], times=tr["times"]))
    for sym, tr in list(S["open"].items()):                              # positions carried from an earlier day
        one(sym, tr, tr["plan"], None)
        if tr["state"] == EXIT: S["open"].pop(sym)
    for sym, p in plans.items():
        if sym in S["open"]: continue
        tr = S["tracks"].get(sym)
        if tr is None:
            tr = S["tracks"][sym] = new_track(sym, p, R, now); tr["day"] = day
            record(dict(kind="v1x", track=R["name"], sym=sym, day=day, event=tr["events"][0], plan=tr["plan"], pos=None, times={}))
        if tr["state"] in FINAL: continue
        one(sym, tr, tr["plan"], (p.get("daily") or {}).get("earnings"))
        if tr["state"] == ACTIVE and (now.hour, now.minute) >= (15, 0): S["open"][sym] = tr
    for tr in list(S["tracks"].values()) + list(S["open"].values()):       # the state file is JSON: no datetime objects, no bulky candidate lists
        tr.pop("candidates", None)
        if tr.get("contract") and not isinstance(tr["contract"].get("t"), (str, type(None))): tr["contract"] = dict(tr["contract"], t=tr["contract"]["t"].isoformat())
    return S


def occ(sym, c): return f"{sym}{dt.date.fromisoformat(c['exp']):%y%m%d}{c['right']}{int(round(c['k'] * 1000)):08d}"


def selftest():
    import ledger_v1 as L
    CT = L.CT; t0 = dt.datetime(2026, 12, 1, 8, 30, tzinfo=CT); day = t0.date()
    m = dict(direction="CALLS", trigger=100.0, atr=1.0, stop=99.0, targets=[102.0, 103.0], chase=100.25); plan = dict(complete=True, source=dict(type="level"), m15=m)
    flat = [(t0 + M(i), 98.0, 98.1, 97.9, 98.0, 100) for i in range(10)]
    near = [(t0 + M(10 + i), 99.6, 99.8, 99.5, 99.7, 100) for i in range(5)]
    brk = [(t0 + M(15 + i), 99.9, 100.2, 99.9, 100.1 + 0.02 * i, 500) for i in range(5)]
    chain = [("2026-12-04", 99.0), ("2026-12-04", 100.0), ("2026-12-04", 101.0)]
    def q(now, bid=2.0, ask=2.1): return lambda e, k: (bid, ask, now - dt.timedelta(seconds=30))
    def run(bars, R=CONTROL, market="MIXED", quote=q, upto=None):
        tr = new_track("X", plan, R, t0 - M(90))
        for n in range(1, len(bars) + 1):
            now = bars[n - 1][0] + M(1); step(tr, now, bars[:n], market, chain, quote(now), None, 15000, R)
        return tr
    # parity with the live code: the same confirmation answer on every close of the made-up day
    b1 = flat + near + brk + [(t0 + M(20 + i), 100.3, 100.9, 100.2, 100.8, 400) for i in range(5)]
    for n in range(5, len(b1) + 1, 5):
        now = b1[n - 1][0] + M(1); mine = confirm(agg(b1[:n], 5), m, now, CONTROL)[0]; live = L.trigger_state(agg(b1[:n], 5), dict(m15=m), now)[0]
        assert live == {"WAITING": "TRIGGER_WAITING", "INSIDE": "TRIGGER_CONFIRMED", "PAST": "CHASE_EXCEEDED"}[mine], (n, mine, live)
    o = dict(exp="2026-12-04", k=100, bid=1.5, ask=1.6); assert contract_codes(o, None, day, 12000, CONTROL) == L.contract_codes(dict(o, right="C"), None, day, 12000) == []
    o = dict(exp="2026-12-04", k=100, bid=4.4, ask=4.5); assert contract_codes(o, None, day, 12000, CONTROL) == L.contract_codes(dict(o, right="C"), None, day, 12000) == ["COST_FAIL", "RISK_FAIL"]
    # the whole lifecycle: WATCH -> WAIT -> READY -> NOW -> ACTIVE -> EXIT
    win = flat + near + brk + [(t0 + M(20), 100.2, 100.5, 100.1, 100.4, 300)]
    tr = run(win, quote=lambda now: (lambda e, k: (3.3, 3.4, now) if now >= t0 + M(21) else (2.0, 2.1, now)))
    assert [e["to"] for e in tr["events"] if e["frm"] != e["to"]] == [WATCH, WAIT, READY, NOW, ACTIVE, EXIT], [(e["frm"], e["to"], e["why"]) for e in tr["events"]]
    assert tr["pos"]["fill"] == 2.1 and tr["events"][-1]["why"] == "premium target" and tr["pos"]["pl"] == round((3.3 - 2.1) * 100 - 1.32, 2) and tr["pos"]["quote_age"] == 0
    assert tr["contract"]["k"] == 100.0 and tr["times"]["touch"] and tr["times"]["ready"] < tr["pos"]["opened"]          # the contract was chosen before the entry
    # MISSED = execution: the confirming bar closes past the window
    fast = flat + near + [(t0 + M(15 + i), 100.0, 100.9, 100.0, 100.5 + 0.1 * i, 900) for i in range(5)]
    tr = close_day(run(fast), t0 + M(390)); assert tr["state"] == MISSED and "ran past" in tr["events"][-1]["why"]
    gapd = [(t0 + M(i), 101.0, 101.2, 100.9, 101.1, 500) for i in range(6)]
    tr = close_day(run(gapd), t0 + M(390)); assert tr["state"] == MISSED and "gap" in tr["events"][-1]["why"]
    # REJECTED = deliberate: the same good break with the market against it, or with a contract over the limit
    tr = close_day(run(flat + near + brk, market="BEARISH"), t0 + M(390)); assert tr["state"] == REJECTED and "market BEARISH" in tr["events"][-1]["why"]
    tr = close_day(run(flat + near + brk, quote=lambda now: q(now, 5.0, 5.2)), t0 + M(390)); assert tr["state"] == REJECTED and "COST_FAIL" in tr["events"][-1]["why"]
    assert any(e["why"].startswith("entry refused") for e in tr["events"]) and all(e["to"] != NOW for e in tr["events"])
    # EXPIRED = nothing to take; and a stale quote can never become an entry
    tr = close_day(run(flat), t0 + M(390)); assert tr["state"] == EXPIRED and all(e["to"] not in (READY, NOW) for e in tr["events"])
    tr = close_day(run(flat + near + brk, quote=lambda now: (lambda e, k: (2.0, 2.1, now - M(30)))), t0 + M(390)); assert tr["state"] == MISSED and "stale" in tr["events"][-1]["why"]
    # track 1.1x: a strong break far past the old window is TAKEN and tagged with its distance band; a contract over the limit is refused at the pre-check
    tr = run(fast, X11); assert tr["state"] == ACTIVE and tr["pos"]["band"] == "0.25-1" and tr["pos"]["stock_for_take"] == round(tr["pos"]["stock_in"] + 2.1, 2), tr["events"][-1]
    tr = run(fast, X11, quote=lambda now: q(now, 5.0, 5.2)); assert tr["state"] == REJECTED and tr["events"][-1]["why"].startswith("not tradable today") and tr["events"][-1]["cheapest"] == 520 and tr["events"][-1]["t"][11:16] == "08:31"
    tr = close_day(run(gapd, X11), t0 + M(390)); assert tr["state"] != MISSED and all(e["to"] != NOW for e in tr["events"] if e["t"][11:16] <= "08:35")    # the 08:30 bar cannot confirm; a gap waits
    late = gapd + [(t0 + M(6 + i), 101.1, 101.6, 101.0, 101.5, 900) for i in range(4)]
    tr = run(late, X11); assert tr["state"] == ACTIVE and tr["pos"]["opened"][11:16] == "08:40" and tr["pos"]["band"] == "1-2", [(e["t"][11:16], e["to"], e["why"]) for e in tr["events"]]
    # break, retest and hold: no entry on the break itself; entry on the 1-minute bar that comes back to the level and closes above it
    RT = dict(CONTROL, name="x-retest", entry="retest", missed_final=False, strike_at="trigger")
    back = flat + near + [(t0 + M(15 + i), 100.0, 100.9, 100.0, 100.5 + 0.1 * i, 900) for i in range(5)] + [(t0 + M(20), 100.8, 100.9, 100.6, 100.7, 300), (t0 + M(21), 100.7, 100.7, 100.1, 100.3, 300)]
    tr = run(back, RT); assert tr["state"] == ACTIVE and tr["pos"]["opened"][11:16] == "08:52", (tr["state"], [(e["t"][11:16], e["to"], e["why"]) for e in tr["events"]])
    tr = close_day(run(back[:-1], RT), t0 + M(390)); assert tr["state"] == MISSED and "no retest" in tr["events"][-1]["why"]
    # exits by stock levels: out at the stock target, not at a premium number
    LV = dict(CONTROL, name="x-levels", exit="levels")
    tr = run(win + [(t0 + M(21), 100.4, 102.1, 100.4, 102.0, 300)], LV, quote=lambda now: q(now, 2.0, 2.1)); assert tr["state"] == EXIT and tr["events"][-1]["why"] == "stock target reached"
    tr = run(win + [(t0 + M(21), 100.4, 100.4, 98.8, 98.9, 300)], LV); assert tr["state"] == EXIT and tr["events"][-1]["why"] == "chart stop"
    wob = flat + near + [(t0 + M(15 + i), 99.6, 99.7, 98.9 if i % 2 else 99.6, 99.0 if i % 2 else 99.7, 100) for i in range(8)]     # price wobbles 0.3 .. 1.0 ATR under the trigger
    tr = run(wob); assert sum(1 for e in tr["events"] if e["to"] == READY) == 1 and tr["state"] == READY, [(e["to"], e["why"]) for e in tr["events"]]
    assert new_track("X", dict(complete=False), CONTROL, t0)["state"] == REJECTED
    # the live wrapper: its own state, one record for each state change, 1-minute bars only when near the trigger, nothing sent
    st = {}; rec = []; asked = []
    def bars_fn(sym, fine): asked.append(fine); return win[:bars_fn.n]
    for n in range(1, len(win) + 1):
        bars_fn.n = n; now = win[n - 1][0] + M(1)
        live_tick(st, {"X": plan}, "MIXED", now, 15000, bars_fn, lambda s_, r_: chain, lambda s_, e, k, r_: (3.3, 3.4, now) if now >= t0 + M(21) else (2.0, 2.1, now), rec.append, CONTROL)
    seq = [r["event"]["to"] for r in rec if r["event"]["frm"] != r["event"]["to"]]
    assert seq == [WATCH, WAIT, READY, NOW, ACTIVE, EXIT] and all(r["kind"] == "v1x" and r["track"] == "1.0-control" for r in rec), seq
    assert asked[0] is False and asked[-1] is True and set(st) == {"v1x"} and st["v1x"]["tracks"]["X"]["pos"]["pl"] > 0
    live_tick(st, {"X": plan}, "MIXED", win[-1][0] + M(2), 15000, bars_fn, None, None, rec.append, CONTROL); assert len(rec) == len(seq)       # a finished track is left alone
    import json; json.dumps(st); json.dumps(rec, default=str)                                                                              # state and records are JSON-safe
    print("v1x ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]: selftest()
