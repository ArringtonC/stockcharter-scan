"""Alert behaviour, no network: python3 test_alerts.py"""
import datetime, os, tempfile, scan_daily as S
REAL_MARKET_REPORT = S.market_report   # later tests stub it
today = str(datetime.date.today())
import f_signals as FS   # the Setup F signal record: its file, settings, memory and private ids point at a temp folder, never at the real ones
_T = tempfile.mkdtemp(); FS.LOG, FS.PROOF, FS.CFG, FS.MEM = (os.path.join(_T, x) for x in ("signals.jsonl", "proof.json", "alerts_config.json", "sent.json"))
S.ALERT_STATE = os.path.join(tempfile.mkdtemp(), "state.json")
import phone; phone.H = _T; phone.OUT = os.path.join(_T, "outbox.jsonl")   # the text outbox and its settings: the temp folder too (no "sms" setting there = ask the provider directly)
S.PLAN = {**S.PLAN, "balance": 8355.13}   # pins the 7% cap at $600 for these checks
# pin the clock mid-session so the closing-run rule (always push after 3pm ET) cannot fire
class _DT(datetime.datetime):
    @classmethod
    def now(cls, tz=None): return datetime.datetime(2026, 9, 24, 16, 0, tzinfo=datetime.timezone.utc).astimezone(tz) if tz else datetime.datetime(2026, 9, 24, 11, 0)
S.datetime = type("M", (), {"datetime": _DT, "date": datetime.date, "timedelta": datetime.timedelta, "timezone": datetime.timezone})
S.affordable = lambda sym, px, budget: FAKE.get(sym)
S.chart_f = S.chart_pos = lambda *a, **k: None   # offline
S.panic_day = lambda sym: ("2026-09-24", -6.2, 3.4) if sym == "DEAR" else None
FAKE = {"CHEAP": dict(expiry="2026-11-20", strike=20, cost=240, n=2, over=False),
        "DEAR": dict(expiry="2026-11-20", strike=140, cost=1391, n=1, over=True)}
base = lambda **k: {**dict(date=today, F=[], S=[], vix=15, vix5=[15]*5, regime="CALM", vix_fires=False,
                           errors=[], taken=[], market={}, qqq=740), **k}
pos = lambda pl, dte: dict(symbol="DOCU", acct="real", kind="call", contracts=1, entry="26.23",
                           now=26.23 * (1 + pl / 100), pl_pct=pl, dte=dte, expiry="2027-01-15", strike="37.5")

# BUY: call under the cap -> contracts; over the cap -> shares plus the reason
t = S.summary(base(F=[dict(sym="CHEAP", px=19, tgt=25, up=30), dict(sym="DEAR", px=140, tgt=195, up=39)]), [])
assert "<b>BUY CHEAP $19.00</b>" in t and "NOV 20 · 2 × $20 CALLS · $1.20" in t and "$240 TOTAL" in t
assert "NOV 20 · 1 × $140 CALL · $13.91" in t and "OVER CAP → BUY 4 SHARES · $560" in t

# UPDATE: losses show, dollars show, the last week warns, the last 3 days name the day
t = S.summary(base(), [pos(-19, 58)]); assert "↓ TRADE UPDATE" in t and "−$498 · -19% · 58d left" in t
assert "⚠ 9d left" in S.summary(base(), [pos(5, 9)])
assert "EXPIRES" in S.summary(base(), [pos(5, 2)])

# dedupe: same state twice -> one push; crossing a 10% step -> push again
d = base(); S.should_push(d, [pos(23, 114)])
assert S.should_push(d, [pos(24, 114)]) == (False, "nothing changed")
assert S.should_push(d, [pos(31, 114)])[0]

# CLOSED: a real trades.csv row closed today becomes a card; it is not an open position
row = dict(symbol="QQQ", acct="real", kind="call", contracts=1, entry="2.24", exit="1.00",
           pl_pct="-55.4", closed=today, strike="748", expiry="2026-09-25")
t = S.summary(base(), [], [row])
assert "✓ TRADE CLOSED" in t and "$224 → <b>$100</b>" in t and "FINAL −$124 · -55%" in t
assert "TRADE UPDATE" not in t
print("alerts ok")

# CLOSED winner, and a bot trade's whole life: logged buy -> update -> near target -> closed
import autotrade as A
rs = []; A.log_buy(rs, dict(sym="BE", qty=2, tgt=351.28), 275.02, datetime.date.today())
live = lambda spot: {**rs[0], "now": spot, "pl_pct": (spot / 275.02 - 1) * 100, "to_target": (351.28 / spot - 1) * 100}
t = S.summary(base(), [live(300)])
assert "↑ TRADE UPDATE</b> · 🤖 PAPER" in t and "BE · 2 SHARES" in t and "$550 → <b>$600</b>" in t and "NEAR TARGET" not in t
t = S.summary(base(), [live(340)]); assert "NEAR TARGET $351.28</b> · 3% away" in t
assert S.should_push(base(), [live(340)])[0]       # entering the last 5% pushes by itself

# the two reports are separate messages with separate memory
m = base(market={"QQQ": 1.4, "QQQ_px": 750, "SPY": 0.6, "SPY_px": 770, "movers": [("NVDA", 3.1)]})
r = S.market_report(m); assert "$750.00" in r and "TRADE REPORT" not in r and "BUY" not in r
assert S.summary(m, []).startswith("<b>TRADE REPORT</b>") and "$750" not in S.summary(m, [])
mk = S.market_key(m); S.should_push(m, [], "mkt", mk)
assert S.should_push(m, [], "mkt", mk) == (False, "nothing changed")
m["market"]["QQQ"] = 2.3; assert S.should_push(m, [], "mkt", S.market_key(m))[0]   # crossing 2% pushes
A.close_filled(rs, {"BE": (351.28, today)})
t = S.summary(base(), [], [rs[0]])
assert "✓ TRADE CLOSED</b> · 🤖 PAPER" in t and "$550 → <b>$703</b>" in t and "FINAL +$153 · +28%" in t
assert "TRADE UPDATE" not in t
print("lifecycle ok")

assert S.to_discord('<b>BUY NOW</b> <i>x</i> <a href="https://a.b/">Ledger</a> &amp;') == '**BUY NOW** *x* [Ledger](<https://a.b/>) &'
print("discord ok")

# S&P 500 change inside the last week shows in the write-up, flagged when it is a scanned name
sp = base(sp500=[dict(effective=today, added="BE", added_name="Bloom Energy", removed="TAP",
                      removed_name="Molson Coors", reason="", announced="")])
w = "\n".join(S.writeup(sp, {}, True)); assert "<b>S&P 500:</b> <b>BE</b> (you scan it) joins" in w and "replacing <b>TAP</b>" in w
print("sp500 line ok")

# Discord routing: buys, movement and finished trades land in separate channels
p = S.summary(base(F=[dict(sym="DEAR", px=140, tgt=195, up=39)]), [pos(-19, 58)], [row], parts=True)
assert "BUY DEAR" in p["trades"] and "TRADE UPDATE" in p["updates"] and "TRADE CLOSED" in p["ledger"]
assert "BUY" not in p["updates"] + p["ledger"] and "UPDATE" not in p["trades"]
print("routing ok")

# real-money cards never reach Discord
live_real = {**pos(5, 90), "acct": "real"}
pub = lambda R: [r for r in R if r.get("acct") != "real"]
p = S.summary({**base(), "taken": []}, pub([live_real]), pub([row]), parts=True)
assert not p["updates"] and not p["ledger"], p
print("private ok")

# futures sessions: CME opens 5 PM Central Sunday-Thursday
ct = S.ZoneInfo("America/Chicago"); D = datetime.datetime
assert S.session_start(D(2026, 9, 28, 8, 0, tzinfo=ct)) == D(2026, 9, 27, 17, 0, tzinfo=ct)   # Mon morning -> Sun open
assert S.session_start(D(2026, 9, 27, 12, 0, tzinfo=ct)) == D(2026, 9, 24, 17, 0, tzinfo=ct)  # Sun noon -> Thu open
assert S.session_start(D(2026, 9, 27, 17, 30, tzinfo=ct)) == D(2026, 9, 27, 17, 0, tzinfo=ct) # Sun after the open
w = "\n".join(S.writeup(base(), {"fut": [("S&P", 7803.75, -0.3, True)]}, True)); assert "<b>FUTURES</b>\nS&P 7,803.75 -0.3%" in w
print("futures ok")

# volume "don't" rule: a recent panic day shows on the BUY card, and only there
t = S.summary(base(F=[dict(sym="CHEAP", px=19, tgt=25, up=30), dict(sym="DEAR", px=140, tgt=195, up=39)]), [])
assert "⚠ PANIC SELL 09-24: -6% ON 3.4× VOLUME" in t and t.count("PANIC SELL") == 1
print("panic ok")

# pattern WATCH cards: shown, never phrased as a buy, and routed with the new trades
w = dict(sym="META", date="2026-09-09", close=653.69, base_high=624.8, peak=790.8, e10=735.2, e30=701.4, e30_up=True, above30=True)
t = S.summary(base(watch=[w]), [])
assert "👀 SETUP G · WATCH META $653.69</b> · CORE" in t and "OVER $624.80" in t and "NOT AN ENTRY" in t and "BUY META" not in t
assert "10 EMA $735.20 > 30 EMA $701.40 · 30 rising · price above the 30" in t
assert "SETUP G · WATCH META" in S.summary(base(watch=[w]), [], parts=True)["watch"]
print("watch ok")

# phase change and light flips put a loud banner at the top of the market report
ph = [dict(n=i, name=n, when="", do=["x"]) for i, n in ((1, "Ride it"), (2, "One signal"), (3, "Both signals"), (4, "The drop"))]
mm = base(bubble=dict(phase=3, changed_from=2, phases=ph, ipo={}, since="2026-11-02"), playbook=dict(flips={"rule_a": False}),
          market={"heads": ["OpenAI prices IPO at $1 trillion valuation"]})
r = S.market_report(mm)
assert r.startswith("<b>🚨 AI BUBBLE PLAN: PHASE 2 → PHASE 3 (BOTH SIGNALS)</b>"), r[:80]
assert "🚨 BEAR RULE A FIRED" in r and "POSSIBLE BUBBLE SIGNAL 2" in r
assert "PHASE" not in S.market_report(base(bubble=dict(phase=2, changed_from=None, phases=ph, ipo={}, since="2026-06-15"), market={}))[:30]
print("phase alerts ok")

# a logged chart level that breaks gets one card
lv = dict(symbol="PLTR", pattern="ascending triangle after a trendline break", tf="30m", up=192.0, down=188.7,
          target_up=199.0, target_down=185.0, price=192.4, way="up")
t = S.summary(base(levels=[lv]), [])
assert "📍 LEVEL PLTR $192.40 · BROKE OUT" in t and "OVER $192.00 · TARGET $199.00" in t and "close back under $188.70" in t
print("levels ok")

# another mega-IPO after signal 2 already fired: a heads-up, not a phase change
mm2 = base(bubble=dict(phase=3, changed_from=None, phases=ph, ipo={"SpaceX": "2026-06-11"}, since="2026-06-15"),
           market={"heads": ["Anthropic prices IPO, raising $100 billion"]})
r = S.market_report(mm2); assert "⚠ ANOTHER MEGA-IPO (late-bubble sign)" in r and "PHASE 3 →" not in r, r[:200]
print("mega-ipo ok")

# weekdays: only fires not sent in the last 30 days go out; marking them stops the repeat
S.SENT = os.path.join(tempfile.mkdtemp(), "sent.json")
dd = base(F=[dict(sym="CHEAP", px=19, tgt=25, up=30), dict(sym="DEAR", px=140, tgt=195, up=39)], watch=[], levels=[])
assert [r["sym"] for r in S.fresh(dd)["F"]] == ["CHEAP", "DEAR"]
S.fresh(dd, mark=True)
assert S.fresh(dd)["F"] == []
dd2 = {**dd, "F": dd["F"] + [dict(sym="NEWB", px=50, tgt=70, up=40)]}
assert [r["sym"] for r in S.fresh(dd2)["F"]] == ["NEWB"]
assert "NEW TRADE" in S.summary(S.fresh(dd2), [], [], title="NEW TRADE") and "BUY NEWB" in S.summary(S.fresh(dd2), [], [], title="NEW TRADE")
print("fresh ok")

# the same scan twice on a weekday: run 1 sends the new fires + the market report, run 2 sends nothing
S.SENT = os.path.join(tempfile.mkdtemp(), "sent.json"); S.ALERT_STATE = os.path.join(tempfile.mkdtemp(), "a.json")
S.market_report = lambda d: "MARKET REPORT"; S.market_key = lambda d: "k"
held = dict(id="ZS-1", symbol="ZS", acct="bot", kind="stock", entry="200.79", now=212, pl_pct=5.6, to_target=3, target="219", expiry=None)
runs = []
for _ in (1, 2):
    got = []
    S.dispatch(dd2, [held], [], 0, send_tg=lambda t: got.append(("tg", t)), send_dc=lambda t, r: got.append((r, t)))
    runs.append(got)
print("  run 1 sent:", [(w, t.splitlines()[0][:50]) for w, t in runs[0]])
print("  run 2 sent:", runs[1])
assert any("BUY NEWB" in t for _, t in runs[0]) and not any("ZS" in t for _, t in runs[0]) and runs[1] == []   # position cards are weekly now
# Saturday: every open position is in the weekend report, even ones already sent
got = []; S.dispatch(dd2, [held], [], 5, send_tg=got.append, send_dc=lambda t, r: None)
assert "WEEKEND REPORT" in got[-1] and "ZS" in got[-1]
# Saturday (2026-12-05): a signal reported before is an EXISTING OPPORTUNITY, never BUY / NEW TRADES, in Telegram and in #trades
got = []; S.dispatch(dd2, [held], [], 5, send_tg=lambda t: got.append(("tg", t)), send_dc=lambda t, r: got.append((r, t)))
wk = [(w, t) for w, t in got if "MARKET REPORT" not in t]; tr = [t for w, t in wk if w == "trades"]
assert len(tr) == 1 and tr[0].startswith("<b>Setup F — Existing Opportunities</b>") and "<b>NEWB</b> · Qualified" in tr[0] and "Now $50.00" in tr[0] and "Paper portfolio:" in tr[0], wk
assert not any("BUY" in t or "NEW TRADES" in t for _, t in wk) and "Setup F — Existing Opportunities" in wk[0][1] and "WEEKEND REPORT" in wk[0][1], wk
# a long Saturday part goes to Discord in pieces, cut between positions: nothing is lost, no piece is over the limit
_many = [dict(held, id=f"P{i}", symbol=f"S{i:03d}") for i in range(40)]; got = []
S.dispatch(dd2, _many, [], 5, send_tg=lambda t: None, send_dc=lambda t, r: got.append((r, t)))
_up = [t for r, t in got if r == "updates"]; assert len(_up) > 1 and all(len(t) <= 1900 for t in _up) and all(f"S{i:03d} ·" in "\n".join(_up) for i in range(40)), [len(t) for t in _up]
assert all(t.startswith("<b>") for t in _up) and S.pieces("") == [] and S.pieces("a\n\nb", 100) == ["a\n\nb"] and [len(x) for x in S.pieces("x" * 30 + "\n" + "y" * 30, 40)] == [30, 30]
print("dispatch twice ok")

# #trades holds only buys; G watches go to the watch part; weekend closes say CLOSED THIS WEEK + date
w = dict(sym="SG", close=9.1, date=today, base_high=8.8, peak=12.0)
p = S.summary(base(F=[dict(sym="CHEAP", px=19, tgt=25, up=30)], watch=[w]), [], parts=True)
assert "BUY CHEAP" in p["trades"] and "SETUP G" not in p["trades"] and "SETUP G · WATCH SG" in p["watch"]
assert "AFTER CLOSE" in S.summary(base(F=[dict(sym="CHEAP", px=19, tgt=25, up=30)]), [], parts=True, after_close=True)["trades"]
cl = dict(id="X", symbol="DOCU", acct="real", kind="stock", contracts=1, entry="100", exit="110", pl_pct=10, closed=today, expiry=None, strike=None)
assert "✓ CLOSED THIS WEEK · " + datetime.date.today().strftime("%b %-d").upper() in S.summary(base(), [], [cl], closed_days=7)
assert "✓ TRADE CLOSED" in S.summary(base(), [], [cl])
print("channels + wording ok")

# pattern #7: an inverse H&S break renders as a watchlist card, not a buy, and triggers a weekday send
x = dict(sym="QQQ", tf="30-MIN", at="2026-10-02 09:30", entry=752.17, neck=748.35, head=731.63, stop=735.05, target=765.07, trail=3.1,
         qty=1, cap=850, risk=17.12, chase=756.45, asof="8:30 AM CT", valid="9:30 AM CT")
p = S.summary(base(ihs=[x]), [], parts=True)
w = p["watch"]; assert not p["trades"]
assert "BUY 1 SHARE · LIMIT $752.17 · DON'T CHASE ABOVE $756.45" in w and "RISK $17.12/SHARE · $17 TOTAL" in w
assert "TRAIL ACTIVATES $765.07" in w and "VALID UNTIL 9:30 AM CT" in w and "TARGET" not in w
assert "PASS" in S.summary(base(ihs=[{**x, "qty": 0}]), [], parts=True)["watch"]
lo = [97.0] * 60; lo[10] = 93.0; lo[16] = 90.0; lo[22] = 93.5          # left shoulder, head, right shoulder
hi = [x + 1 for x in lo]; hi[5] = 100.0                                   # the rim = the neckline
cl = [x + 0.5 for x in lo]; cl[28] = 100.6; hi[28] = 101.0                # first close over it
f = S.ihs(hi, lo, cl)
assert f and f[0]["neck"] == 100 and f[0]["b"] == 28 and f[0]["target"] == 110 and f[0]["stop"] == 93.5, f
from zoneinfo import ZoneInfo
_NY = ZoneInfo("America/New_York"); _k = lambda h, m: datetime.datetime(2026, 11, 30, h, m, tzinfo=_NY)
assert S.bar_close(_k(9, 30), "30-MIN") == _k(10, 0) and S.bar_close(_k(9, 30), "4-HOUR") == _k(13, 30) and S.bar_close(_k(13, 30), "4-HOUR") == _k(16, 0)
def _live(mins):   # the same shape as 15-minute bars over 3 days; the break is the newest 30-minute bar, `mins` old
    ts = [datetime.datetime(2026, 11, 23 + j // 26, 9, 30, tzinfo=_NY) + datetime.timedelta(minutes=15 * (j % 26)) for j in range(58)]
    q = dict(close=[cl[j // 2] for j in range(58)], high=[hi[j // 2] for j in range(58)], low=[lo[j // 2] for j in range(58)])
    tmp = tempfile.mkdtemp(); S.IHS_STATE, S.IHS_LOG = os.path.join(tmp, "s"), os.path.join(tmp, "l"); real = S.get
    S.get = lambda u: dict(chart=dict(result=[dict(timestamp=[int(t.timestamp()) for t in ts], indicators=dict(quote=[q]))]))
    try:
        hits, gone = S.check_ihs(("SPY",), now=ts[56] + datetime.timedelta(minutes=mins))
        if mins == 32:   # one more finished bar closes under the stop: the same alert is invalidated, once
            ts.append(ts[-1] + datetime.timedelta(minutes=15)); q["close"].append(90.0); q["high"].append(100.0); q["low"].append(90.0)
            g0, g1, g2 = (S.check_ihs(("SPY",), now=ts[-1] + datetime.timedelta(minutes=m))[1] for m in (20, 35, 65))   # bar unfinished, finished, later
            assert not g0 and [x["tf"] for x in g1].count("30-MIN") == 1 and g1[0]["close"] == 90.0 and not g2 and not gone, (g0, g1, g2)
            assert "PATTERN #7 INVALIDATED · SPY" in S.summary(base(ihs_gone=g1), [], parts=True)["watch"]
        return [x for x in hits if x["tf"] == "30-MIN"]
    finally: S.get = real
assert not _live(2), "a 2-minute-old bar must not alert"
_x = _live(32); assert len(_x) == 1 and _x[0]["asof"] == "10:00 AM CT" and _x[0]["valid"] == "10:30 AM CT", _x
_old = _live(95)[0]; assert "already passed" in _old["valid"]
# the card carries the short-term direction; a live pattern, a Setup F fire and an invalidation each text the phone once; an expired one does not
_sk = {"QQQ": ["QQQ", [1, 1, -1], -1, 2, "", "2026-12-01"], "CHEAP": ["CHEAP", [1, 1, 1], 3, 0, "high", "2026-12-01"]}
w = S.summary(base(ihs=[x], streaks=_sk), [], parts=True)["watch"]
assert "BULLISH BREAKOUT · PAPER TEST" in w and "🟢▲🟢▲🔴▼ · DOWN 1 day in a row · ended a 2-day UP streak" in w and "AGAINST the short-term direction" in w and "confirmed 10-02 8:30 AM CT" in w
assert "WITH the short-term direction" in S.summary(base(F=[dict(sym="CHEAP", px=19, tgt=25, up=30)], streaks=_sk), [], parts=True)["trades"]
S.SENT = os.path.join(tempfile.mkdtemp(), "sent.json"); _txt = []
_dd = base(ihs=[x, {**x, "sym": "SPY", "valid": _old["valid"]}], ihs_gone=[dict(sym="SPY", tf="30-MIN", at="2026-11-30 09:30", stop=695.47, close=690.0, when="1:00 PM CT")],
           F=[dict(sym="CHEAP", px=19, tgt=25, up=30)], streaks=_sk)
S.dispatch(_dd, [], [], 0, send_tg=lambda t: None, send_dc=lambda t, r: None, send_sms=_txt.append)
assert len(_txt) == 3 and "PAPER TEST: QQQ Pattern #7" in _txt[0] and "TESTED SETUP F: CHEAP" in _txt[1] and "INVALIDATED" in _txt[2] and all(len(t) < 450 for t in _txt), _txt
assert not any("http" in t for t in _txt) and "stop $735.05" in _txt[0] and "valid until 9:30 AM CT" in _txt[0]
assert S.sms("x") is False   # no Textbelt settings: nothing is sent
# Textbelt says no (quota used up) or is down: the same words go to Telegram at once; a yes sends nothing extra
_real_open, _real_notify, _tg = S.urllib.request.urlopen, S.notify, []
os.environ.update(TEXTBELT_KEY="k", SMS_TO="5550000000"); S.notify = lambda t, **k: _tg.append(t)
try:
    for _ans, _ok in ((b'{"success": false, "error": "Out of quota"}', False), (b'{"success": true, "quotaRemaining": 49}', True), (None, False)):
        def _open(u, data=None, timeout=0, _a=_ans):
            assert u == "https://textbelt.com/text" and b"phone=5550000000" in data and b"key=k" in data
            if _a is None: raise OSError("down")
            return type("R", (), {"read": lambda self: _a})()
        S.urllib.request.urlopen = _open; assert S.sms("LEDGER <test>") is _ok
    assert len(_tg) == 2 and "Out of quota" in _tg[0] and "LEDGER &lt;test&gt;" in _tg[0] and "OSError" in _tg[1], _tg
finally:
    S.urllib.request.urlopen, S.notify = _real_open, _real_notify; os.environ.pop("TEXTBELT_KEY"); os.environ.pop("SMS_TO")
# the relay setting (2026-12-05): the scan asks no provider; the text waits in the outbox for the Mac; no number and no key in that file
import json as _j; _j.dump(dict(sms=dict(via="relay")), open(FS.CFG, "w")); os.environ.update(TEXTBELT_KEY="k", SMS_TO="5550000000")
try:
    S.urllib.request.urlopen = lambda *a, **k: 1 / 0; assert S.sms("LEDGER relay test") is True
    _o = open(phone.OUT).read(); assert "LEDGER relay test" in _o and '"kind": "entry"' in _o and "5550000000" not in _o and '"k"' not in _o
finally: S.urllib.request.urlopen = _real_open; os.remove(FS.CFG); os.environ.pop("TEXTBELT_KEY"); os.environ.pop("SMS_TO")
print("sms ok")
# Setup F reads finished closes: a live bar can neither make a fire nor remove one (the pinned clock is noon ET on 2026-09-24)
_c = [20 + i * 80 / 259 for i in range(260)] + [100 - 4 * k for k in range(1, 11)] + [60 + 19 * k / 40 for k in range(1, 41)]   # long rise, drop to 60, 40 days back up to 79
_days = [str(datetime.date(2026, 9, 23) - datetime.timedelta(days=len(_c) - 1 - k)) for k in range(len(_c))]
_rows = lambda live: [(d, v, v, v, v, 1) for d, v in zip(_days, _c)] + [("2026-09-24", live, live, live, live, 1)]
_rg, _b = S.revenue_growth, S.bars; S.revenue_growth = lambda s: 0.4
try:
    def _f(live):
        S.bars = lambda s: _rows(live); F, Bl = [], []; S.check("X", F, [], [], [], Bl); return F, Bl
    F0, _ = _f(79.0); assert len(F0) == 1 and F0[0]["px"] == 79.0 and round(F0[0]["tgt"]) == 100, F0          # the finished closes fire
    assert _f(200.0)[0] == F0 and _f(40.0)[0] == F0                                                           # a live spike or crash changes nothing
    _c[-10:] = [_c[-11] - 0.8 * k for k in range(1, 11)]; F1, B1 = _f(95.0); assert not F1 and B1 and B1[0]["why"] == "trend broken", (F1, B1)   # no fire on closes: a live jump cannot make one
finally: S.revenue_growth, S.bars = _rg, _b
print("F closes ok")
print("ihs ok")

# company filings show in the market report, with plain words for the 8-K items
r = REAL_MARKET_REPORT(base(filings=[dict(sym="AMZN", form="8-K", date="2026-10-09", what=S.ITEMS_8K["5.02"], acc="x", url="https://sec.gov/x")]))
assert "COMPANY FILINGS" in r and "AMZN</b> 8-K 10-09: executive or board change" in r
assert "COMPANY FILINGS" not in REAL_MARKET_REPORT(base())
print("filings ok")

# F FORMING: a watchlist heads-up, never in #trades
fx = dict(sym="DASH", px=195.3, dd=32, up=46, tgt=285.5, gap=0.9, forming=True)
p = S.summary(base(forming=[fx]), [], parts=True)
assert "🟡 F FORMING · DASH $195.30" in p["watch"] and "not a buy" in p["watch"] and not p["trades"]
print("forming ok")
# DIRECTION CHECK: a label block in the market report
_up = [100 * 1.01 ** i for i in range(80)]; _dn = _up + [_up[-1] * .97 ** k for k in range(1, 12)]; _dd = [f"d{i:03d}-{i:03d}" for i in range(len(_dn))]
assert S.direction_row("QQQ", _dd[:80], _up)[1] is False
r = S.direction_row("QQQ", _dd, _dn); assert r[1] is True and 1 <= r[2] <= 11 and r[3] == _dd[-r[2]]
t = "\n".join(S.direction_lines([r, ("SPY", False, 5, "2026-11-18"), ("NVDA", True, 29, "2026-10-16"), ("AAPL", False, 3, "2026-11-20")]))
assert "🔴 <b>QQQ</b> DOWN · " in t and "🟢 <b>SPY</b> UP · 5 trading days · since Nov 18" in t and "puts go WITH the trend, calls go AGAINST" in t
assert "1 of 2 stocks are UP · 1 are DOWN" in t and "🔴 <b>NVDA</b> DOWN · 29 trading days · since Oct 16" in t and "🟢 <b>AAPL</b> UP · 3 trading days · since Nov 20" in t
assert t.index("<b>AAPL</b>") < t.index("<b>NVDA</b>") and t.index("<b>SPY</b>") < t.index("stocks are UP") and "NEW TREND" not in t   # A to Z, indexes first
_b = S.direction_row("X", _dd + ["d999-999"], _dn + [_dn[-1] * 1.4]); assert _b[1] is True and _b[4] == "price above both averages" and r[4] == ""
assert "30 trading days · since Oct 20 · price above both averages" in S._dir_row("GOOGL", True, 30, "2026-10-20", "price above both averages")
assert "1 trading day · since Nov 30 · <b>NEW TREND" in S._dir_row("TSLA", False, 1, "2026-11-30") and "NEW TREND" not in S._dir_row("TSLA", False, 2, "2026-11-27")
assert S.direction_lines([]) == [] and "calls go WITH" in "\n".join(S.direction_lines([("QQQ", False, 4, "2026-01-05")]))
assert S.direction_stock_lines([("QQQ", False, 4, "2026-01-05")]) == []
_w = "\n".join(S.writeup(base(direction=[r, ("SPY", False, 5, "2026-11-18"), ("NVDA", True, 29, "2026-10-16")], trend=dict(state="down", since="2026-11-05"),
                              streaks={"NVDA": ["NVDA", [-1, -1, 1], 1, -2, "", "2026-12-01"], "QQQ": ["QQQ", [1, 1, 1], 3, 0, "", "2026-12-01"]}), {}, True))
assert "<b>NVDA</b> 🔴▼🔴▼🟢▲ · UP 1 day in a row · ended a 2-day DOWN streak" in _w and "1 of 1 closed UP last session" in _w and "stocks are UP" not in _w
assert _w.index("1 · MARKET DIRECTION") < _w.index("Trend flag") < _w.index("2 · STOCK DIRECTION") < _w.index("4 · TRADE SETUPS") and "QQQ TREND: DOWN" in _w
print("direction ok")

# ── 2026-12-03 · Setup F alerts: signal runs, not "the symbol for 30 days" ──────────────────────────────────────────
import json
fb = lambda bar, *syms: base(F=[dict(sym=x, px=19, tgt=25, up=30, dd=30.0, rev=40.0, bar=bar) for x in syms], f_bar=bar, watch=[], levels=[])
kinds = lambda d: [(r["sym"], r["kind"]) for r in S.fresh(d)["F"]]
S.SENT = os.path.join(tempfile.mkdtemp(), "sent.json"); json.dump({"F": {"NOW": today}, "G": {}, "E": ["x"]}, open(S.SENT, "w"))   # the old memory format loads
assert kinds(fb("2026-11-03", "ZS", "NOW")) == [("ZS", "NEW")]                                   # NOW is inside the old 30-day memory: carried in, not new
t = S.summary(S.fresh(fb("2026-11-03", "ZS", "NOW")), [], parts=True, after_close=True)["trades"]
assert "<b>BUY ZS $19.00</b>\nNEW · CONFIRMED at the NOV 3 close" in t and "BUY NOW" not in t, t
S.fresh(fb("2026-11-03", "ZS", "NOW"), mark=True); assert json.load(open(S.SENT))["E"] == ["x"] and json.load(open(S.SENT))["F"]["ZS"] == today
assert kinds(fb("2026-11-03", "ZS", "NOW")) == [] and kinds(fb("2026-11-04", "ZS")) == []        # DUPLICATE: a later scan, a later day -> no card
assert kinds(fb("2026-11-10")) == [] and kinds(fb("2026-11-12", "ZS")) == []                     # ended 11-10, back 2 days later: FLICKER -> no card
assert kinds(fb("2026-11-17")) == []                                                             # ended again 11-17
d25 = fb("2026-11-25", "ZS"); assert kinds(d25) == [("ZS", "REQUALIFIED")]                        # the ZS case: on again 8 days later, inside the old 30 days
t = S.summary(S.fresh(d25), [], parts=True, after_close=True)["trades"]
assert "RE-QUALIFIED (the last signal ended NOV 17) · CONFIRMED at the NOV 25 close" in t, t
R = [r for r in FS.rows() if r["symbol"] == "ZS"]; assert [(r["symbol"], r["kind"], r["bar"]) for r in R] == [("ZS", "NEW", "2026-11-03"), ("ZS", "FLICKER", "2026-11-12"), ("ZS", "REQUALIFIED", "2026-11-25")], R
assert R[0]["alert"]["decision"] == "sent" and "flicker" in R[1]["alert"]["reason"] and R[2]["alert"]["decision"] == "not sent" and R[2]["last_run_ended"] == "2026-11-17"
assert R[2]["entry_earliest"] == "2026-11-27T08:30:00-06:00" and R[2]["fresh"]["price_bar"] == "2026-11-25" and R[2]["list"] == "66" and R[2]["sales_growth_pct"] == 40.0   # 11-26 is Thanksgiving
print("F runs ok")

# a card that every channel refused is NOT marked sent: the next scan tries again, and the failure is in the record
got = []; S.dispatch(d25, [], [], 0, send_tg=lambda t: False, send_dc=lambda t, r: False, send_sms=lambda t: False)
a = FS.rows()[-1]["alert"]; assert kinds(d25) == [("ZS", "REQUALIFIED")] and a["decision"] == "not sent" and a["tries"] == 1 and set(a["channels"]) == {"sms", "telegram", "discord"}, a
S.dispatch(d25, [], [], 0, send_tg=got.append, send_dc=lambda t, r: got.append(t), send_sms=lambda t: got.append(t) or "text-1")
a = FS.rows()[-1]["alert"]; assert any("BUY ZS" in t for t in got) and kinds(d25) == [] and a["decision"] == "sent" and a["channels"] == dict(sms="ok", telegram="ok", discord="ok"), a
assert FS._proof()["2026-11-25-66-ZS"]["text_id"] == "text-1" and "text-1" not in open(FS.LOG).read()                 # the text id is kept, outside the public file
got2 = []; S.dispatch(d25, [], [], 0, send_tg=got2.append, send_dc=lambda t, r: got2.append(t), send_sms=got2.append); assert not any("ZS" in t for t in got2)
print("F retry ok")

# card wording: CONFIRMED at the close; no "intraday" footer on a Setup F message (the pinned clock is noon ET)
t = S.summary(fb("2026-11-25", "CHEAP"), []); assert "CONFIRMED at the NOV 25 close" in t and "intraday" not in t, t
assert "intraday" in S.summary(base(), []) and "CONFIRMED" not in S.summary(base(F=[dict(sym="CHEAP", px=19, tgt=25, up=30)]), [], parts=True)["trades"]   # other messages keep it; no bar date -> no line
print("F wording ok")

# "approaching" (F FORMING): off by default; on -> the same card, titled PRELIMINARY and "not a signal", never a text
dfm = lambda: base(forming=[fx], watch=[], levels=[]); got = []
S.dispatch(dfm(), [], [], 0, send_tg=got.append, send_dc=lambda t, r: got.append(t), send_sms=got.append); assert not any("FORMING" in t for t in got), got
json.dump(dict(setup_f=dict(approaching=True)), open(FS.CFG, "w")); got, txt = [], []
S.dispatch(dfm(), [], [], 0, send_tg=got.append, send_dc=lambda t, r: got.append(t), send_sms=txt.append)
lines = [l for t in got for l in t.splitlines() if "F FORMING" in l]
assert len(lines) == 2 and all(l.startswith("<b>PRELIMINARY · NOT A SIGNAL · 🟡 F FORMING · DASH $195.30</b>") for l in lines) and not txt, (lines, txt)   # Telegram + Discord, no text message
os.remove(FS.CFG)
print("approaching ok")

# coverage: the full S&P 500 list is always logged; it gets a card only when the settings ask for it
ffd = lambda day, *syms: dict(date=day, F=[dict(sym=x, px=50.0, tgt=70.0, dd=28.6, up=40.0, rev=31.0) for x in syms])
wed = lambda day, h=16: datetime.datetime(2026, 12, int(day[-2:]), h, 35, tzinfo=ct); out = []
_keep = S.notify, S.discord_file, S.sms
S.notify = lambda t, **k: out.append(("tg", t)) or True; S.discord_file = lambda t, png, r, **k: out.append((r, t)) or dict(id="1", ch="2"); S.sms = lambda t: out.append(("sms", t)) or "tid"
try:
    assert FS.after_full(ffd("2026-12-01"), now=wed("2026-12-01")) == [] and FS.after_full(ffd("2026-12-02", "WDC"), now=wed("2026-12-02")) == [] and out == []   # default: logged, no card
    r = FS.rows()[-1]; assert (r["id"], r["kind"], r["alert"]["reason"]) == ("2026-12-02-sp500-WDC", "NEW", "coverage off"), r
    json.dump(dict(setup_f=dict(cards_for="both")), open(FS.CFG, "w"))
    assert [x["sym"] for x in FS.after_full(ffd("2026-12-03", "WDC", "STX"), now=wed("2026-12-03"))] == ["STX"]
    assert [w for w, _ in out] == ["sms", "tg", "trades"] and "SETUP F (full S&P 500 list): STX" in out[0][1], out
    assert "NEW · FULL S&P 500 LIST · CONFIRMED at the DEC 3 close" in out[2][1] and "AFTER CLOSE" in out[2][1] and FS.rows()[-1]["alert"]["decision"] == "sent"
    assert FS.after_full(ffd("2026-12-03", "WDC", "STX"), now=wed("2026-12-04", 7)) == [] and len(out) == 3            # the next slot: a duplicate
finally: S.notify, S.discord_file, S.sms = _keep; os.remove(FS.CFG)
print("coverage ok")

# proof of delivery, the sending side: a text id from the provider and a message id from Discord are handed back
os.environ.update(TEXTBELT_KEY="k", SMS_TO="5550000000", DISCORD_WEBHOOK_TRADES="https://discord.test/hook"); urls = []
def _open(rq, data=None, timeout=0):
    if isinstance(rq, str): return type("R", (), {"read": lambda self: b'{"success": true, "textId": "t-77", "quotaRemaining": 48}'})()
    urls.append(rq.full_url); return type("R", (), {"read": lambda self: b'{"id": "111", "channel_id": "222"}' if "wait=true" in rq.full_url else b""})()
_real_open = S.urllib.request.urlopen; S.urllib.request.urlopen = _open
try:
    assert S.sms("x") == "t-77"
    assert S.discord_file("card", None, "trades", want_id=True) == dict(id="111", ch="222") and urls[-1] == "https://discord.test/hook?wait=true"
    assert S.discord_file("card", b"png", "trades") is True and urls[-1] == "https://discord.test/hook"                # every other post is as before
finally:
    S.urllib.request.urlopen = _real_open
    for k in ("TEXTBELT_KEY", "SMS_TO", "DISCORD_WEBHOOK_TRADES"): os.environ.pop(k)
print("proof ids ok")
# f_bar: the close MOST scanned stocks were read from; one late bar cannot hold the paper books back; QQQ's bar when nothing was read
S._FB.clear(); S._FB.update({"2026-12-03": 60, "2026-12-02": 3}); assert S.f_bar_of([]) == "2026-12-03"
S._FB.clear(); assert S.f_bar_of([]) is None
print("f_bar ok")

