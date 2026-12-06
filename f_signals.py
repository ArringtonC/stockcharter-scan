#!/usr/bin/env python3
"""SETUP F SIGNAL RECORD and alert memory (2026-12-03). It changes no rule: it reads the two Setup F lists the scans
already make, the 66-name list (the scan) and the full S&P 500 list (f_full.py).
A RUN = a stock stays on a list from one finished close to the next. Each run START gets one row in
docs/setup-f-signals.jsonl:
  NEW          no earlier run of this stock is known                       -> card
  REQUALIFIED  its last run ended more than `requalify_gap_days` ago       -> card, naming the day that run ended
  FLICKER      its last run ended inside that gap                          -> no card, logged
The same run seen again (a later scan, a later day) is a duplicate: no card, no row.
A card that no channel accepted stays "pending" and is tried again at the next scan; the failure is in the row.
Settings: alerts_config.json at the repo root; missing or broken -> the defaults (cards for the 66-name list only,
no "approaching" message, gap 5 days). Both lists are always logged, whatever the card setting.
Rows are never removed; later steps fill in a row's own fields (alert, delivery, paper). The file holds no secrets:
the message ids for the two delivery checks stay in ~/.ledger-f-proof.json, outside the repo.
  f_signals.py test    assert-based self-check, no network, sends nothing"""
import contextlib, datetime as dt, fcntl, json, os, sys, urllib.parse, urllib.request
from zoneinfo import ZoneInfo
H = os.path.dirname(os.path.abspath(__file__)); CT = ZoneInfo("America/Chicago")
CFG = os.path.join(H, "alerts_config.json"); LOG = os.path.join(H, "docs", "setup-f-signals.jsonl")
MEM = os.path.join(H, "docs", ".sent-trades.json"); PROOF = os.path.expanduser("~/.ledger-f-proof.json")
SET_UP = dict(sms=lambda e: e.get("TEXTBELT_KEY") and e.get("SMS_TO"), telegram=lambda e: e.get("TELEGRAM_TOKEN") and e.get("TELEGRAM_CHAT"),
              discord=lambda e: e.get("DISCORD_WEBHOOK_TRADES") or e.get("DISCORD_WEBHOOK"))


def cfg():
    """The Setup F alert settings. Any missing or bad value falls back to its default, one by one."""
    c = dict(cards_for="66", approaching=False, requalify_gap_days=5)
    try:
        j = json.load(open(CFG))["setup_f"]
        if j.get("cards_for") in ("66", "sp500", "both"): c["cards_for"] = j["cards_for"]
        if isinstance(j.get("approaching"), bool): c["approaching"] = j["approaching"]
        g = j.get("requalify_gap_days")
        if isinstance(g, int) and not isinstance(g, bool) and 0 <= g <= 60: c["requalify_gap_days"] = g
    except Exception: pass
    return c


@contextlib.contextmanager
def _lock():
    """The scan and the every-minute bot both fill in rows: one writer at a time."""
    with open(PROOF + ".lock", "w") as f:                        # beside the private file, never in docs/ (docs/ is committed)
        fcntl.flock(f, fcntl.LOCK_EX); yield


def _dump(path, obj, **kw):
    """Write through a temp file, so a crash never leaves half a file."""
    with open(path + ".tmp", "w") as f: f.write(obj if isinstance(obj, str) else json.dumps(obj, **kw))
    os.replace(path + ".tmp", path)


def _lines():
    """[(raw line, row or None)]. A line that is not JSON (a half-written line after a kill, a merge marker) is kept as it is and skipped."""
    out = []
    for l in (open(LOG) if os.path.exists(LOG) else []):
        if not l.strip(): continue
        try: out.append((l, json.loads(l)))
        except ValueError: out.append((l if l.endswith("\n") else l + "\n", None))
    return out


def rows(): return [r for _, r in _lines() if r is not None]


def update(rid, **kw):
    """Fill in fields of one row (a dict value merges into the row's dict). True if the row exists."""
    with _lock():
        L = _lines(); hit = [r for _, r in L if r is not None and r["id"] == rid]
        for r in hit:
            for k, v in kw.items(): r[k] = {**r[k], **v} if isinstance(v, dict) and isinstance(r.get(k), dict) else v
        if hit: _dump(LOG, "".join(raw if r is None else json.dumps(r) + "\n" for raw, r in L))      # an unreadable line stays where it was
    return bool(hit)


def _fill(rid, **kw):
    """update() that never raises: a fault in the record must not stop a card or a paper book."""
    try: return update(rid, **kw)
    except Exception as e: print(f"  setup F record failed: {str(e)[:60]}"); return False


def _mem(path):
    """The alert memory. The old format ({"F": {symbol: day sent}, "G": {}, "E": []}) loads as it is; "runs" is added beside it."""
    try: st = json.load(open(path))
    except Exception: st = {}
    st.setdefault("F", {}); st.setdefault("G", {}); return st


_r = lambda v, n: None if v is None else round(v, n)


def slot(now):
    """The scan slot this run belongs to (the latest scheduled Central time at or before now), or None."""
    import delivery
    due = [t for t in delivery.schedule(now.date()) if t <= now.strftime("%H:%M")]
    return due[-1] if due else None


def _entry(bar):
    """The earliest time the signal can be traded: the open of the first session after the bar. (text, note)"""
    try: import mkt_calendar as MC; return MC.open_ct(MC.next_session(bar)).isoformat(), None
    except Exception as e: return None, f"calendar: {str(e)[:120]}"


def track(lst, F, bar, mem=None, seed=None, hold=None, meta=None, now=None):
    """One scan of one list ("66" or "sp500"). F = that list's confirmed Setup F rows at the `bar` close.
    Ends and starts runs in the memory file, appends one row for each run start, and returns the rows that need a
    card NOW (with kind and ended added). Runs END only when a newer close is read; a start can come at any scan.
    First sight of a list: what is on it now is carried in as already running, no row (with `seed`: only the symbols it names).
    hold = a reason to keep cards back at this scan ("weekend"); they go out at the next scan without it."""
    mem = mem or MEM; now = now or dt.datetime.now(CT); c = cfg(); st = _mem(mem); R = st.setdefault("runs", {})
    on = {}; ended = []
    for r in F: on.setdefault(r["sym"], r)
    if lst not in R: R[lst] = dict(bar=None, syms={s: dict(start=None, kind="CARRIED", card="none") for s in on if seed is None or s in seed})
    m = R[lst]
    if m["bar"] and bar < m["bar"]: return []                      # an older close than the memory holds: change nothing
    if not m["bar"] or bar > m["bar"]:
        for s, x in m["syms"].items():
            if s not in on and not x.get("end"):
                if x.get("card") == "pending": ended.append(x["id"])
                m["syms"][s] = dict(end=bar)                       # the run ended at this close; only the day is kept
        m["bar"] = bar
    cover = c["cards_for"] in (lst, "both"); new = []
    for s, r in on.items():
        x = m["syms"].get(s)
        if x and not x.get("end"): continue                        # the same run seen again: a duplicate scan
        last = x["end"] if x else None
        gap = (dt.date.fromisoformat(bar) - dt.date.fromisoformat(last)).days if last else None
        kind = "NEW" if last is None else "FLICKER" if gap <= c["requalify_gap_days"] else "REQUALIFIED"
        twin = lst == "sp500" and c["cards_for"] == "both" and not (R.get("66", {}).get("syms", {}).get(s) or {"end": 1}).get("end")
        why = (f"flicker: the last signal ended {last}, {gap} day(s) before" if kind == "FLICKER" else "coverage off" if not cover
               else "same stock is on the 66-name list" if twin else None)
        rid = f"{bar}-{lst}-{s}"; m["syms"][s] = dict(start=bar, kind=kind, card="none" if why else "pending", id=rid, ended=last)
        q = (meta or {}).get(s) or {}; entry, note = _entry(bar)
        new.append(dict(id=rid, symbol=s, list=lst, kind=kind, bar=bar, last_run_ended=last,
                        detected_at=now.isoformat(timespec="seconds"), slot=slot(now),
                        px=_r(r.get("px"), 2), target=_r(r.get("tgt"), 2), under_high_pct=_r(r.get("dd"), 1), sales_growth_pct=_r(r.get("rev"), 1),
                        fresh=dict(price_bar=r.get("bar") or bar, quarter_end=q.get("quarter_end"), quarter_filed=q.get("filed"),
                                   note=None if q else "quarter dates not available in this run"),
                        entry_earliest=entry, entry_note=note,
                        alert=dict(decision="not sent", reason=why or hold or "waiting for this scan's send", at=None, channels=None),
                        delivery=dict(sms=None, seen_at=None), paper={}))
    _dump(mem, st, indent=1)
    try:                                                           # the record: a fault here must not stop the cards below
        with _lock():
            have = {r["id"] for r in rows()}
            tail_ok = not os.path.exists(LOG) or os.path.getsize(LOG) == 0 or open(LOG, "rb").read()[-1:] == b"\n"
            with open(LOG, "a") as f:
                if not tail_ok: f.write("\n")                     # a half-written last line: start the new rows on their own line
                for r in new:
                    if r["id"] not in have: f.write(json.dumps(r) + "\n")
        for rid in ended: update(rid, alert=dict(reason="send failed; the signal ended before a retry worked"))
    except Exception as e: print(f"  setup F record failed: {str(e)[:60]}")
    if hold: return []
    return [dict(r, kind=m["syms"][s]["kind"], ended=m["syms"][s].get("ended")) for s, r in on.items() if m["syms"][s].get("card") == "pending"]


def sent(lst, res, mem=None, now=None):
    """After the sends. res = {symbol: {channel: what the sender returned}} (None = no detail: counts as sent).
    A sender's False = failed; anything else = accepted. A card is marked sent only if one channel accepted it; else it
    stays pending for the next scan and the row says why. A text id or a Discord message id goes to the private proof file."""
    mem = mem or MEM; now = now or dt.datetime.now(CT); st = _mem(mem); m = st.get("runs", {}).get(lst, {}).get("syms", {}); out = {}
    for s, got in res.items():
        x = m.get(s)
        if not x or x.get("card") != "pending": continue
        ch = {k: "ok" if v is not False else "failed" if SET_UP.get(k, lambda e: True)(os.environ) else "off" for k, v in (got or {}).items()}
        ok = got is None or "ok" in ch.values(); out[s] = ok; at = now.isoformat(timespec="seconds")
        if ok:
            x["card"] = "sent"; _fill(x["id"], alert=dict(decision="sent", reason=None, at=at, channels=ch or None))
            if lst == "66": st["F"][s] = now.date().isoformat()   # the old 30-day memory stays filled, so a rollback to the old code does not re-send
            ids = {k: v for k, v in (("text_id", (got or {}).get("sms")), ("card", (got or {}).get("discord"))) if isinstance(v, (str, dict))}
            try:
                if ids: _proof_set(x["id"], since=now.date().isoformat(), **ids)
            except Exception as e: print(f"  setup F proof ids not stored: {type(e).__name__}")
        else:
            x["tries"] = x.get("tries", 0) + 1
            _fill(x["id"], alert=dict(decision="not sent", reason="send failed" if "failed" in ch.values() else "no channel is set up",
                                       at=at, channels=ch, tries=x["tries"]))
            print(f"  Setup F card {s}: every send failed ({ch}); it will be tried again at the next scan")
    _dump(mem, st, indent=1); return out


def after_full(ff, seed=None, meta=None, now=None, send=None, mem=None):
    """f_full.py calls this at every slot: log the run starts of the full S&P 500 list and, ONLY when alerts_config asks
    for sp500 cards, send them on weekdays (a card every channel refused is tried again at the next slot)."""
    now = now or dt.datetime.now(CT)
    need = track("sp500", ff.get("F", []), ff["date"], mem, seed=seed, hold="weekend" if now.weekday() >= 5 else None, meta=meta, now=now)
    if need: sent("sp500", (send or _send_full)(need, ff["date"], now), mem, now)
    return need


def _send_full(need, day, now):
    """The same card, text and chart as the 66-name list, marked FULL S&P 500 LIST."""
    import scan_daily as S; res = {}
    for r in need:
        card = S.summary(dict(date=day, F=[dict(r, list="sp500", bar=day)], vix=0, vix_fires=False, S=[]), [], parts=True, after_close=now.hour >= 15)["trades"]
        try: png = S.chart_f(r["sym"], r["px"], r["tgt"], option="CALL" in card)
        except Exception as e: png = None; print(f"  chart {r['sym']} failed: {str(e)[:40]}")
        res[r["sym"]] = dict(sms=S.sms(S.f_sms(r).replace("SETUP F:", "SETUP F (full S&P 500 list):")), telegram=S.notify(card, discord_too=False),
                             discord=S.discord_file(card, png, "trades", want_id=True))
    return res


def paper(book, lst, outs, final=False, mem=None):
    """The paper books' answer for a signal: written into the row of that stock's RUNNING signal on that list (a signal
    carried in from before the record began has no row). A decision fills an empty place only; a fill or a rejection
    at the open (final) replaces it, and may land on the stock's newest row if the signal has ended since."""
    syms = _mem(mem or MEM).get("runs", {}).get(lst, {}).get("syms", {}); R = rows()
    for s, text in outs.items():
        rid = (syms.get(s) or {}).get("id") or (final and next((r["id"] for r in reversed(R) if r["symbol"] == s and r["list"] == lst), None))
        r = next((r for r in R if r["id"] == rid), None)
        if r and (final or book not in r.get("paper", {})): _fill(rid, paper={book: text})


def existing(F, close_on=None, pm=None, mem=None):
    """Saturday report (2026-12-05, the owner's title: "Setup F — Existing Opportunities"): the stocks on the 66-name list
    whose signal was reported before. Never a BUY line. Returns (lines, waiting). waiting = stocks whose own card has not
    gone out yet: they stay out of this part, their card is a separate message at the next weekday scan.
    close_on(sym, day) = that day's close, for a signal carried in from before the record began (it has no row).
    pm = the paper books' page (docs/pm.json); the paper portfolio is the F V1 book."""
    st = _mem(mem or MEM); m = st.get("runs", {}).get("66", {}).get("syms", {}); R = {r["id"]: r for r in rows()}
    try: book = (pm if pm is not None else json.load(open(os.path.join(H, "docs", "pm.json"))))["books"]["f"]
    except Exception: book = None
    day_ = lambda iso: dt.date.fromisoformat(iso).strftime("%b %-d, %Y")
    L, wait = [], []
    for r in F:
        s = r["sym"]; x = m.get(s)
        if not x or x.get("end") or x.get("card") == "pending": wait.append(s); continue
        row = R.get(x.get("id")) or {}; day = row.get("bar") or x.get("start") or st["F"].get(s); px0 = row.get("px")
        if px0 is None and day and close_on:
            try: px0 = close_on(s, day)
            except Exception: px0 = None
        word = {"REQUALIFIED": "Re-qualified", "FLICKER": "Back on the list"}.get(x.get("kind"), "Qualified")
        L.append(f"<b>{s}</b> · {word} {day_(day) if day else 'before the record began'}" + (f" at ${px0:,.2f}" if px0 else " · signal price not on record"))
        L.append(f"Now ${r['px']:,.2f}" + (f" · {(r['px'] / px0 - 1) * 100:+.1f}% since then" if px0 else ""))
        if book is None: hold = "not available"
        else:
            p = next((p for p in book.get("positions", []) if p.get("sym") == s), None)
            o = next((o for o in book.get("pending", []) if o.get("sym") == s), None)
            if p: hold = f"holds {p['q']} shares since {day_(p['opened'])}" + (" · a sell order waits for the next open" if o and o.get("side") == "sell" else "")
            else: hold = "a buy order waits for the next open" if o and o.get("side") == "buy" else "does not hold it"
        L += [f"Paper portfolio: {hold}", ""]
    if L: L = ["<b>Setup F — Existing Opportunities</b>", "<i>Reported before. Not new signals.</i>", ""] + L
    return L, wait


# ---------- proof of delivery (private ids in PROOF; only the result goes into the row) ----------
def _proof():
    try: return json.load(open(PROOF))
    except Exception: return {}


def _proof_set(rid, **kw):
    """Keep ids for one row; entries 30 days older than the newest one are dropped, so the file stays small."""
    with _lock():
        p = _proof(); p[rid] = {**p.get(rid, {}), **kw}; top = max((v["since"] for v in p.values() if v.get("since")), default=None)
        cut = (dt.date.fromisoformat(top) - dt.timedelta(days=30)).isoformat() if top else ""
        _dump(PROOF, {k: v for k, v in p.items() if k == rid or v.get("since", "9") >= cut})


def check_sms(fetch=None, now=None):
    """Ask the text provider what became of each Setup F text (Textbelt's status page for a text id; no key needed).
    DELIVERED or FAILED goes into the signal row; no final answer after 2 days is written as that. Nothing stored -> nothing asked."""
    now = now or dt.datetime.now(CT); n = 0
    fetch = fetch or (lambda tid: json.loads(urllib.request.urlopen("https://textbelt.com/status/" + urllib.parse.quote(tid, safe=""), timeout=20).read()).get("status"))
    for rid, v in _proof().items():
        if not isinstance(v.get("text_id"), str) or v.get("sms"): continue
        try: s = str(fetch(v["text_id"]))[:20]
        except Exception as e: s = None; print(f"  sms status failed: {type(e).__name__}")
        old = (now.date() - dt.date.fromisoformat(v["since"])).days >= 2
        if s in ("DELIVERED", "FAILED") or old:
            res = s if s in ("DELIVERED", "FAILED") else f"NO FINAL ANSWER (last: {s})"
            update(rid, delivery=dict(sms=res, sms_checked=now.isoformat(timespec="seconds"))); _proof_set(rid, sms=res); n += 1
    return n


def poll_seen(api, owner, now=None):
    """Bot side (trade_manager.py, every minute, 3 days per card): your ✅ on a confirmed Setup F card -> seen_at in its row.
    The bot adds a ✅ to the card once, so one tap is enough. api = the bot's Discord call. Nothing stored -> nothing asked."""
    if not os.path.exists(PROOF): return 0
    now = now or dt.datetime.now(CT); n = 0
    for rid, v in _proof().items():
        c = v.get("card")
        if not isinstance(c, dict) or v.get("seen") or (now.date() - dt.date.fromisoformat(v["since"])).days > 3: continue
        path = f"/channels/{c['ch']}/messages/{c['id']}/reactions/%E2%9C%85"
        if not v.get("primed"):
            try: api(path + "/@me", method="PUT")
            except Exception as e: print(f"  seen-mark on the F card failed: {type(e).__name__}")
            _proof_set(rid, primed=True)
        try: users = [u["id"] for u in api(path + "?limit=10")]
        except Exception: continue
        if owner in users:
            at = now.isoformat(timespec="seconds"); update(rid, delivery=dict(seen_at=at)); _proof_set(rid, seen=at); n += 1
    return n


def selftest():
    import tempfile
    global LOG, PROOF, CFG, MEM
    T = tempfile.mkdtemp(); LOG, PROOF, CFG, MEM = (os.path.join(T, x) for x in ("s.jsonl", "proof.json", "cfg.json", "sent.json")); mem = MEM
    setc = lambda **k: json.dump(dict(setup_f=k), open(CFG, "w"))
    # settings: no file, a broken file and bad values all give the defaults; good values are read
    D = dict(cards_for="66", approaching=False, requalify_gap_days=5); assert cfg() == D
    open(CFG, "w").write("{broken"); assert cfg() == D
    setc(cards_for="everything", approaching="yes", requalify_gap_days=-3); assert cfg() == D
    setc(cards_for="both", approaching=True, requalify_gap_days=3); assert cfg() == dict(cards_for="both", approaching=True, requalify_gap_days=3)
    os.remove(CFG)
    f = lambda *syms: [dict(sym=s, px=100.123, tgt=150.0, dd=33.3, up=50.0, rev=40.04) for s in syms]
    at = lambda day, hm="16:30": dt.datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=CT)
    def go(day, *syms, lst="66", hm="16:30", when=None, **k):
        return [(r["sym"], r["kind"]) for r in track(lst, f(*syms), day, mem, now=at(when or day, hm), **k)]
    last = lambda: rows()[-1]
    # the OLD memory format loads and is kept; first sight carries in what the seed names, the rest is NEW
    json.dump({"F": {"OLD": "2026-11-20"}, "G": {"x": "y"}, "E": ["e"]}, open(mem, "w"))
    assert go("2026-11-23", "OLD", "ZS", seed=["OLD"]) == [("ZS", "NEW")]
    st = json.load(open(mem)); assert st["F"] == {"OLD": "2026-11-20"} and st["G"] == {"x": "y"} and st["E"] == ["e"] and st["runs"]["66"]["syms"]["OLD"]["kind"] == "CARRIED"
    r = rows(); assert len(r) == 1 and r[0]["id"] == "2026-11-23-66-ZS" and (r[0]["symbol"], r[0]["list"], r[0]["kind"], r[0]["bar"]) == ("ZS", "66", "NEW", "2026-11-23")
    # the row: figures in hand, data freshness, scan slot, the next session's open from the calendar, empty places for later
    assert r[0]["px"] == 100.12 and r[0]["target"] == 150 and r[0]["sales_growth_pct"] == 40.0 and r[0]["slot"] == "16:30" and r[0]["detected_at"] == "2026-11-23T16:30:00-06:00"
    assert r[0]["fresh"] == dict(price_bar="2026-11-23", quarter_end=None, quarter_filed=None, note="quarter dates not available in this run")
    assert r[0]["entry_earliest"] == "2026-11-24T08:30:00-06:00" and r[0]["alert"]["decision"] == "not sent" and r[0]["delivery"] == dict(sms=None, seen_at=None) and r[0]["paper"] == {}
    # every send failed: NOT marked, the failure is in the row, the next scan tries again (no second row); then one channel works
    os.environ.update(TEXTBELT_KEY="k", SMS_TO="5550000000")
    assert sent("66", {"ZS": dict(sms=False, telegram=False, discord=False)}, mem, at("2026-11-23")) == {"ZS": False}
    os.environ.pop("TEXTBELT_KEY"); os.environ.pop("SMS_TO")
    a = last()["alert"]; assert a["decision"] == "not sent" and a["reason"] == "send failed" and a["channels"] == dict(sms="failed", telegram="off", discord="off") and a["tries"] == 1, a
    assert go("2026-11-23", "OLD", "ZS", hm="18:00") == [("ZS", "NEW")] and len(rows()) == 1 and "ZS" not in json.load(open(mem))["F"]
    assert sent("66", {"ZS": dict(sms="text-123", telegram=False, discord=dict(id="9", ch="7"))}, mem, at("2026-11-24", "07:00")) == {"ZS": True}
    a = last()["alert"]; assert a["decision"] == "sent" and a["at"] == "2026-11-24T07:00:00-06:00" and a["channels"] == dict(sms="ok", telegram="off", discord="ok"), a
    assert json.load(open(mem))["F"]["ZS"] == "2026-11-24" and _proof()["2026-11-23-66-ZS"]["text_id"] == "text-123"         # the old memory is filled too
    raw = open(LOG).read(); assert "text-123" not in raw and "5550000000" not in raw and '"9"' not in raw                    # ids stay out of the public file
    # DUPLICATE SCAN: the same run on later scans and later days -> no card, no row
    assert go("2026-11-24", "OLD", "ZS") == [] and go("2026-11-24", "ZS", "OLD", hm="18:00") == [] and go("2026-11-25", "ZS") == [] and len(rows()) == 1
    assert json.load(open(mem))["runs"]["66"]["syms"]["OLD"] == dict(end="2026-11-25")                                        # OLD left the list at the 11-25 close
    assert go("2026-11-24", "ZS", "NEWER") == [] and len(rows()) == 1                                                          # an older close than the memory: nothing changes
    # FLICKER: off at one close, back inside the gap -> logged, no card; the flicker run going on is a duplicate
    assert go("2026-11-27", "MU") == [("MU", "NEW")]; sent("66", {"MU": None}, mem); assert last()["alert"]["decision"] == "sent"   # ZS ended 11-27
    assert go("2026-11-30", "MU", "ZS") == [] and (last()["symbol"], last()["kind"], last()["last_run_ended"]) == ("ZS", "FLICKER", "2026-11-27") and "flicker" in last()["alert"]["reason"]
    assert go("2026-12-01", "MU", "ZS") == [] and len(rows()) == 3
    # REQUALIFIED: back after the gap -> a card that names the day the last run ended
    assert go("2026-12-02", "MU") == []                                                                                         # ZS ended 12-02
    need = track("66", f("MU", "ZS"), "2026-12-09", mem, now=at("2026-12-09"))
    assert [(r["sym"], r["kind"], r["ended"]) for r in need] == [("ZS", "REQUALIFIED", "2026-12-02")] and (last()["kind"], last()["last_run_ended"]) == ("REQUALIFIED", "2026-12-02")
    sent("66", {"ZS": None}, mem)
    # a close first read on a weekend: logged at once, the card waits for the next weekday scan
    assert go("2026-12-11", "MU", "ZS", "AMD", when="2026-12-12", hm="09:00", hold="weekend") == [] and last()["alert"]["reason"] == "weekend" and last()["slot"] == "09:00"
    assert go("2026-12-11", "MU", "ZS", "AMD", when="2026-12-14", hm="07:00") == [("AMD", "NEW")]; sent("66", {"AMD": dict(telegram=True)}, mem)
    # a pending card whose signal ends before a retry worked: the row says so
    assert go("2026-12-14", "MU", "ZS", "AMD", "LATE") == [("LATE", "NEW")] and go("2026-12-15", "MU", "ZS", "AMD") == []
    assert [r for r in rows() if r["symbol"] == "LATE"][0]["alert"]["reason"] == "send failed; the signal ended before a retry worked"
    n66 = len(rows())
    # COVERAGE. Default ("66"): the full S&P 500 list is logged, never carded
    assert go("2026-12-14", "AAA", lst="sp500", seed=[]) == [] and (last()["id"], last()["alert"]["reason"]) == ("2026-12-14-sp500-AAA", "coverage off")
    assert go("2026-12-15", "AAA", "BBB", lst="sp500") == [] and len(rows()) == n66 + 2
    setc(cards_for="sp500")                                                                                                     # sp500 only: the 66-name list is logged, not carded
    assert go("2026-12-16", "MU", "ZS", "AMD", "QQ") == [] and last()["alert"]["reason"] == "coverage off"
    assert go("2026-12-16", "AAA", "BBB", "CCC", lst="sp500") == [("CCC", "NEW")]
    setc(cards_for="both")                                                                                                      # both: one card for a stock that is on both lists
    assert go("2026-12-17", "MU", "ZS", "AMD", "QQ", "TWIN") == [("TWIN", "NEW")]
    got = []; fake = lambda need, day, now: got.append([r["sym"] for r in need]) or {r["sym"]: dict(discord=True) for r in need}
    ff = dict(date="2026-12-17", F=f("AAA", "BBB", "CCC", "TWIN", "DDD"))
    assert [r["sym"] for r in after_full(ff, now=at("2026-12-19", "09:00"), send=fake)] == [] and got == []                    # Saturday: held back
    twin = [r for r in rows() if r["id"] == "2026-12-17-sp500-TWIN"][0]; assert twin["alert"]["reason"] == "same stock is on the 66-name list"
    assert [r["sym"] for r in after_full(ff, now=at("2026-12-21", "07:00"), send=fake)] == ["CCC", "DDD"] and got == [["CCC", "DDD"]]
    assert last()["alert"]["decision"] == "sent" and after_full(ff, now=at("2026-12-21", "08:30"), send=fake) == [] and len(got) == 1   # the next slot: nothing again
    os.remove(CFG)
    # the paper books' answer: a decision fills the empty place once; a fill or a rejection at the open replaces it
    paper("F V1", "66", {"AMD": "skipped: already held", "NOPE": "x"}); paper("F V1", "66", {"AMD": "entered: order for the next open"})
    amd = lambda: [r for r in rows() if r["symbol"] == "AMD"][-1]["paper"]; assert amd() == {"F V1": "skipped: already held"}
    paper("SHADOW C", "66", {"AMD": "entered: order for the next open"}); paper("SHADOW C", "66", {"AMD": "rejected at the open: unfunded"}, final=True)
    assert amd() == {"F V1": "skipped: already held", "SHADOW C": "rejected at the open: unfunded"}
    # the Saturday part: a reported signal is listed with its first day, first price, change and the paper book's state, never as BUY;
    # a stock whose card has not gone out yet (pending, or not in the memory) is left to its own card
    pmj = dict(books=dict(f=dict(positions=[dict(sym="MU", q=7, opened="2026-11-30")], pending=[dict(sym="AMD", side="buy")])))
    cur = lambda *syms: [dict(sym=s, px=110.0) for s in syms]
    L, wait = existing(cur("MU", "AMD", "ZS", "OLD", "QQ", "GHOST"), close_on=lambda s, d: 50.0, pm=pmj); t = "\n".join(L)
    assert wait == ["OLD", "GHOST"], wait                                                                                       # OLD's run ended; GHOST is not in the memory
    assert L[0] == "<b>Setup F — Existing Opportunities</b>" and "BUY" not in t and "NEW" not in t, t
    assert "<b>MU</b> · Qualified Nov 27, 2026 at $100.12\nNow $110.00 · +9.9% since then\nPaper portfolio: holds 7 shares since Nov 30, 2026" in t, t
    assert "<b>ZS</b> · Re-qualified Dec 9, 2026 at $100.12" in t and "<b>AMD</b> · Qualified Dec 11, 2026" in t and "Paper portfolio: a buy order waits for the next open" in t and "does not hold it" in t, t
    track("66", f("MU", "ZS", "AMD", "QQ", "WAIT"), "2026-12-18", mem, now=at("2026-12-19", "09:00"), hold="weekend")              # first read on a Saturday: its card waits
    assert existing(cur("WAIT"), pm=pmj) == ([], ["WAIT"])
    json.dump({"F": {"BE": "2026-12-04"}, "runs": {"66": {"bar": "2026-12-04", "syms": {"BE": dict(start=None, kind="CARRIED", card="none")}}}}, open(os.path.join(T, "carried.json"), "w"))
    L, wait = existing([dict(sym="BE", px=220.0)], close_on=lambda s, d: 215.51 if (s, d) == ("BE", "2026-12-04") else None, pm={}, mem=os.path.join(T, "carried.json"))
    assert wait == [] and L[3:6] == ["<b>BE</b> · Qualified Dec 4, 2026 at $215.51", "Now $220.00 · +2.1% since then", "Paper portfolio: not available"], L   # carried in: the day from the old memory, the price from that day's close
    paper("F V1", "66", {"LATE": "skipped: already held"}); assert [r for r in rows() if r["symbol"] == "LATE"][0]["paper"] == {}        # LATE's signal has ended: a decision is not written on its old row
    # proof of delivery 1: the text provider's own status for the stored text id
    asked = []; zs = lambda: rows()[0]["delivery"]
    assert check_sms(lambda t: asked.append(t) or "SENT", at("2026-11-24", "08:30")) == 0 and asked == ["text-123"] and zs()["sms"] is None    # not final yet
    assert check_sms(lambda t: "DELIVERED", at("2026-11-24", "10:00")) == 1 and zs()["sms"] == "DELIVERED" and zs()["sms_checked"] == "2026-11-24T10:00:00-06:00"
    assert check_sms(lambda t: 1 / 0, at("2026-11-24", "11:30")) == 0                                                           # answered once: never asked again
    # proof of delivery 2: the owner's ✅ on the card in Discord
    calls = []; who = {"u": ["bot"]}
    def api(path, body=None, method=None): calls.append((method or "GET", path)); return [dict(id=u) for u in who["u"]]
    assert poll_seen(api, "owner", at("2026-11-24", "08:00")) == 0 and calls[0] == ("PUT", "/channels/7/messages/9/reactions/%E2%9C%85/@me") and zs()["seen_at"] is None
    who["u"] = ["bot", "owner"]; assert poll_seen(api, "owner", at("2026-11-24", "08:05")) == 1 and zs()["seen_at"] == "2026-11-24T08:05:00-06:00"
    n = len(calls); assert poll_seen(api, "owner", at("2026-11-24", "08:06")) == 0 and len(calls) == n and [c[0] for c in calls].count("PUT") == 1
    assert not os.path.exists(os.path.join(T, "s.jsonl.lock")) and all(set(r) >= {"id", "symbol", "list", "kind", "bar", "detected_at", "slot", "fresh", "entry_earliest", "alert", "delivery", "paper"} for r in rows())
    # a damaged record (a half-written last line after a kill, a merge marker) must not stop the record and must not be lost
    n0 = len(rows()); rid0 = rows()[0]["id"]; open(LOG, "a").write('<<<<<<< merge marker\n{"id": "half-writ')
    assert len(rows()) == n0 and update(rid0, alert=dict(reason="still works")) and rows()[0]["alert"]["reason"] == "still works"
    raw = open(LOG).read(); assert "<<<<<<< merge marker\n" in raw and '{"id": "half-writ\n' in raw and len(rows()) == n0      # kept, each on its own line
    track("66", f("QQQQ"), "2026-12-30", now=at("2026-12-30", "16:33")); assert len(rows()) == n0 + 1 and rows()[-1]["symbol"] == "QQQQ"


if __name__ == "__main__" and sys.argv[1:2] == ["test"]:
    selftest(); print(f"f_signals ok · {len(rows())} test rows")
