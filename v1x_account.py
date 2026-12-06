#!/usr/bin/env python3
"""A capital-limited PAPER account for the 1.1x tracks (the owner, 2026-12-05: "a separate capital-constrained paper portfolio
starting with $15,000. Enforce available cash, position sizing and portfolio risk limits. Continue recording unrestricted
eligible signals separately for research purposes.").

A pure READER. It is not part of the live engine and changes nothing there: the research track (1.1x-research) keeps recording
every eligible signal with no dollar limit; this file replays those records through ONE account and says, for every signal,
taken or rejected and by which limit. The same records always give the same ledger (no clock, no random number).

The limits are not new numbers. They are read from the code that already holds them:
  one contract a signal        Version 1 buys 1 contract ("BUY: 1x"); a larger size would be the owner's decision
  ticket                       ledger_v1.MAX_COST       one contract costs at most $400
  planned loss of one trade    ledger_v1.MAX_LOSS and MAX_LOSS_PCT: half the premium (the -50% cut) at most $200 and 2% of equity
  total open risk              trade_manager.OPEN_RISK_PCT: the planned loss of all open positions at most 5% of equity
                               (today that number is the trade manager's ALERT line for real options; here it is a hard limit)
  one position a stock         a second signal in a stock that is still held is rejected
  cash                         cost + fee must be in cash (with the limits above this one cannot be the first to bind)
  fee                          ledger_v1.FEE a contract a side
Equity = cash + open positions AT COST (the records hold no closing price for an open position).

  python3 v1x_account.py [records file] [output folder]     default: the tracks' own records file, output beside it
  python3 v1x_account.py test
Output: v1x_account_ledger.jsonl (one line a signal, one a close), v1x_account_equity.csv (one line a day), v1x_account_summary.json"""
import csv, datetime as dt, json, os, sys
START, TRACK, CONTRACTS = 15000.0, "1.1x-research", 1


def limits():
    import ledger_v1 as V
    from trade_manager import OPEN_RISK_PCT
    return dict(max_cost=V.MAX_COST, max_loss=V.MAX_LOSS, max_loss_pct=V.MAX_LOSS_PCT, open_risk_pct=OPEN_RISK_PCT, fee=V.FEE)


def replay(records, start=START, track=TRACK, lim=None):
    """-> (rows, days, summary). rows: every entry signal of the track (taken / rejected + the limits that said no) and every close."""
    lim = lim or limits(); cash = start; held = {}; rows = []; fee = lim["fee"] * CONTRACTS; r2 = lambda x: round(x, 2)
    sig = [(dt.datetime.fromisoformat(r["event"]["t"]), i, r) for i, r in enumerate(records)
           if r.get("kind") == "v1x" and r.get("track") == track and r.get("sym") and (r.get("event") or {}).get("to") in ("NOW", "EXIT")]
    all_days = sorted({(r.get("event") or {}).get("t", "")[:10] for r in records if r.get("kind") == "v1x" and (r.get("event") or {}).get("t")})
    eq = lambda: cash + sum(p["cost"] for p in held.values()); risk_open = lambda: sum(p["risk"] for p in held.values()); marks = {}
    def mark(day): marks[day] = dict(day=day, cash=r2(cash), open_at_cost=r2(eq() - cash), equity=r2(eq()), open_positions=len(held), open_risk=r2(risk_open()))
    for t, i, r in sorted(sig, key=lambda x: (x[0], x[1])):
        e, p, sym, day = r["event"], r["pos"], r["sym"], r["event"]["t"][:10]
        for d in all_days:
            if d < day and d not in marks: mark(d)                                # the days before this event end as they stand
        base = dict(t=e["t"], sym=sym, contract=f"{p['exp']} {p['k']:g}{p['right']}", signal_day=r.get("day"))
        if e["to"] == "NOW":
            cost = p["fill"] * 100 * CONTRACTS; risk = cost / 2; equity = eq(); no = []
            if sym in held: no.append("one position a stock: " + sym + " is still held")
            if p["fill"] * 100 > lim["max_cost"]: no.append(f"ticket: one contract ${p['fill'] * 100:,.0f} is over ${lim['max_cost']:,.0f}")
            if risk > min(lim["max_loss"], lim["max_loss_pct"] * equity): no.append(f"trade risk: planned loss ${risk:,.0f} is over ${min(lim['max_loss'], lim['max_loss_pct'] * equity):,.0f}")
            if risk_open() + risk > lim["open_risk_pct"] * equity: no.append(f"open risk: ${risk_open() + risk:,.0f} would be over {100 * lim['open_risk_pct']:g}% of equity (${lim['open_risk_pct'] * equity:,.0f})")
            if cost + fee > cash: no.append(f"cash: ${cost + fee:,.2f} needed, ${cash:,.2f} on hand")
            if not no: cash -= cost + fee; held[sym] = dict(day=r.get("day"), fill=p["fill"], cost=cost, risk=risk)
            rows.append(dict(base, action="rejected" if no else "taken", limits=no, contracts=0 if no else CONTRACTS, fill=p["fill"], cost=r2(cost), cash_after=r2(cash), equity_after=r2(eq()), open_risk_after=r2(risk_open())))
        else:
            h = held.get(sym); mine = h is not None and h["day"] == r.get("day") and h["fill"] == p["fill"]
            if mine:
                del held[sym]; cash += e["exit"] * 100 * CONTRACTS - fee; pl = (e["exit"] - h["fill"]) * 100 * CONTRACTS - 2 * fee
                rows.append(dict(base, action="closed", why=e["why"], exit=e["exit"], result=r2(pl), cash_after=r2(cash), equity_after=r2(eq()), open_risk_after=r2(risk_open())))
            else: rows.append(dict(base, action="not held", why=e["why"], exit=e["exit"], research_result=e.get("pl"), cash_after=r2(cash), equity_after=r2(eq()), open_risk_after=r2(risk_open())))
        mark(day)
    for d in all_days:
        if d not in marks: mark(d)
    days = [marks[d] for d in sorted(marks)]; taken = [x for x in rows if x["action"] == "taken"]; rej = [x for x in rows if x["action"] == "rejected"]; closed = [x for x in rows if x["action"] == "closed"]
    why = {}
    for x in rej:
        for l in x["limits"]: why[l.split(":")[0]] = why.get(l.split(":")[0], 0) + 1
    summary = dict(track=track, start=start, contracts_a_signal=CONTRACTS, limits=lim, signals=len(taken) + len(rej), taken=len(taken), rejected=len(rej), rejected_by=dict(sorted(why.items())),
                   closed=len(closed), open=len(held), realized=r2(sum(x["result"] for x in closed)), cash=r2(cash), equity_open_at_cost=r2(eq()),
                   research_result_of_signals_not_held=r2(sum(x["research_result"] or 0 for x in rows if x["action"] == "not held")), first_day=all_days[0] if all_days else None, last_day=all_days[-1] if all_days else None)
    return rows, days, summary


def write(out, rows, days, summary):
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "v1x_account_ledger.jsonl"), "w") as f: f.write("".join(json.dumps(x) + "\n" for x in rows))
    with open(os.path.join(out, "v1x_account_equity.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["day", "cash", "open_at_cost", "equity", "open_positions", "open_risk"]); w.writeheader(); w.writerows(days)
    with open(os.path.join(out, "v1x_account_summary.json"), "w") as f: json.dump(summary, f, indent=1)


def text(rows, days, s):
    L = [f"PAPER ACCOUNT on the {s['track']} signals · start ${s['start']:,.0f} · {s['first_day']} to {s['last_day']} · {CONTRACTS} contract a signal"]
    for x in rows:
        head = f"  {x['t'][:16].replace('T', ' ')} {x['sym']} {x['contract']}: "
        if x["action"] == "taken": L.append(head + f"TAKEN {x['contracts']} at ${x['fill']:.2f} (${x['cost']:,.0f}) · cash after ${x['cash_after']:,.2f}")
        elif x["action"] == "rejected": L.append(head + f"REJECTED at ${x['fill']:.2f} (${x['cost']:,.0f}) · " + " · ".join(x["limits"]))
        elif x["action"] == "closed": L.append(head + f"CLOSED at ${x['exit']:.2f} ({x['why']}) · result ${x['result']:+,.2f} · cash after ${x['cash_after']:,.2f}")
        else: L.append(head + f"close of a signal the account did not hold ({x['why']}; the research track's result ${x['research_result'] or 0:+,.2f})")
    L += [f"  {d['day']}: cash ${d['cash']:,.2f} · open at cost ${d['open_at_cost']:,.2f} · equity ${d['equity']:,.2f} · {d['open_positions']} open" for d in days]
    L.append(f"SUMMARY: {s['signals']} signals · {s['taken']} taken · {s['rejected']} rejected {s['rejected_by'] or ''} · {s['closed']} closed, {s['open']} open · realized ${s['realized']:+,.2f} · "
             f"cash ${s['cash']:,.2f} · equity ${s['equity_open_at_cost']:,.2f} (open positions at cost)")
    return "\n".join(L)


def selftest():
    import tempfile
    lim = limits(); assert lim == dict(max_cost=400.0, max_loss=200.0, max_loss_pct=0.02, open_risk_pct=0.05, fee=0.66), lim     # Version 1's and the trade manager's own numbers
    def rec(hm, sym, to, fill, track=TRACK, day="2026-12-07", d2=None, **e):
        return dict(kind="v1x", track=track, sym=sym, day=day, event=dict(t=f"{d2 or day}T{hm}:00-06:00", frm="READY" if to == "NOW" else "ACTIVE", to=to, why="entry condition met" if to == "NOW" else "premium target", **e),
                    pos=dict(exp="2026-12-11", k=100.0, right="C", fill=fill))
    R = [rec("09:00", "A", "NOW", 2.00), rec("09:05", "A", "NOW", 2.00, track="1.1x"), rec("09:05", "TW", "NOW", 1.00, track="1.1x-research-twin"),      # other tracks and twins are not this account's signals
         rec("09:10", "B", "NOW", 6.12), rec("09:20", "C", "NOW", 4.00), rec("09:30", "D", "NOW", 4.00), rec("09:40", "E", "NOW", 4.00), rec("09:50", "F", "NOW", 4.00),
         rec("10:00", "A", "EXIT", 2.00, exit=3.00, pl=98.68), rec("10:05", "B", "EXIT", 6.12, exit=9.18, pl=304.68), rec("10:10", "F", "NOW", 3.00),
         dict(kind="v1x", track="1.1x", sym="Z", day="2026-12-07", event=dict(t="2026-12-07T15:00:00-06:00", frm="WATCH", to="EXPIRED", why="no trigger today")),
         rec("09:00", "C", "EXIT", 4.00, d2="2026-12-08", exit=2.00, pl=-201.32), rec("09:30", "G", "NOW", 4.50, day="2026-12-08"), dict(kind="market", day="2026-12-08")]
    rows, days, s = replay(R); act = [(x["sym"], x["action"]) for x in rows]
    assert act == [("A", "taken"), ("B", "rejected"), ("C", "taken"), ("D", "taken"), ("E", "taken"), ("F", "rejected"), ("A", "closed"), ("B", "not held"), ("F", "taken"), ("C", "closed"), ("G", "rejected")], act
    assert rows[0]["cash_after"] == round(15000 - 200 - 0.66, 2) and rows[0]["contracts"] == 1
    assert [l.split(":")[0] for l in rows[1]["limits"]] == ["ticket", "trade risk"] and rows[1]["cash_after"] == rows[0]["cash_after"]          # $612: over $400 and over the $200 planned loss
    assert [l.split(":")[0] for l in rows[5]["limits"]] == ["open risk"] and rows[4]["open_risk_after"] == 700.0                                  # 100 + 3 x 200 = 700; a fourth 200 would pass 5% of equity ($750)
    assert rows[6]["result"] == 98.68 and rows[8]["action"] == "taken"                                                                           # after A closed there is room for a $300 F (600 + 150 = 750, under 5% of equity)
    assert rows[7]["research_result"] == 304.68 and [l.split(":")[0] for l in rows[10]["limits"]] == ["ticket", "trade risk", "open risk"]
    assert rows[9]["result"] == -201.32 and [d["day"] for d in days] == ["2026-12-07", "2026-12-08"] and days[0]["open_positions"] == 4 and days[1]["open_positions"] == 3
    cash = 15000 - (200 + 400 * 3 + 300) - 5 * 0.66 + (300 - 0.66) + (200 - 0.66)
    assert s["cash"] == round(cash, 2) and s["equity_open_at_cost"] == round(cash + 1100, 2) and s["realized"] == round(98.68 - 201.32, 2) and s["taken"] == 5 and s["rejected"] == 3 and s["rejected_by"] == {"open risk": 2, "ticket": 2, "trade risk": 2}, s
    assert days[1]["equity"] == s["equity_open_at_cost"] and round(s["start"] + s["realized"] - s["open"] * 0.66, 2) == s["equity_open_at_cost"]   # the money adds up: start + results - the entry fees of the open positions = equity
    # the same records give the same ledger; one position a stock; the cash rule (seen only with the other limits made loose); a small account: 2% of equity binds
    assert json.dumps(replay(R)) == json.dumps(replay(json.loads(json.dumps(R))))
    two = replay([rec("09:00", "A", "NOW", 2.00), rec("09:30", "A", "NOW", 2.10)])[0]; assert two[1]["limits"] == ["one position a stock: A is still held"]
    loose = dict(lim, max_cost=1e9, max_loss=1e9, max_loss_pct=1.0, open_risk_pct=1.0)
    assert [l.split(":")[0] for l in replay([rec("09:00", "A", "NOW", 2.00), rec("09:30", "B", "NOW", 2.00)], start=300.0, lim=loose)[0][1]["limits"]] == ["cash"]
    assert [l.split(":")[0] for l in replay([rec("09:00", "A", "NOW", 2.00)], start=4000.0)[0][0]["limits"]] == ["trade risk"]                     # $100 planned loss, 2% of $4,000 = $80
    out = tempfile.mkdtemp(); write(out, rows, days, s); a = {f: open(os.path.join(out, f)).read() for f in sorted(os.listdir(out))}; write(out, *replay(R))
    assert sorted(a) == ["v1x_account_equity.csv", "v1x_account_ledger.jsonl", "v1x_account_summary.json"] and a == {f: open(os.path.join(out, f)).read() for f in a} and "SUMMARY: 8 signals · 5 taken · 3 rejected" in text(rows, days, s)
    print("v1x account ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]: selftest()
    else:
        import ledger_v1 as V
        src = sys.argv[1] if len(sys.argv) > 1 else V.V1X_DB; out = sys.argv[2] if len(sys.argv) > 2 else os.path.dirname(os.path.abspath(src))
        res = replay([json.loads(l) for l in open(src) if l.strip()]); write(out, *res); print(text(*res)); print("written to", out)
