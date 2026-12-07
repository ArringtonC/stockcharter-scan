#!/usr/bin/env python3
"""Daily scan + paper book. Self-contained. Writes docs/data.json and docs/history.json.

Runs in GitHub Actions twice a day. Nothing is cached; everything is fetched live:
  prices   Yahoo Finance
  revenue  SEC EDGAR XBRL, point-in-time (only filings dated on or before today)

Setups are LOCKED. The numbers quoted in SETUPS below come from the tests in the
private research repo; do not tune them here.

trades.csv is the paper book. This script marks it to market and auto-closes:
  shares  ARM a floor at the target when the high first touches it; close when a later low
          falls back to that floor, or at 252 sessions. (Tested: +6pp over closing at target.)
  calls   mark with a real quote (Schwab, then Alpaca), falling back to Black-Scholes; close at expiry at intrinsic
"""
import urllib.request, urllib.parse, json, datetime, time, os, gzip, csv, math, html
import streaks
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(HERE, "docs")
TRADES = os.path.join(HERE, "trades.csv")
HIST = os.path.join(DOCS, "history.json")
SEC_UA = {"User-Agent": os.environ.get("SEC_CONTACT", "stockcharter-scan research")}
YF = {"User-Agent": "Mozilla/5.0"}

UNIVERSE = """AAPL MSFT NVDA AMZN GOOGL META NFLX TSLA AMD INTC MU QCOM AVGO TXN
CRM ADBE ORCL CSCO IBM HPQ DELL NOW WDAY PANW ZS OKTA SHOP XYZ PYPL TTD ROKU
SPOT DOCU JNJ PFE MRK ABBV LLY BMY AMGN GILD BIIB REGN VRTX MRNA XOM CVX OXY
SLB HAL COP DVN CAVA SG HOOD BE COIN PLTR U WBD F GM SNOW""".split()

# Part 2: the basket he trades. Part 1 (UNIVERSE, the setups) is untouched; these
# only tag alerts CORE, and the ones outside UNIVERSE run the same check() on the side.
CORE = "AAPL NVDA TSLA BAC BE GOOGL AMZN META QQQ SPY".split()
PART2 = [s for s in CORE if s not in UNIVERSE]

# Known-in-advance market days, Central time. From bls.gov/schedule and
# federalreserve.gov on 2026-09-23. ponytail: typed by hand; add 2027 in December.
EVENTS = {"2026-09-29": "job openings (JOLTS) 9:00 CT",
          "2026-09-30": "inflation + GDP 7:30 CT",   # added 2026-09-28 from a market video's calendar
          "2026-10-02": "jobs report 7:30 CT", "2026-10-14": "CPI 7:30 CT",
          "2026-10-28": "Fed decision 1:00 CT", "2026-11-06": "jobs report 7:30 CT",
          "2026-11-10": "CPI 7:30 CT", "2026-12-04": "jobs report 7:30 CT",
          "2026-12-09": "Fed decision 1:00 CT", "2026-12-10": "CPI 7:30 CT"}

TCOLS = ["id", "kind", "acct", "opened", "symbol", "setup", "entry", "target", "strike",
         "expiry", "contracts", "status", "closed", "exit", "pl_pct", "note"]

SETUPS = {
    "VIX": dict(name="Setup VIX", tag="buy the end of panic", size="$1,000 · ATM QQQ call · 30 DTE · hold 21 sessions",
        rules=["VIX closed at 25 or higher on any of the last 10 sessions",
               "VIX has now fallen 3 sessions in a row",
               "Buy an at-the-money QQQ call, about 30 days out",
               "Sell after 21 sessions. No stop."],
        numbers=["286 signals, 15 years", "+64% mean return · 58% win · 13% go to zero",
                 "A call on any random day: +46.7%. Edge +17.3pp, p = 0.002",
                 "Both halves work: 2011–19 +85.5%, 2020–26 +55.5%"],
        works="When panic peaks and starts to unwind. The VIX crush works for you: the stock rises while the option's volatility premium falls.",
        fails="When VIX keeps rising after three down days. 2022: −15%, 33% win. 2024: −34%. Buying the FIRST close over 25 is worse — it fails the null test (p=0.212) because you get run over on the way up."),
    "F": dict(name="Setup F", tag="recovery + earnings", size="shares · target = the prior high · no stop · 78–136 sessions",
        rules=["Price is 20–45% below its 252-day high",
               "10 EMA above 30 EMA, and 50 EMA above 200 EMA",
               "Trailing-12-month revenue growing 25%+ (SEC filings only, as of the signal date)",
               "Target is the prior high. One number, set at entry.",
               "When price REACHES the target, do not sell. Set a hard floor at the target and let it run. Sell only if it falls back to the floor, or at 252 sessions."],
        numbers=["198 signals · 83% reach the target · 115 sessions median",
                 "Exit test: close at target +20.7% mean · floor at target +26.8% mean, same 84% win, same median — strictly better",
                 "Excluding the top 5 names it still hits 76% — the only setup that survives that test",
                 "Revenue filter is a U-shape: 25%+ growth 85% hit, flat revenue 47–53%",
                 "VIX 16–20 is where it adds the most over baseline (+10.76pp); 25+ is where it pays the most (+34% mean). Under 16 the edge is negative."],
        works="Bull markets, moderate fear. Five years of six.",
        fails="2022: 5% hit rate. A prior-high target cannot work when the index spends 91% of the year 10%+ below its own high. Adding 'QQQ above its 200 EMA' turns it off in a bear (93% hit vs 27% when rejected)."),
    "E": dict(name="Setup E", tag="retired — replaced by Setup F on 2026-09-09",
        size="shares · target = the prior high · no stop",
        rules=["Price is 20–45% below its 252-day high",
               "10 EMA above 30 EMA, and 50 EMA above 200 EMA",
               "Target is the prior high. No tight stop.",
               "NO earnings condition — that is the whole difference from Setup F."],
        numbers=["356 signals · 71% hit rate · +46.7% a year with the trend filter",
                 "Without the trend filter: 51% hit, +33.0% a year — the filter was worth +13.7pp",
                 "Setup F is this plus SEC revenue +25%, and F survives the top-5 concentration test"],
        works="The best per-trade idea in the project, and Arrington's own. The trend filter inside it was his catch too, from a PYPL chart.",
        fails="Superseded, not broken. Seven open paper trades still carry the E tag — they were opened before the revenue condition existed, and are left marked rather than quietly relabelled."),
    "D": dict(name="Setup D", tag="shallow pullback", size="shares · hold ~63 sessions",
        rules=["Price is 5–20% below its 252-day high",
               "Price is above where it was 126 sessions ago",
               "RSI(14) above 55"],
        numbers=["8,148 signals · +3.75pp edge at 63 days · 62% win vs 59%",
                 "Fires on ~9% of all name-days — very frequent",
                 "Edge decayed: +9.8pp in 2019 down to −1.5pp in 2025 on the old universe"],
        works="Trending years. Best at VIX 25+ (+14.88%, +2.69pp).",
        fails="It never beat random picking on the hindsight-free universe. Treat it as a watchlist, not a signal."),
    "C": dict(name="Setup C", tag="breakout", size="shares · 21–63 sessions · tech names only",
        rules=["10 EMA crosses above the 50 SMA within the last 5 sessions",
               "50 EMA above 200 EMA",
               "Close clears the prior 20 sessions' highs",
               "Breadth filter: under 65% of the universe above its 200 EMA (unvalidated)"],
        numbers=["+4.56% at 21 days vs +1.66% baseline, p=0.000 — on the ORIGINAL universe",
                 "On a hindsight-free universe: +0.12pp broad (dead), +4.27pp tech-only (alive)",
                 "Portfolio-level it loses to random: fires only ~400 times, sits 57% in cash"],
        works="Liquid technology names in a trending tape. HOOD 2024: 7 signals, 7 winners.",
        fails="Anything that is not tech. Banks, energy, staples: no edge. It is a momentum idea and KO does not trend that way."),
    "S": dict(name="Setup S", tag="support-break short", size="$100 · puts · hold up to 10 sessions · not every trade",
        rules=["Today's close is below the lowest low of the prior 20 sessions",
               "50 EMA is below the 200 EMA",
               "Take the move. Do not wait for a target."],
        numbers=["2,221 signals · 49% drop 5%+ within 10 days vs 41% baseline",
                 "31% drop 8%+ vs 23% · null p = 0.000 · survives top-5 removal (46%)",
                 "At VIX 25+: 57% hit. At VIX 16–20: 38% — worse than nothing"],
        works="Volatile years only. 2020 +22pp, 2022 +19pp, 2026 +21pp.",
        fails="Calm years. 2021 −12.5pp, 2023 −8.5pp, 2024 −4.3pp. Second half of the window has +0.3pp edge. Every 63-day short hold in this project loses money — this only works as a 10-day trade."),
}


def get(url, hdr=YF, tries=3):
    for a in range(tries):
        try:
            raw = urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=30).read()
            try: raw = gzip.decompress(raw)
            except Exception: pass
            return json.loads(raw)
        except Exception:
            if a == tries - 1: raise
            time.sleep(2 * (a + 1))


_bars = {}
def bars(sym, rng="2y"):
    if sym in _bars: return _bars[sym]
    d = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d")
    res = d["chart"]["result"][0]; q = res["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(res["timestamp"]):
        if None in (q["close"][i], q["high"][i], q["low"][i]): continue
        # Keep the first four fields stable: the scanner has historically read
        # date/close/high/low by position. Open and volume are appended for the
        # richer website charts without changing any scan or trade logic.
        open_ = q.get("open", [])[i] if i < len(q.get("open", [])) else None
        volume = q.get("volume", [])[i] if i < len(q.get("volume", [])) else None
        out.append((str(datetime.date.fromtimestamp(t)), q["close"][i], q["high"][i], q["low"][i],
                    open_ if open_ is not None else q["close"][i], volume or 0))
    _bars[sym] = out
    return out


def ema(v, n):
    k = 2 / (n + 1); e = v[0]; o = [e]
    for x in v[1:]:
        e = x * k + e * (1 - k); o.append(e)
    return o


def sma(v, n):
    o = [None] * len(v); s = 0.0
    for i, x in enumerate(v):
        s += x
        if i >= n: s -= v[i - n]
        if i >= n - 1: o[i] = s / n
    return o


def rsi(c, n=14):
    o = [None] * len(c); g = l = 0.0
    for i in range(1, len(c)):
        ch = c[i] - c[i - 1]; gg, ll = max(ch, 0), max(-ch, 0)
        if i <= n: g += gg / n; l += ll / n
        else: g = (g * (n - 1) + gg) / n; l = (l * (n - 1) + ll) / n
        if i >= n: o[i] = 100 - 100 / (1 + g / l) if l > 0 else 100
    return o


_cik = None; _rev = {}
def revenue_growth(sym):
    """Last 4 quarters vs the prior 4 (SEC companyfacts, filed by today). 2026-10-23 correction: the old version skipped
    Q4 (filed only inside the 10-K), mixed two revenue tags and could use stale quarters, which overstated growth (NOW 29.4%
    vs 22.2%). It now uses f_full.rev_growth: Q4 derived from the annual figure, one tag per company, 8 consecutive recent
    quarters, else None. Past alerts are kept as recorded; see docs/eligibility-corrections.json."""
    if sym in _rev: return _rev[sym]
    try:
        import f_full
        _rev[sym] = f_full.rev_growth(sym)
    except Exception:
        _rev[sym] = None
    return _rev[sym]


def check(sym, F, D, C, S, blocked):
    """Every setup rule for one name. Part 1 and part 2 both run exactly this."""
    b = bars(sym)
    if len(b) < 260: return
    c = [x[1] for x in b]; h = [x[2] for x in b]; lo = [x[3] for x in b]
    i = len(c) - 1; px = c[i]
    e10, e30, e50, e200 = ema(c, 10), ema(c, 30), ema(c, 50), ema(c, 200)
    s50 = sma(c, 50); r14 = rsi(c)[i]
    hi252 = max(h[-252:]); dd = 1 - px / hi252
    hi20 = max(h[i - 20:i]); lo20 = min(lo[i - 20:i])
    trend = e10[i] > e30[i] and e50[i] > e200[i]
    cross = any(j > 0 and s50[j] and s50[j - 1] and e10[j] > s50[j] and e10[j - 1] <= s50[j - 1]
                for j in range(i - 4, i + 1))
    up = (hi252 / px - 1) * 100
    if cross and e50[i] > e200[i] and px > hi20:
        C.append(dict(sym=sym, px=px, tgt=hi252, up=up))
    if 0.05 <= dd < 0.20 and i >= 126 and px > c[i - 126] and r14 and r14 > 55:
        D.append(dict(sym=sym, px=px, dd=dd * 100, rsi=r14, up=up))
    if px < lo20 and e50[i] < e200[i]:
        S.append(dict(sym=sym, px=px, lo20=lo20, below=(px / lo20 - 1) * 100))
    # Setup F and F FORMING read FINISHED closes only (2026-12-02): F was tested on daily closes, and 16 of 118 live readings
    # since Sep 10 were gone by the close. In market hours the last bar is live, so F stays on the prior close until 4:15pm ET.
    fb = closes_only(b)
    if fb: _FB[fb[-1][0]] = _FB.get(fb[-1][0], 0) + 1          # which finished close this stock was read from (see f_bar in scan)
    if len(fb) != len(b):
        c = [x[1] for x in fb]; i = len(c) - 1; px = c[i]; hi252 = max(x[2] for x in fb[-252:]); dd = 1 - px / hi252; up = (hi252 / px - 1) * 100
        e10, e30, e50, e200 = ema(c, 10), ema(c, 30), ema(c, 50), ema(c, 200); trend = e10[i] > e30[i] and e50[i] > e200[i]
    if 0.20 <= dd < 0.45:
        if trend:
            rg = revenue_growth(sym)
            if rg is not None and rg > 0.25:
                F.append(dict(sym=sym, px=px, dd=dd * 100, tgt=hi252, up=up, rev=rg * 100, bar=fb[-1][0]))   # bar = the finished close it was read from
            else:
                blocked.append(dict(sym=sym, px=px, dd=dd * 100, up=up, rev=None if rg is None else rg * 100,
                                    why=f"revenue {rg*100:+.0f}%" if rg is not None else "no SEC data"))
        else:
            # F FORMING (2026-10-12): everything F needs except the 10/30 cross, and the 10 is rising
            # within 1.5% of the 30 -- a heads-up to get ready, never a buy
            near = e50[i] > e200[i] and e10[i] <= e30[i] and (e30[i] - e10[i]) / e30[i] <= 0.015 and e10[i] > e10[i - 3]
            blocked.append(dict(sym=sym, px=px, dd=dd * 100, up=up, why="trend broken", forming=near, tgt=hi252,
                                gap=(e30[i] - e10[i]) / e30[i] * 100))


_FB = {}                # {finished-close date: how many stocks of the last scan were read from it}


def f_bar_of(q):
    """The finished close the Setup F list was read from (alert memory, paper books): the date MOST of the scanned stocks were read
    from, so one late bar (QQQ's, or a few stocks') cannot hold the paper books back. QQQ's own finished bar when no stock was read."""
    return max(_FB, key=_FB.get) if _FB else (closes_only(q) or [(None,)])[-1][0]


def scan():
    err = []; _FB.clear()
    v = bars("^VIX", "6mo"); vc = [x[1] for x in v]
    q = bars("QQQ", "1y"); qc = [x[1] for x in q]
    vnow = vc[-1]
    if vnow < 16: regime, advice = "CALM", "Setup F edge is negative here. Run nothing new."
    elif vnow < 20: regime, advice = "NORMAL", "Setup F adds the most here (+10.76pp vs baseline). It pays more at 25+. No shorts."
    elif vnow < 25: regime, advice = "ELEVATED", "Setup F yes. Do NOT short — worst zone (−2.89pp)."
    else: regime, advice = "HIGH", "Everything live. Size up longs. Setup S works here."
    peaked = max(vc[-11:]) >= 25; falling = vc[-1] < vc[-2] < vc[-3]
    F, D, C, S, blocked = [], [], [], [], []
    global _LEDGER; _LEDGER = []
    for sym in UNIVERSE:
        try:
            check(sym, F, D, C, S, blocked)
            time.sleep(0.05)
        except Exception as e:
            err.append(f"{sym}: {str(e)[:40]}")
    for L in (F, D, C, blocked): L.sort(key=lambda r: -r["up"])
    return dict(date=str(datetime.date.today()),
                stamp=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                # how many names the scan actually evaluated. The page used to infer this
                # from the union of setup hits, which read "1 names" on a quiet day.
                universe=len(UNIVERSE), scanned=len(UNIVERSE) - len(err),
                vix=vnow, vix5=vc[-5:], vix_hi10=max(vc[-11:]), qqq=qc[-1],
                qdd=(qc[-1] / max(qc[-126:]) - 1) * 100, regime=regime, advice=advice,
                peaked=peaked, falling=falling, vix_fires=peaked and falling,
                f_bar=f_bar_of(q),
                F=F, D=D, C=C, S=S, blocked=blocked, errors=err, sectors=sectors(), today=today_trades(), taken=TAKEN, weekly=weekly_cross())


def signal_ledger(d, open_):
    """The decision ledger, prospective (2026-10-19): every price-rule candidate the scan saw today, with
    the rule inputs, the revenue value and its verdict (pass / fail / unknown), and whether the paper
    bot had cash for it. One line per candidate per day, appended, never rewritten. Public data only."""
    p = os.path.join(DOCS, "signal-ledger.jsonl"); today = d["date"]
    if os.path.exists(p) and any(json.loads(l).get("date") == today for l in open(p) if l.strip()): return 0
    held = {r["symbol"] for r in open_ if r.get("acct") == "bot" and r["status"] == "open"}
    lines = []
    for r in d.get("F", []):
        lines.append(dict(date=today, sym=r["sym"], px=round(r["px"], 2), dd=round(r["dd"], 1), trend=True, rev=round(r["rev"], 1), verdict="pass",
                          target=round(r["tgt"], 2), held=r["sym"] in held, rule="setup-f v1"))
    for r in d.get("blocked", []):
        why = r.get("why", "")
        verdict = "trend-fail" if why == "trend broken" else "unknown" if why == "no SEC data" else "fail"
        lines.append(dict(date=today, sym=r["sym"], px=round(r["px"], 2), dd=round(r["dd"], 1), trend=why != "trend broken", rev=(None if r.get("rev") is None else round(r["rev"], 1)),
                          verdict=verdict, forming=bool(r.get("forming")), held=r["sym"] in held, rule="setup-f v1"))
    with open(p, "a") as f:
        for x in lines: f.write(json.dumps(x) + "\n")
    return len(lines)


def _ncdf(x): return 0.5 * (1 + math.erf(x / math.sqrt(2)))
def bs_call(s, k, t, sig, r=0.04):
    """Black-Scholes call. Used to MARK open calls; at expiry it equals intrinsic."""
    if t <= 0 or sig <= 0: return max(0.0, s - k)
    d1 = (math.log(s / k) + (r + sig * sig / 2) * t) / (sig * math.sqrt(t)); d2 = d1 - sig * math.sqrt(t)
    return s * _ncdf(d1) - k * math.exp(-r * t) * _ncdf(d2)


def implied_vol(price, s, k, t):
    """The vol that makes bs_call equal `price` (bisection); None if no vol fits (price under intrinsic)."""
    if t <= 0 or price <= max(0.0, s - k * math.exp(-0.04 * t)): return None
    lo, hi = 0.01, 5.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if bs_call(s, k, t, mid) < price: lo = mid
        else: hi = mid
    return round((lo + hi) / 2, 4)


_CHAIN = {}
def chain_iv(sym, expiry, strike):
    """Implied vol of one call from the live Yahoo chain. None if unavailable. Cached per (sym, expiry)."""
    key = (sym, expiry)
    if key not in _CHAIN:
        _CHAIN[key] = {}
        try:
            import http.cookiejar
            if "_op" not in _CHAIN:
                op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                op.addheaders = [("User-Agent", "Mozilla/5.0")]
                try: op.open("https://fc.yahoo.com", timeout=10)
                except Exception: pass
                _CHAIN["_op"] = (op, op.open("https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=10).read().decode())
            op, crumb = _CHAIN["_op"]
            ts = int(datetime.datetime.fromisoformat(expiry).replace(tzinfo=datetime.timezone.utc).timestamp())
            rr = json.load(op.open(f"https://query2.finance.yahoo.com/v7/finance/options/{sym}?date={ts}&crumb={crumb}", timeout=25))
            for c in rr["optionChain"]["result"][0]["options"][0].get("calls", []):
                if c.get("impliedVolatility"): _CHAIN[key][float(c["strike"])] = float(c["impliedVolatility"])
        except Exception:
            pass
    iv = _CHAIN[key].get(float(strike))
    return max(0.05, min(3.0, iv)) if iv else None


# ---------------------------------------------------------------- option quotes
# Real quotes beat the Black-Scholes estimate. Tried in order; each one degrades to
# the next, so the page still works with no credentials at all:
#   1 Schwab   (SCHWAB_KEY / SCHWAB_SECRET / SCHWAB_REFRESH)  real bid/ask, the broker we trade at
#   2 Alpaca   (ALPACA_KEY / ALPACA_SECRET)                   real bid/ask, free tier
#   3 Yahoo chain IV  -> Black-Scholes                        no credentials needed
#   4 60-day realized vol -> Black-Scholes                    always available
def occ(sym, expiry, strike, pad=True, right="C"):
    """OCC option symbol. Schwab pads the root to 6 chars; Alpaca does not."""
    y, m, d = expiry.split("-")
    root = f"{sym:<6s}" if pad else sym
    return f"{root}{y[2:]}{m}{d}{right}{int(round(float(strike) * 1000)):08d}"

_TOK = {}
def schwab_quote(sym, expiry, strike, right="C"):
    """Mid of the real bid/ask from Schwab. None unless all three env vars are set."""
    k, sec, ref = (os.environ.get(x) for x in ("SCHWAB_KEY", "SCHWAB_SECRET", "SCHWAB_REFRESH"))
    if not (k and sec and ref): return None
    try:
        import base64, urllib.parse
        if "t" not in _TOK or time.time() > _TOK.get("exp", 0):
            body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": ref}).encode()
            auth = base64.b64encode(f"{k}:{sec}".encode()).decode()
            rq = urllib.request.Request("https://api.schwabapi.com/v1/oauth/token", data=body,
                                        headers={"Authorization": f"Basic {auth}",
                                                 "Content-Type": "application/x-www-form-urlencoded"})
            j = json.load(urllib.request.urlopen(rq, timeout=20))
            _TOK["t"] = j["access_token"]; _TOK["exp"] = time.time() + j.get("expires_in", 1800) - 60
        u = "https://api.schwabapi.com/marketdata/v1/quotes?symbols=" + urllib.request.quote(occ(sym, expiry, strike, right=right))
        rq = urllib.request.Request(u, headers={"Authorization": f"Bearer {_TOK['t']}"})
        j = json.load(urllib.request.urlopen(rq, timeout=20))
        q = list(j.values())[0].get("quote", {})
        b, a = q.get("bidPrice") or 0, q.get("askPrice") or 0
        return (b + a) / 2 if b > 0 and a > 0 else (q.get("lastPrice") or None)
    except Exception:
        return None

def alpaca_quote(sym, expiry, strike, right="C"):
    """Mid of the real bid/ask from Alpaca's free options feed. None without keys."""
    k, sec = os.environ.get("ALPACA_KEY"), os.environ.get("ALPACA_SECRET")
    if not (k and sec): return None
    try:
        o = occ(sym, expiry, strike, pad=False, right=right)
        rq = urllib.request.Request(
            f"https://data.alpaca.markets/v1beta1/options/quotes/latest?symbols={o}",
            headers={"APCA-API-KEY-ID": k, "APCA-API-SECRET-KEY": sec})
        q = json.load(urllib.request.urlopen(rq, timeout=20)).get("quotes", {}).get(o, {})
        b, a = q.get("bp") or 0, q.get("ap") or 0
        return (b + a) / 2 if b > 0 and a > 0 else None
    except Exception:
        return None

def option_mark(sym, expiry, strike, spot, dte, realized, right="C"):
    """(price, source-tag). Real quote if any source answers, else Black-Scholes."""
    for fn, tag in ((schwab_quote, "schwab"), (alpaca_quote, "alpaca")):
        v = fn(sym, expiry, strike, right)
        if v and v > 0: return v, tag
    iv = chain_iv(sym, expiry, strike) if right == "C" else None   # chain_iv reads calls only
    if iv and iv < 0.10: iv = None   # ponytail: a failed IV solve returns its 5% floor -> priced calls at a quarter of real; use realized vol
    t = max(0.0, dte) / 365; c = bs_call(spot, float(strike), t, iv or realized)
    if right == "P": c = max(0.0, c - spot + float(strike) * math.exp(-0.04 * t))   # put-call parity
    return c, ("iv" if iv else "est")


SECTORS = {"XLK": "Technology", "XLF": "Financials", "XLV": "Health Care", "XLY": "Consumer Disc",
           "XLP": "Staples", "XLE": "Energy", "XLI": "Industrials", "XLB": "Materials",
           "XLU": "Utilities", "XLRE": "Real Estate", "XLC": "Communications"}

_HOLD = {}
def holdings(sym):
    """Top-10 holdings of a sector ETF, from Yahoo. Cached per run, [] on failure."""
    if sym in _HOLD: return _HOLD[sym]
    out = []
    try:
        import http.cookiejar
        if "_op" not in _HOLD:
            op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            op.addheaders = [("User-Agent", "Mozilla/5.0")]
            try: op.open("https://fc.yahoo.com", timeout=10)
            except Exception: pass
            _HOLD["_op"] = (op, op.open("https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=10).read().decode())
        op, crumb = _HOLD["_op"]
        j = json.load(op.open(
            f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{sym}?modules=topHoldings&crumb={crumb}", timeout=25))
        for h in j["quoteSummary"]["result"][0]["topHoldings"].get("holdings", []):
            out.append(dict(sym=h["symbol"], name=h.get("holdingName", ""),
                            pct=round(h["holdingPercent"]["raw"] * 100, 2)))
    except Exception:
        pass
    _HOLD[sym] = out
    return out

def sectors():
    """The leadership board. CONTEXT ONLY — rotation was tested twice and carries no
    signal (thesis/rotation.md): buying last month's leader loses to SPY by 0.25pp, and
    86% of leadership spells last exactly one month. The history grid exists to make
    that churn visible, not to be traded."""
    WEEKS, STEP = 10, 5                       # ten weekly snapshots, one per 5 sessions
    try:
        spy = bars("SPY"); sc = [x[1] for x in spy]
        if len(sc) < 300: return []
    except Exception:
        return []
    px = {}
    for sym in SECTORS:
        try:
            b = bars(sym); c = [x[1] for x in b]
            if len(c) >= 300: px[sym] = c
        except Exception:
            continue
    if len(px) < 8: return []
    n = min(len(v) for v in px.values())
    # rank on 21-session return at each weekly snapshot, most recent first
    hist = []
    for w in range(WEEKS):
        k = n - 1 - w * STEP
        if k - 21 < 0: break
        r = {sym: c[k] / c[k - 21] - 1 for sym, c in px.items()}
        hist.append([sym for sym in sorted(r, key=lambda x: -r[x])])
    if not hist: return []
    now, wk_ago = hist[0], hist[min(1, len(hist) - 1)], 
    mo_ago = hist[min(4, len(hist) - 1)]
    spy_1m = sc[-1] / sc[-22] - 1
    out = []
    for sym, name in SECTORS.items():
        if sym not in px: continue
        c = px[sym]; e50, e200 = ema(c, 50), ema(c, 200)
        out.append(dict(sym=sym, name=name, px=c[-1],
                        gap=(e50[-1] / e200[-1] - 1) * 100,
                        up=e50[-1] > e200[-1],
                        rel=((c[-1] / c[-22] - 1) - spy_1m) * 100,
                        rank=now.index(sym) + 1,
                        d_week=wk_ago.index(sym) - now.index(sym),
                        d_month=mo_ago.index(sym) - now.index(sym),
                        track=[h.index(sym) + 1 for h in hist],
                        hold=holdings(sym),
                        ours=sorted(x["sym"] for x in holdings(sym) if x["sym"] in set(UNIVERSE))))
    out.sort(key=lambda r: r["rank"])
    # how much churn is in the window?
    churn = sum(1 for a, b in zip(hist, hist[1:]) if a[0] != b[0])
    for r in out: r["churn"] = f"{churn} of {len(hist)-1}"
    return out

# Trades of the day — the four Arrington asked to track on 2026-09-17, in his format.
# cost/breakeven/target are fixed at entry; `now` and `profit` are marked each scan.
# Trades actually taken with real money, closed. Each links to its post-mortem.
# The lesson column is the one sentence worth carrying forward.
TAKEN = [
    dict(sym="PYPL", contract="53 Call 9/25", n=2, paid=1.66, cost=332,
         opened="2026-09-10", closed="2026-09-11", exit=1.91,
         pl=50, pct=15.1, setup=None,
         lesson="Cut early on a trade with no setup behind it. The exit was the reason it won.",
         link=None),
    dict(sym="BABA", contract="109 Call 10/2", n=1, paid=4.35, cost=435,
         opened="2026-09-14", closed="2026-09-16", exit=3.39,
         pl=-96, pct=-22.1, setup=None,
         lesson="Stop was 1.38% from entry against a 1.40% median day. A 5% stop was never touched and returns +$220.",
         link="trades/2026-09-14-BABA-109C.html"),
    dict(sym="QQQ", contract="748 Call 9/25", n=1, paid=2.27, cost=227,
         opened="2026-09-23", closed="2026-09-23", exit=1.14,
         pl=-113, pct=-49.8, setup=None,
         lesson="Bought the day after a $20 jump, near the open high, 2 days to expiry. No setup fired on QQQ.",
         link=None),
]

TODAY = [
    dict(sym="SG",   kind="call",   strike=3,   expiry="2028-01-21", prem=4.60, n=1,
         target=17.60, odds=None,
         why="Conviction hold, not a signal. Revenue +4.4% sits in the flat zone no setup wants.",
         exit="No mechanical exit. 491 days. Sell if the thesis on the business changes.",
         kills="A close under $5.67, the 2026 low. Below that the recovery case is gone.", kill=5.67),
    dict(sym="NOW",  kind="shares", strike=None, expiry=None,        prem=139.29, n=4,
         target=194.73, odds=83,
         why="The only real Setup F. 50/200 cross held through the Fed. Revenue +29.4%.",
         exit="Reach $194.73, then FLOOR it there — do not sell. Close only if it falls back to the floor, or at 252 sessions.",
         kills="Nothing. No stop, by design — six tests say stops make this worse."),
    dict(sym="QCOM", kind="call",   strike=240, expiry="2026-11-20", prem=3.92, n=1,
         target=253.72, odds=None,
         why="Setup C fired 09-15 but breadth fails and revenue +4% fails F. Up 12.6% in ten sessions — this is the chase.",
         exit="Sell at +100% or by Nov 13, a week before expiry. Do not hold into the last week.",
         kills="A close back under $180, which would undo the breakout that produced the signal.", kill=180, sell_by="2026-11-13"),
    dict(sym="SNAP", kind="call",   strike=5,   expiry="2028-01-21", prem=2.34, n=2,
         target=12.34, odds=None,
         why="Halfway state: 50 EMA needs 44c to cross the 200. Revenue +15.7%, under F's +25% bar.",
         exit="No mechanical exit. 491 days is the whole point — it buys time for the cross.",
         kills="A close under $4.71, the 2026 low. The halfway state would become all-trends-down, which hits 39%.", kill=4.71),
]
def card_dead(t, spot, days, today=None):
    """Pure. True when the card's own kill price, sell-by date or expiry has passed."""
    today = today or str(datetime.date.today())
    return bool((t.get("kill") and spot < t["kill"]) or (t.get("sell_by") and t["sell_by"] < today) or (days is not None and days < 0))


def today_trades():
    """Mark each of the four. Returns [] if prices fail rather than half a table."""
    out = []
    for t in TODAY:
        try:
            spot = bars(t["sym"])[-1][1]
        except Exception:
            continue
        cost = t["prem"] * (100 if t["kind"] == "call" else 1) * t["n"]
        be   = (t["strike"] + t["prem"]) if t["kind"] == "call" else t["prem"]
        val  = (max(0.0, t["target"] - t["strike"]) * 100 * t["n"]) if t["kind"] == "call" else t["target"] * t["n"]
        if t["kind"] == "call":
            plain = (f'Buy {t["n"]} {t["sym"]} call{"s" if t["n"] > 1 else ""}, ${t["strike"]:g} strike, '
                     f'expires {datetime.date.fromisoformat(t["expiry"]).strftime("%b %d, %Y")}.')
        else:
            plain = f'Buy {t["n"]} shares of {t["sym"]}.'
        days = (datetime.date.fromisoformat(t["expiry"]) - datetime.date.today()).days if t["expiry"] else None
        if card_dead(t, spot, days): continue   # a card its own rules killed (QCOM under $180 after Nov 13, 2026-11-17) must not show
        out.append(dict(sym=t["sym"], kind=t["kind"], plain=plain, why=t["why"],
                        exit=t["exit"], kills=t["kills"], odds=t["odds"], days=days,
                        now=spot, target=t["target"], cost=cost, be=be,
                        loss=(-cost if t["kind"] == "call" else None),
                        profit=val - cost, ret=(val / cost - 1) * 100 if cost else 0,
                        move=(t["target"] / spot - 1) * 100,
                        strike=t["strike"], expiry=t["expiry"], n=t["n"], prem=t["prem"]))
    return out


def weekly_cross():
    """Weekly 10/30 EMA cross. WATCHLIST ONLY — tested 2026-09-18 and it does not pass:
    +2.27pp raw at 13 weeks but +0.49pp ex-top-5, p=0.363. It is kept because it is by far
    the best-behaved member of the EMA-cross family: the DAILY version of the same signal
    is -0.97pp and p=0.991. Weekly beats daily by 3.2pp. That is worth watching, not trading."""
    out = []
    for sym in UNIVERSE:
        try:
            d = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=5y&interval=1wk")
            q = d["chart"]["result"][0]["indicators"]["quote"][0]
            rows = [(c, h) for c, h in zip(q["close"], q["high"]) if c and h]
            if len(rows) < 60: continue
            c = [x[0] for x in rows]; h = [x[1] for x in rows]
            e10, e30 = ema(c, 10), ema(c, 30); i = len(c) - 1
            hi = max(h[-52:]); dd = (1 - c[i] / hi) * 100
            gap = (e10[i] - e30[i]) / c[i] * 100
            state = ("crossed" if (e10[i] > e30[i] and e10[i-4] <= e30[i-4])
                     else "near" if -6 < gap < 0 else None)
            if not state: continue
            out.append(dict(sym=sym, px=c[i], gap=gap, dd=dd, hi=hi,
                            up=(e30[i] > e30[i-4]), state=state,
                            band=(20 <= dd <= 45)))
        except Exception:
            continue
    out.sort(key=lambda r: (r["state"] != "crossed", -r["gap"]))
    return out


def expired(exp, ny):
    """An option is finished only after its expiry day's 4pm ET close (not the evening or morning before)."""
    return ny.date() > exp or (ny.date() == exp and ny.hour >= 16)


def mark_trades():
    """Mark every open paper trade, auto-close on target / timeout / expiry, write trades.csv back."""
    rows = list(csv.DictReader(open(TRADES))) if os.path.exists(TRADES) else []
    ny = datetime.datetime.now(ZoneInfo("America/New_York")); today = ny.date(); open_, closed = [], []
    for r in rows:
        try:
            b = bars(r["symbol"]); after = [x for x in b if x[0] > r["opened"]]
            spot = b[-1][1]; entry = float(r["entry"]); tgt = float(r["target"] or 0)
            sessions = len(after)
            # the paper bot's broker orders own its exits; autotrade.py syncs them in
            if r["status"] == "open" and r.get("acct") not in ("paper-auto", "bot", "bot-leaps"):
                if r["kind"] == "shares":
                    # arm a floor at the target the first time the high touches it;
                    # close only if a later low falls back to that floor (or at 252)
                    armed_i = next((n for n, x in enumerate(after) if x[2] >= tgt), None) if tgt else None
                    floor_hit = next((x for x in after[armed_i + 1:] if x[3] <= tgt), None) if armed_i is not None else None
                    if floor_hit:
                        r.update(status="closed", closed=floor_hit[0], exit=f"{tgt:.2f}",
                                 pl_pct=f"{(tgt/entry-1)*100:.1f}", note=(r["note"] + " · floored at target").strip(" ·"))
                    elif sessions >= 252:
                        r.update(status="closed", closed=b[-1][0], exit=f"{spot:.2f}",
                                 pl_pct=f"{(spot/entry-1)*100:.1f}", note=(r["note"] + " · 252-session timeout").strip(" ·"))
                else:  # call or put, marked at intrinsic on the expiry-day close
                    K = float(r["strike"]); exp = datetime.date.fromisoformat(r["expiry"])
                    sx = next((x[1] for x in reversed(b) if x[0] <= r["expiry"]), spot)
                    intr = max(0.0, K - sx) if r["kind"] == "put" else max(0.0, sx - K)
                    if expired(exp, ny):
                        r.update(status="closed", closed=str(exp), exit=f"{intr:.2f}",
                                 pl_pct=f"{(intr/entry-1)*100:.1f}", note=(r["note"] + " · expired at intrinsic").strip(" ·"))
            if r["status"] == "open":
                if r["kind"] == "shares":
                    now = spot; pl = (spot / entry - 1) * 100; to_t = (tgt / spot - 1) * 100 if tgt else None
                    prog = max(0, min(1, (spot - entry) / (tgt - entry))) if tgt and tgt > entry else 0
                    armed = tgt and any(x[2] >= tgt for x in after)
                    extra = dict(now=now, pl_pct=pl, to_target=to_t, progress=prog, sessions=sessions, armed=bool(armed))
                else:
                    K = float(r["strike"]); exp = datetime.date.fromisoformat(r["expiry"])
                    c60 = [x[1] for x in b[-61:]]
                    sig = max(0.15, min(1.5, (sum((math.log(c60[j + 1] / c60[j])) ** 2 for j in range(len(c60) - 1)) / max(1, len(c60) - 1)) ** 0.5 * math.sqrt(252)))
                    dte = (exp - today).days
                    put = r["kind"] == "put"
                    est, src = option_mark(r["symbol"], r["expiry"], K, spot, dte, sig, "P" if put else "C")
                    ceq = est + spot - K * math.exp(-0.04 * dte / 365) if put else est   # IV solver takes a call price
                    extra = dict(now=est, pl_pct=(est / entry - 1) * 100, spot=spot, intrinsic=max(0.0, K - spot) if put else max(0.0, spot - K),
                                 dte=dte, sessions=sessions, mark=src, iv=implied_vol(ceq, spot, K, dte / 365) or sig)   # iv: for docs/calc.html
                open_.append({**r, **extra})
            else:
                closed.append({**r, "result": "win" if float(r["pl_pct"] or 0) > 0 else "loss"})
        except Exception as e:
            open_.append({**r, "error": str(e)[:40]})
    with open(TRADES, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TCOLS); w.writeheader()
        for r in rows: w.writerow({k: r.get(k, "") for k in TCOLS})
    closed.sort(key=lambda r: r["closed"], reverse=True)
    return open_, closed


def week(d, hist, closed, open_):
    days = hist[-5:]
    cut = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    wk_closed = [r for r in closed if r["closed"] >= cut]
    by = {}
    for r in wk_closed:
        s = by.setdefault(r["setup"], dict(wins=0, losses=0, pl=[]))
        s["wins" if r["result"] == "win" else "losses"] += 1; s["pl"].append(float(r["pl_pct"]))
    unreal = {}
    for r in open_:
        if "pl_pct" in r and isinstance(r["pl_pct"], (int, float)):
            unreal.setdefault(r["setup"], []).append(r["pl_pct"])
    verdict = {}
    for k in set(list(by) + list(unreal)):
        b = by.get(k, dict(wins=0, losses=0, pl=[])); u = unreal.get(k, [])
        verdict[k] = dict(wins=b["wins"], losses=b["losses"],
                          closed_mean=(sum(b["pl"]) / len(b["pl"])) if b["pl"] else None,
                          open_n=len(u), open_mean=(sum(u) / len(u)) if u else None)
    produced = sorted({(x["date"], s, k) for x in days for k in ("F", "D", "C", "S") for s in x.get(k, [])})
    return dict(days=days, closed=wk_closed, by_setup=verdict,
                produced=[dict(date=a, sym=b, setup=c) for a, b, c in produced])


# ── the report ─────────────────────────────────────────────────────────────────
# Everything else on this site says what is true right now. This says what
# changed and what it means, which is the only thing a daily scan cannot tell you.
#
# Four obligations, borrowed and kept honest:
#   notice a relationship you could miss · distinguish a changed number from a
#   changed situation · say why a number matters in YOUR plan · make an unresolved
#   decision obvious without making it for you.
#
# The plan's own constants. Update BALANCE when you deposit or the account moves;
# nothing else on this site knows what your account is actually worth.
# start is the real balance on the day the plan began, not a round number. The
# $8,500 the plan was drafted with was an estimate; this is the account.
PLAN = dict(start=8355.13, deposit=1000.0, target=30000.0,
            target_date="2027-12-01", started="2026-09-20",
            balance=14529.91, balance_as_of="2026-10-21",   # Schwab Futures ...116 total 10-21 10:22 PM CT (cash $10,802.43); all accounts $14,591.23
            # add {"date": "2026-10-01", "amt": 1000} each time one lands
            deposits=[{"date": "2026-09-22", "amt": 1200.0}, {"date": "2026-10-05", "amt": 1840.0},
                      {"date": "2026-10-19", "amt": 2016.45}])   # 10-19: derived (day change $2,109.07 minus equities +$92.62); Arrington to confirm the exact amount


REPORT_STATE = os.path.join(DOCS, ".report-state.json")


def _clean(t):
    """Did this trade follow the rules that existed when it was opened?
    Outcome is deliberately not consulted."""
    bad = []
    if (t.get("setup") or "none") in ("none", "", None): bad.append("no setup")
    if t.get("kind") == "call" and t.get("opened") and t.get("expiry"):
        try:
            held = (datetime.date.fromisoformat(t["expiry"])
                    - datetime.date.fromisoformat(t["opened"])).days
            if held < 45: bad.append(f"{held} days at entry")
        except Exception: pass
    return (not bad), bad


def week_key(iso):
    y, w, _ = datetime.date.fromisoformat(iso).isocalendar()
    return f"{y}-W{w:02d}"


def report(d, hist, open_, closed):
    """A week, with last week beside it. Before and after is the whole device —
    a number on its own says nothing, the same number twice says everything."""
    today = datetime.date.fromisoformat(d["date"])
    wk = week_key(d["date"])
    period = [x for x in hist if week_key(x["date"]) == wk]
    mon = today - datetime.timedelta(days=today.weekday())
    fri = mon + datetime.timedelta(days=4)
    final = today.weekday() >= 4 and datetime.datetime.now(ZoneInfo("America/New_York")).hour >= 16   # Friday after the 4pm ET close

    prev = {}
    if os.path.exists(REPORT_STATE):
        try: prev = json.load(open(REPORT_STATE))
        except Exception: prev = {}
    weeks = prev.get("weeks") or []
    before = next((w for w in reversed(weeks) if w.get("week") != wk), None)

    # ── where you are ─────────────────────────────────────────────────────────
    real_open = [r for r in open_ if r["acct"] == "real"]
    paper_open = [r for r in open_ if r["acct"] != "real"]
    def avg(rows):
        v = [r["pl_pct"] for r in rows if r.get("pl_pct") is not None]
        return round(sum(v) / len(v), 1) if v else None
    taken = d.get("taken", [])
    now = dict(
        week=wk, date=d["date"],
        balance=PLAN["balance"],
        real_pl=avg(real_open), paper_pl=avg(paper_open),
        real_net=sum(t.get("pl", 0) for t in taken),
        open_n=len(open_), real_n=len(real_open),
        fired=len([x for x in period if x["F"] or x["vix_fires"]]),
        sessions=len(period),
        pos={r["id"]: dict(sym=r["symbol"], kind=r.get("kind"), strike=r.get("strike"),
                           dte=r.get("dte"), now=r.get("now"), pl=r.get("pl_pct"),
                           acct=r["acct"], setup=r.get("setup")) for r in open_},
    )

    def pair(label, key, fmt="pct", sub=""):
        b = (before or {}).get(key)
        a = now.get(key)
        return dict(label=label, before=b, after=a, fmt=fmt, sub=sub,
                    delta=(None if (b is None or a is None) else round(a - b, 2)))

    changed = [
        pair("Account", "balance", "money", "hand-entered"),
        pair("Open · real", "real_pl", "pct", f"{now['real_n']} position" + ("" if now["real_n"] == 1 else "s")),
        pair("Open · paper", "paper_pl", "pct", f"{len(paper_open)} positions"),
        pair("Closed real money", "real_net", "money", f"{len(taken)} trades"),
    ]

    # ── trades this week ──────────────────────────────────────────────────────
    week_trades = []
    for t in taken:
        if t.get("closed") and mon.isoformat() <= t["closed"] <= fri.isoformat():
            week_trades.append(dict(sym=t["sym"], what=t.get("contract"), act="closed",
                                    on=t["closed"], pl=t.get("pl"), pct=t.get("pct")))
    for r in open_:
        if r.get("opened") and mon.isoformat() <= r["opened"] <= fri.isoformat():
            week_trades.append(dict(sym=r["symbol"],
                                    what=(f"{r.get('strike')}C {r.get('expiry')}" if r.get("kind") == "call"
                                          else "shares"),
                                    act="opened", on=r["opened"], pl=None, pct=r.get("pl_pct")))
    week_trades.sort(key=lambda x: x["on"])

    # ── positions, before and after ───────────────────────────────────────────
    bpos = (before or {}).get("pos") or {}
    rows = []
    for pid, p in now["pos"].items():
        b = bpos.get(pid)
        rows.append(dict(sym=p["sym"], kind=p["kind"], strike=p["strike"], dte=p["dte"],
                         acct=p["acct"], setup=p["setup"],
                         before=(b or {}).get("now"), after=p["now"],
                         before_pl=(b or {}).get("pl"), after_pl=p["pl"],
                         isnew=b is None))
    rows.sort(key=lambda r: (r["acct"] != "real", -(r["after_pl"] or -999)))
    gone = [dict(sym=b["sym"], kind=b.get("kind"), pl=b.get("pl"))
            for pid, b in bpos.items() if pid not in now["pos"]]

    # ── notes ─────────────────────────────────────────────────────────────────
    real_all = [dict(sym=t["sym"], setup=t.get("setup"), kind="call", opened=t.get("opened"),
                     expiry=None) for t in taken]
    for r in real_open:
        real_all.append(dict(sym=r["symbol"], setup=r.get("setup"), kind=r.get("kind"),
                             opened=r.get("opened"), expiry=r.get("expiry")))
    for t in real_all: t["ok"], t["broke"] = _clean(t)
    broke = [t for t in real_all if not t["ok"]]

    notes = []
    if broke and len(broke) == len(real_all) and real_all:
        notes.append(f"All {len(real_all)} real trades so far were taken outside the rules "
                     f"({', '.join(sorted({b for t in broke for b in t['broke']}))}). "
                     f"The scanner fired on {now['fired']} of {now['sessions']} sessions this week. "
                     f"The gap is between what it found and what was bought.")
    win_broke = [r for r in real_open if (r.get("pl_pct") or 0) > 0 and not _clean(r)[0]]
    if win_broke:
        w = win_broke[0]
        notes.append(f"{w['symbol']} is up {w['pl_pct']:.1f}% on a trade that broke a rule going in. "
                     f"A good outcome is not a good decision.")
    decay = sorted([r for r in open_ if r.get("kind") == "call" and (r.get("dte") or 99) <= 21],
                   key=lambda r: r["dte"])
    if decay:
        notes.append(f"{len(decay)} call{'s' if len(decay) > 1 else ''} under 21 days: "
                     + ", ".join(f"{r['symbol']} {r['dte']}d" for r in decay)
                     + ". The rule cannot undo a position you already own — it only says do not add another.")
    if len(taken) < 20:
        notes.append(f"{len(taken)} closed real trades is a tally, not a track record. "
                     f"Until there are more, the deposits are what move the account.")

    # ── the goal ──────────────────────────────────────────────────────────────
    deposited = sum(x["amt"] for x in PLAN["deposits"])
    goal = dict(balance=PLAN["balance"], target=PLAN["target"],
                pct=round(PLAN["balance"] / PLAN["target"] * 100, 1),
                to_go=round(PLAN["target"] - PLAN["balance"]),
                target_date=PLAN["target_date"],
                floor=round(PLAN["start"] + deposited), deposits=PLAN["deposits"],
                need=round((PLAN["target"] - PLAN["start"] - PLAN["deposit"] * 15) / 15),
                as_of=PLAN["balance_as_of"])

    weeks = [w for w in weeks if w.get("week") != wk][-11:] + [now]
    json.dump(dict(weeks=weeks), open(REPORT_STATE, "w"), indent=1)

    return dict(week=wk, final=final, from_=mon.isoformat(), to_=fri.isoformat(),
                had_before=before is not None,
                before_week=(before or {}).get("week"), before_date=(before or {}).get("date"),
                here=dict(balance=PLAN["balance"], as_of=PLAN["balance_as_of"],
                          open_n=len(open_), real_n=len(real_open),
                          real_pl=now["real_pl"], paper_pl=now["paper_pl"],
                          fired=now["fired"], sessions=now["sessions"]),
                changed=changed, trades=week_trades, positions=rows, gone=gone,
                notes=notes, goal=goal)


# ── charts ─────────────────────────────────────────────────────────────────────
# bars() already cached every name's 2-year history while the scan ran, so this
# costs one extra fetch (the S&P) and writes only the names you actually hold or
# that fired. 51 charts of names you do not own would go stale and never be opened.
def flags(h, l, c):
    """Bull and bear flags (Setup G note, 2026-10-03; rule fixed before testing):
      pole     close moves 15%+ in 15 sessions or fewer (bear: falls 15%+)
      flag     the next 5-20 sessions drift against the pole in a channel: the line through the highs
               and the line through the lows both slope against the pole (or flat), and the flag gives
               back no more than half the pole
      breakout first close through the flag's far line (bull: above the top line) -> signal
      target   breakout + pole height (the "measured move"); stop = the flag's other edge
    Returns [dict(kind, p0, p1, f1, top=(y at p1, y at f1), bot=(...), brk index or None, target, stop)]."""
    def fit(ys):
        n = len(ys); mx = (n - 1) / 2; my = sum(ys) / n
        sl = sum((i - mx) * (y - my) for i, y in enumerate(ys)) / sum((i - mx) ** 2 for i in range(n))
        return sl, my - sl * mx
    out, i = [], 15
    while i < len(c) - 5:
        found = None
        for bull in (True, False):
            lo = min(range(i - 15, i), key=lambda k: c[k]) if bull else max(range(i - 15, i), key=lambda k: c[k])
            move = c[i] / c[lo] - 1
            if (move < 0.15) if bull else (move > -0.15): continue
            if c[i] != (max if bull else min)(c[lo:i + 1]): continue
            for L in range(20, 4, -1):          # the longest flag that holds
                j = i + L
                if j >= len(c): continue
                hs, ls = h[i + 1:j + 1], l[i + 1:j + 1]
                (sh, ih), (sl_, il) = fit(hs), fit(ls)
                pole = abs(c[i] - c[lo])
                giveback = (c[i] - min(ls)) if bull else (max(hs) - c[i])
                if (sh > 0 or sl_ > 0) if bull else (sh < 0 or sl_ < 0): continue
                if giveback > pole / 2: continue
                if not all((x <= ih + sh * k * 1.0 + 0.02 * c[i]) for k, x in enumerate(hs)) or \
                   not all((x >= il + sl_ * k - 0.02 * c[i]) for k, x in enumerate(ls)): continue
                brk = None
                for k in range(j + 1, min(len(c), j + 6)):
                    edge = (ih + sh * (k - i - 1)) if bull else (il + sl_ * (k - i - 1))
                    if (c[k] > edge) if bull else (c[k] < edge): brk = k; break
                    if (c[k] < il + sl_ * (k - i - 1)) if bull else (c[k] > ih + sh * (k - i - 1)): break
                top = (ih, ih + sh * (L - 1)); bot = (il, il + sl_ * (L - 1))
                found = dict(kind="bull flag" if bull else "bear flag", p0=lo, p1=i, f1=j, top=top, bot=bot, brk=brk,
                             target=(c[brk] + pole if bull else c[brk] - pole) if brk else None,
                             stop=(bot[1] if bull else top[1]))
                break
            if found: break
        if found: out.append(found); i = found["f1"] + 1
        else: i += 1
    return out


def ihs(h, l, c, since=0):
    """Pattern #7, inverse head & shoulders neckline breakout -- the rule tested in
    thesis/patterns/ihs_cup_test.py (beat random entries on 15m/30m/4h/daily after costs, both
    halves). Same in bars on any timeframe: the left rim is a swing high (top of 5 bars each side)
    and IS the flat neckline; head = lowest low 10-120 bars later, cup 3+ ATR deep and under 30%;
    shoulders 0.5+ ATR above the head and within 1.5 ATR of each other; nothing closes over the
    neckline before the breakout. Entry = first close over it; stop = right-shoulder low;
    target = neckline + depth. Exit (ihs_trail_test.py): at the target do not sell, trail 2 ATR."""
    n = len(c); tr = [h[0] - l[0]] + [max(h[k], c[k - 1]) - min(l[k], c[k - 1]) for k in range(1, n)]
    A, a = [], tr[0]
    for x in tr: a += (x - a) / 14; A.append(a)
    out, used = [], set()
    for r in range(5, n - 20):
        if h[r] != max(h[r - 5:r + 6]): continue
        neck, end = h[r], min(n - 1, r + 121)
        if r + 10 >= end: continue
        hd = min(range(r + 10, end), key=lambda k: l[k])
        if hd in used or hd - 3 <= r + 1: continue
        depth = neck - l[hd]
        if depth < 3 * A[hd] or depth > 0.3 * neck or max(c[r + 1:hd + 1]) > neck: continue
        bo = next((k for k in range(hd + 4, min(n, hd + 121)) if c[k] > neck), None)
        if bo is None or bo < since: continue
        ls = min(range(r + 1, hd - 2), key=lambda k: l[k]); rs = min(range(hd + 3, bo), key=lambda k: l[k])
        if l[ls] < l[hd] + 0.5 * A[hd] or l[rs] < l[hd] + 0.5 * A[hd] or abs(l[ls] - l[rs]) > 1.5 * A[hd] or l[rs] >= c[bo]: continue
        used.add(hd)
        out.append(dict(rim=r, ls=ls, hd=hd, rs=rs, b=bo, neck=neck, target=neck + depth, stop=l[rs], atr=A[-1]))
    return out


FORMING_STATE = os.path.join(DOCS, ".forming-state.json")


def new_forming(d):
    """F FORMING names not announced in the last 30 days (revenue still has to pass when it fires)."""
    st = json.load(open(FORMING_STATE)) if os.path.exists(FORMING_STATE) else {}
    today = datetime.date.fromisoformat(d["date"]); out = []
    for b in d.get("blocked", []):
        if not b.get("forming"): continue
        last = st.get(b["sym"])
        if last and (today - datetime.date.fromisoformat(last)).days < 30: continue
        st[b["sym"]] = d["date"]; out.append(b)
    json.dump(st, open(FORMING_STATE, "w"))
    return out


IHS_STATE = os.path.join(DOCS, ".ihs-state.json"); IHS_LOG = os.path.join(DOCS, "ihs-paper.json")


def bar_close(k, tf):
    """Pure. When the 30-minute or 4-hour bar that starts at `k` (New York time) ends."""
    return k + datetime.timedelta(minutes=30) if tf == "30-MIN" else k.replace(hour=13, minute=30) if k.hour < 13 else k.replace(hour=16, minute=0)


def check_ihs(syms=("QQQ", "SPY"), now=None):
    """Live #7 alerts (2026-10-06, paper test): a NEW inverse H&S neckline break on the 30-minute
    or 4-hour chart, in the last 2 bars, once each. Logged to docs/ihs-paper.json for the review."""
    from zoneinfo import ZoneInfo
    NY = ZoneInfo("America/New_York"); now = now or datetime.datetime.now(NY); seen = set(json.load(open(IHS_STATE))) if os.path.exists(IHS_STATE) else set()
    log = json.load(open(IHS_LOG)) if os.path.exists(IHS_LOG) else []; hits = []; gone = []
    for sym in syms:
        q = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=60d&interval=15m")["chart"]["result"][0]
        o = q["indicators"]["quote"][0]; b = []
        for i, t in enumerate(q["timestamp"]):
            z = datetime.datetime.fromtimestamp(t, NY)
            if o["close"][i] is None or not ((9, 30) <= (z.hour, z.minute) < (16, 0)): continue
            b.append((z, o["high"][i], o["low"][i], o["close"][i]))
        for tf, key in (("30-MIN", lambda z: z.replace(minute=0 if z.minute < 30 else 30)),
                        ("4-HOUR", lambda z: z.replace(hour=9 if (z.hour, z.minute) < (13, 30) else 13, minute=30))):
            g = {}
            for z, hi, lo, cl in b:
                k = key(z)
                if k not in g: g[k] = [k, hi, lo, cl]
                else: g[k][1] = max(g[k][1], hi); g[k][2] = min(g[k][2], lo); g[k][3] = cl
            bb = [g[k] for k in sorted(g)]
            # 2026-12-02: finished bars only, as tested; on 11-30 a 2-minute-old bar sent a break that its close did not keep
            # shortcut: on an early-close day the last 4-hour bar waits for the usual 4pm end; use a market calendar if that matters
            bb = [x for x in bb if bar_close(x[0], tf) <= now]
            # an alerted pattern is INVALIDATED by the first finished close under its stop; told once, and only while it is news (2 hours)
            for x in log:
                if x["sym"] != sym or x["tf"] != tf or x.get("ended"): continue
                bad = next((y for y in bb if y[0].strftime("%Y-%m-%d %H:%M") > x["at"] and y[3] < x["stop"]), None)
                if bad:
                    end = bar_close(bad[0], tf); x["ended"] = f"stop {end:%Y-%m-%d %H:%M}"
                    if now - end <= datetime.timedelta(hours=2): gone.append({**x, "close": round(bad[3], 2), "when": end.astimezone(ZoneInfo("America/Chicago")).strftime("%-I:%M %p CT")})
                elif x["at"][:10] < str((now - datetime.timedelta(days=14)).date()): x["ended"] = "aged out"   # stop watching after two weeks
            for p in ihs([x[1] for x in bb], [x[2] for x in bb], [x[3] for x in bb], since=len(bb) - 2):
                when = bb[p["b"]][0].strftime("%Y-%m-%d %H:%M"); k = f"{sym}|{tf}|{when}"
                if k in seen: continue
                seen.add(k)
                e = bb[p["b"]][3]; risk = e - p["stop"]; cap = round(PLAN["balance"] * 0.07 / 50) * 50
                bar_end = bb[p["b"]][0] + (datetime.timedelta(minutes=60) if tf == "30-MIN" else datetime.timedelta(hours=0))
                if tf == "4-HOUR": bar_end = bb[p["b"]][0].replace(hour=16, minute=0)   # 4-hour: good for the day
                CT = ZoneInfo("America/Chicago")
                x = dict(sym=sym, tf=tf, at=when, entry=round(e, 2), neck=round(p["neck"], 2), head=round(bb[p["hd"]][2], 2),
                         stop=round(p["stop"], 2), target=round(p["target"], 2), trail=round(2 * p["atr"], 2),
                         qty=int(cap // e), cap=cap, risk=round(risk, 2), chase=round(e + 0.25 * risk, 2),
                         asof=bar_close(bb[p["b"]][0], tf).astimezone(CT).strftime("%-I:%M %p CT"),
                         valid=bar_end.astimezone(CT).strftime("%-I:%M %p CT") + (" (already passed)" if bar_end <= now else ""))
                hits.append(x); log.append(x)
    json.dump(sorted(seen), open(IHS_STATE, "w")); json.dump(log, open(IHS_LOG, "w"), indent=1)
    return hits, gone


def trendlines(D, h, l, c, look=252, w=10):
    """Trendlines like a hand-drawn chart (2026-10-03), from the last `look` sessions:
      resistance  from the 1-year high, through the later swing high that keeps every other swing
                  high under the line (falling)
      support     from the 1-year low, through the later swing low that keeps every other swing
                  low over the line (rising); shaded underneath
      channel     a line parallel to resistance through the lowest low after the high, only when a
                  second swing low also sits within 3% of it
    Swing high/low = the highest high / lowest low of the w sessions on each side. A close through
    resistance (or support) is marked as a break. Chart notes, not a tested setup."""
    n = len(c); lo = max(w, n - look); out = []
    ph = [k for k in range(lo, n - w) if h[k] == max(h[k - w:k + w + 1])]
    pl = [k for k in range(lo, n - w) if l[k] == min(l[k - w:k + w + 1])]
    def brk(a, sl, y0, up):
        for k in range(a + 1, n):
            line = y0 + sl * (k - a)
            if (c[k] > line * 1.01) if up else (c[k] < line * 0.99): return k
        return None
    if ph:
        A = max(ph, key=lambda k: h[k]); later = [k for k in ph if k >= A + 15]
        if later:
            B = max(later, key=lambda k: (h[k] - h[A]) / (k - A)); sl = (h[B] - h[A]) / (B - A)
            k = brk(B, sl, h[B], True)
            out.append(dict(kind="resistance line", end=D[k] if k else D[A], lines=[[D[A], h[A], D[-1], h[A] + sl * (n - 1 - A), 0]],
                            label=dict(time=D[k], up=True, text="TRENDLINE BREAK") if k else None))
            lows = [j for j in pl if j > A]
            if lows:
                L = min(lows, key=lambda j: l[j] - sl * (j - A)); off = l[L] - sl * (L - A)
                if sum(abs(l[j] - (off + sl * (j - A))) <= 0.03 * c[j] for j in lows) >= 2:
                    out.append(dict(kind="channel", end=D[A], label=None,
                                    lines=[[D[A], off, D[-1], off + sl * (n - 1 - A), 1]]))
    if pl:
        Lo = min(pl, key=lambda k: l[k]); later = [k for k in pl if k >= Lo + 15]
        if later:
            B = min(later, key=lambda k: (l[k] - l[Lo]) / (k - Lo)); sl = (l[B] - l[Lo]) / (B - Lo)
            k = brk(B, sl, l[B], False)
            out.append(dict(kind="support line", end=D[k] if k else D[Lo], fill=True,
                            lines=[[D[Lo], l[Lo], D[-1], l[Lo] + sl * (n - 1 - Lo), 0]],
                            label=dict(time=D[k], up=False, text="SUPPORT BREAK") if k else None))
    return out


def patterns_for(b, n):
    """Every pattern the scanner knows, drawn on the site chart as notes (none is a tested edge).
    b = full daily bars; only patterns inside the last n bars. Each: kind, lines [[t0,y0,t1,y1,dashed]],
    label {time, text, up}, end (date the pattern last updated)."""
    D = [x[0] for x in b]; c = [x[1] for x in b]; h = [x[2] for x in b]; l = [x[3] for x in b]
    lo = len(b) - n; out = []
    for f in [f for f in flags(h[lo:], l[lo:], c[lo:]) if f["brk"] or f["f1"] >= n - 5][-2:]:   # latest 2: broke out or still forming
        g = lambda k: D[lo + k]; bull = f["kind"] == "bull flag"; fs = f["p1"] + 1
        out.append(dict(kind=f["kind"], end=g(f["brk"] or f["f1"]),
            lines=[[g(f["p0"]), c[lo + f["p0"]], g(f["p1"]), c[lo + f["p1"]], 0],
                   [g(fs), f["top"][0], g(f["f1"]), f["top"][1], 1], [g(fs), f["bot"][0], g(f["f1"]), f["bot"][1], 1]],
            label=dict(time=g(f["brk"] or f["f1"]), up=bull, text=f["kind"].upper() + ("" if f["brk"] else " · forming"))))
    out += trendlines(D, h, l, c)
    for p in ihs(h, l, c, lo)[-1:]:
        out.append(dict(kind="inverse head & shoulders", end=D[p["b"]],
            lines=[[D[p["rim"]], p["neck"], D[p["b"]], p["neck"], 1], [D[p["b"]], p["target"], D[-1], p["target"], 1],
                   [D[p["ls"]], l[p["ls"]], D[p["hd"]], l[p["hd"]], 0], [D[p["hd"]], l[p["hd"]], D[p["rs"]], l[p["rs"]], 0],
                   [D[p["rs"]], l[p["rs"]], D[p["b"]], c[p["b"]], 0]],
            label=dict(time=D[p["b"]], up=True, text="INVERSE H&S")))
    return out


def chart_data(d, open_, n=504, hourly_for=()):
    want = {r["symbol"] for r in open_} | set(hourly_for); real = {r["symbol"] for r in open_ if r.get("acct") == "real"} | set(hourly_for)
    want |= {x["sym"] for k in ("F", "C", "S", "watch") for x in d.get(k, [])}
    lv = {}
    try:
        for x in json.load(open(LEVELS)): lv.setdefault(x["symbol"], []).append(x)
    except Exception: pass
    want |= set(lv)
    PAT = {}
    for sym in set(UNIVERSE) | set(CORE) | want:       # a pattern anywhere in the scan gets a chart
        try:
            b = bars(sym)
            if len(b) < 340: continue
            ps = patterns_for(b, 180)
            w = next((x for x in d.get("watch", []) if x["sym"] == sym), None) or channel_breakout(sym, recent=10)
            if w:
                ps.append(dict(kind="channel breakout", end=w["date"],
                    lines=[[w["peak_date"], w["peak"], b[-1][0], w["peak"], 1],          # the old high = the target
                           [b[[x[0] for x in b].index(w["date"]) - 25][0], w["base_high"], w["date"], w["base_high"], 1]],   # the base it cleared
                    label=dict(time=w["date"], up=True, text="CHANNEL BREAKOUT")))
            for x in lv.get(sym, []):
                t0 = max(x["logged"], b[-60][0])
                for y, name in ((x["up"], "BREAKOUT"), (x["down"], "BREAKDOWN")):
                    ps.append(dict(kind="level", end=x["logged"], lines=[[t0, y, b[-1][0], y, 1]],
                                   label=dict(time=b[-1][0], up=name == "BREAKOUT", text=f"{name} ${y:,.2f} · {x['pattern']}")))
            if ps: PAT[sym] = ps
            recent = b[-10][0]
            if any(p["end"] >= recent for p in ps if p["kind"] != "level"): want.add(sym)
        except Exception:
            continue
    out = {}
    for sym in sorted(want) + ["^GSPC", "QQQ"]:
        try:
            b = bars(sym)
        except Exception:
            continue
        if len(b) < 60: continue
        full = [x[1] for x in b]   # EMAs on the whole history, then cut, so the first bars are right
        e10, e30 = ema(full, 10)[-n:], ema(full, 30)[-n:]
        b = b[-n:]
        c = [x[1] for x in b]
        out[sym] = dict(
            d=[x[0] for x in b],
            o=[round(x[4], 2) for x in b],
            h=[round(x[2], 2) for x in b],
            l=[round(x[3], 2) for x in b],
            c=[round(x, 2) for x in c],
            v=[int(x[5]) for x in b],
            e10=[round(x, 2) for x in e10],
            e30=[round(x, 2) for x in e30],
            pat=PAT.get(sym, []),   # chart notes, not tested setups: drawn so the eye can check them
        )
        if sym in real:                                  # names he really holds also get an hourly chart (60 days)
            try: out[sym]["h1"] = hourly(sym)
            except Exception: pass
    return out


def hourly(sym):
    """Hourly bars, 60 days, same keys as the daily chart; d = unix seconds (the page shows the clock)."""
    q = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=60d&interval=1h")["chart"]["result"][0]
    v = q["indicators"]["quote"][0]; b = [(t, v["open"][i], v["high"][i], v["low"][i], v["close"][i], v["volume"][i] or 0)
                                          for i, t in enumerate(q["timestamp"]) if None not in (v["open"][i], v["high"][i], v["low"][i], v["close"][i])]
    while b and b[-1][5] == 0 and b[-1][1] == b[-1][4] == b[-1][2]: b.pop()   # Yahoo's closing print is not a bar
    c = [x[4] for x in b]
    return dict(d=[x[0] for x in b], o=[round(x[1], 2) for x in b], h=[round(x[2], 2) for x in b], l=[round(x[3], 2) for x in b],
                c=[round(x, 2) for x in c], v=[int(x[5]) for x in b], e10=[round(x, 2) for x in ema(c, 10)], e30=[round(x, 2) for x in ema(c, 30)], pat=[])


def focus_syms(d, open_):
    """The names the Focus page shows: real holds, today's Setup F, the Version 1 workspace, unfired levels."""
    try: out = list(json.load(open(os.path.join(DOCS, "focus-list.json"))))     # Arrington's own list first (2026-10-17)
    except Exception: out = []
    out += [r["symbol"] for r in open_ if r.get("acct") == "real"] + [r["sym"] for r in d.get("F", [])]
    try: out += list(json.load(open(os.path.expanduser("~/.ledger-v1/state.json"))).get("plans", {}))
    except Exception: pass
    try: out += [x["symbol"] for x in json.load(open(LEVELS)) if not x.get("fired")]
    except Exception: pass
    return [x for x in dict.fromkeys(out) if not x.startswith("^")][:22]


# the company name for the news search (Yahoo's ticker feed is thin: it missed Meta's Muse launch, 2026-10-17)
COMPANY = {"META": "Meta Platforms", "NFLX": "Netflix", "NOW": "ServiceNow", "SG": "Sweetgreen", "SNAP": "Snap Inc", "AAPL": "Apple",
           "AMZN": "Amazon", "BE": "Bloom Energy", "NVDA": "Nvidia", "PLTR": "Palantir", "GOOG": "Google", "SPCX": "SpaceX",
           "DASH": "DoorDash", "QCOM": "Qualcomm", "ZS": "Zscaler", "SNOW": "Snowflake", "DELL": "Dell Technologies", "AMAT": "Applied Materials"}


def _rss(url, n):
    import re, email.utils
    x = urllib.request.urlopen(urllib.request.Request(url, headers=YF), timeout=20).read().decode("utf-8", "ignore")
    out = []
    for it in re.findall(r"<item>(.*?)</item>", x, re.S)[:n]:
        t = re.search(r"<title>(.*?)</title>", it, re.S); p = re.search(r"<pubDate>(.*?)</pubDate>", it); l = re.search(r"<link>(.*?)</link>", it)
        if not (t and p): continue
        try: when = email.utils.parsedate_to_datetime(p.group(1)).astimezone(ZoneInfo("America/Chicago"))
        except Exception: continue
        out.append(dict(date=when.strftime("%Y-%m-%d"), kind="news", text=html.unescape(t.group(1)).replace("<![CDATA[", "").replace("]]>", "").strip()[:140],
                        url=(l.group(1).strip() if l else None)))
    return out


def news_feed(sym, n=20):
    """Dated headlines for one stock: Yahoo's ticker feed plus a Google News search on the company name
    (product launches, deals, executive news that the ticker feed misses). De-duplicated by title."""
    import urllib.parse
    out = []
    try: out += _rss(f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={sym}&region=US&lang=en-US", n)
    except Exception: pass
    try:
        q = urllib.parse.quote(COMPANY.get(sym, sym))
        for e in _rss(f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en", 40):
            e["text"] = e["text"].rsplit(" - ", 1)[0] if " - " in e["text"] else e["text"]; e["src"] = "Google News"
            out.append(e)
    except Exception: pass
    seen = set(); uniq = []
    for e in out:
        k = e["text"].lower()[:60]
        if k in seen: continue
        seen.add(k); uniq.append(e)
    return uniq


def focus_data(d, open_, hist, rows):
    """docs/focus.json: for each focus name, every dated event the chart can mark -- your trades, Setup F
    fires, level alerts, SEC filings (180 days), news. The page draws one chart at a time (2026-10-17)."""
    syms = focus_syms(d, open_); ev = {s: [] for s in syms}
    for r in rows:
        if r["symbol"] not in ev or r.get("acct") not in ("real", "paper", "small", "big"): continue
        what = (f"{r['contracts']} share(s)" if r.get("contracts") else "shares") if r["kind"] == "shares" else f"{r['expiry'][5:]} ${float(r['strike']):g}{r['kind'][0].upper()} ×{r['contracts']}"
        tag = "REAL" if r["acct"] == "real" else "paper idea"
        ev[r["symbol"]].append(dict(date=r["opened"], kind="buy", text=f"{tag}: bought {what} @ ${float(r['entry']):.2f}", up=True))
        if r["status"] == "closed" and r.get("closed"):
            pl = float(r["pl_pct"] or 0)
            ev[r["symbol"]].append(dict(date=r["closed"], kind="sell", text=f"{tag}: sold {what} @ ${float(r['exit'] or 0):.2f} ({pl:+.0f}%)", up=pl >= 0))
    prev = set()
    for h in hist:                                     # the first day of each Setup F run
        now_ = set(h.get("F", []))
        for s in now_ - prev:
            if s in ev: ev[s].append(dict(date=h["date"], kind="setup", text="Setup F fired", up=True))
        prev = now_
    try:
        for x in json.load(open(LEVELS)):
            f = x.get("fired") or {}
            if x["symbol"] in ev and f.get("at"):
                ev[x["symbol"]].append(dict(date=str(f["at"])[:10], kind="level", text=f"level broke {f['way']} at ${f['price']:,.2f} · {x['pattern'][:60]}", up=f["way"] == "up"))
    except Exception: pass
    try:
        for f in company_filings(syms, days=760):     # two years, the chart's span
            ev[f["sym"]].append(dict(date=f["date"], kind="filing", text=f"SEC {f['form']}: {f['what']}", url=f["url"]))
    except Exception as e: print("focus filings failed", str(e)[:60])
    # the news history (docs/focus-history.json): refreshed once a day for the current and previous month
    try:
        import news_history as NH
        hist_news = NH.load(); today = str(datetime.date.today())
        stale = [s for s in syms if hist_news.get(s, {}).get("refreshed") != today and os.environ.get("LEDGER_NEWS_REFRESH", "1") == "1"]
        if stale and datetime.datetime.now(ZoneInfo("America/Chicago")).hour < 9:     # the first run of the day only
            NH.save(NH.refresh(hist_news, stale, NH.month_windows(2)))
    except Exception as e: hist_news = {}; print("news history failed", str(e)[:60])
    for s in syms:
        rows = news_feed(s) + hist_news.get(s, {}).get("events", [])
        seen = set()
        for e in rows:
            k = e["text"].lower()[:60]
            if k in seen: continue
            seen.add(k); ev[s].append(e)
        ev[s].sort(key=lambda e: e["date"], reverse=True)
    return dict(generated=d["date"], syms=syms, events=ev)


def spy_event(d):
    """docs/spy-events.json: the S&P Focus chart's events. One record per headline and per scheduled
    item (never bundled); sentiment "not rated"; no claimed impact. The page measures the reaction
    (day, +1, +3, +5 sessions) from the bars itself (2026-10-17, after the dashboard critique)."""
    import re
    m = d.get("market") or {}
    if not m.get("heads"): return
    p = os.path.join(DOCS, "spy-events.json"); j = json.load(open(p)) if os.path.exists(p) else dict(events=[])
    ev = [e for e in j["events"] if e["date"] != d["date"] or e.get("kind") == "curated"]
    cats = [("Federal Reserve", r"\bfed\b|fomc|rate (cut|hike|signal)|powell|warsh"), ("Economic Data", r"\bcpi\b|jobs report|payroll|inflation|gdp|pce|unemployment|retail sales"),
            ("Trade Policy", r"tariff|trade (deal|war|talks)|sanction"), ("Geopolitics", r"iran|russia|ukraine|china|war\b|hormuz|troops|putin"),
            ("Corporate Earnings", r"earnings|quarter|results"), ("Market Volatility", r"vix|sell-?off|plunge|tumble|crash|rout"), ("AI / Tech", r"\bai\b|data center|nvidia|chip|openai")]
    cat = lambda t: next((c for c, rx in cats if re.search(rx, t, re.I)), "Market Sentiment")
    ctx = f"VIX {m['^VIX_px']:.1f} · {d.get('regime', '')}" if m.get("^VIX_px") else d.get("regime", "")
    k = d["date"].replace("-", "")
    for i, t in enumerate(m.get("events") or []):
        ev.append(dict(id=f"s{k}{i}", date=d["date"], title=f"Scheduled: {t}", category="Scheduled Event", sentiment="not rated", source="Ledger market report", kind="scheduled"))
    for i, h in enumerate(m["heads"][:3]):
        ev.append(dict(id=f"h{k}{i}", date=d["date"], title=h, category=cat(h), sentiment="not rated", source="Ledger market report (Yahoo headline)", kind="headline", context=ctx))
    j["events"] = sorted(ev, key=lambda e: e["date"]); j["generated"] = d["date"]
    json.dump(j, open(p, "w"), separators=(",", ":"))


def third_friday(d):
    """The monthly expiry for d's month. Standard chains are deepest here."""
    f = datetime.date(d.year, d.month, 1)
    f += datetime.timedelta(days=(4 - f.weekday()) % 7)      # first Friday
    return f + datetime.timedelta(days=14)


def affordable(sym, spot, budget=600):
    """Walk the rule's own window - 120 down to 45 days - for the first ATM call
    that fits the cap. Below 45 days the rule says don't, so it stops there and
    reports the cheapest thing it saw instead of breaking a rule to find a fit."""
    best = None
    for days in (120, 90, 60, 45):
        c = pick_contract(sym, spot, days=days, budget=budget)
        if not c: continue
        if not c["over"]: return c
        if best is None or c["cost"] < best["cost"]: best = c
    return best


def pick_contract(sym, spot, days=120, budget=600):
    """The actual trade a fired setup implies, priced.

    Not a recommendation and nothing here is invented — the rules already say
    at-the-money, 90-120 days, $600 cap. This just resolves them to a contract
    that exists and asks what it costs. Returns None if nothing fits.
    """
    target = datetime.date.today() + datetime.timedelta(days=days)
    for m in (0, 1, -1, 2):                                   # nearest monthly that lists
        exp = third_friday(datetime.date(target.year + (target.month - 1 + m) // 12,
                                         (target.month - 1 + m) % 12 + 1, 1))
        if exp <= datetime.date.today(): continue
        e = exp.isoformat()
        chain_iv(sym, e, spot)                                # warms _CHAIN with real strikes
        strikes = [k for k in _CHAIN.get((sym, e), {}) if isinstance(k, float)]
        if not strikes: continue
        strike = min(strikes, key=lambda k: abs(k - spot))     # at the money
        dte = (exp - datetime.date.today()).days
        px, src = option_mark(sym, e, strike, spot, dte, 0.45)
        if not px or px <= 0: continue
        n = int(budget // (px * 100))
        if n < 1: return dict(expiry=e, strike=strike, px=px, src=src, dte=dte,
                              n=0, cost=px * 100, over=True)
        return dict(expiry=e, strike=strike, px=px, src=src, dte=dte,
                    n=n, cost=px * 100 * n, over=False)
    return None


# ── when to actually send ──────────────────────────────────────────────────────
# Running hourly does not mean messaging hourly. Ten identical "nothing fires"
# notes a day is how an alert becomes wallpaper. This pushes on the first run of
# the day, on the closing run, and otherwise only when something changed.
def sp500_changes(n=12):
    """Recent adds/drops to the S&P 500, newest first, from Wikipedia's historical-components
    table (editors list announced changes there before they take effect). ponytail: wikitext
    parsed by hand; switch to S&P's own announcements feed if this table ever changes shape."""
    import re
    url = "https://en.wikipedia.org/w/index.php?title=Historical_components_of_the_S%26P_500&action=raw"
    txt = urllib.request.urlopen(urllib.request.Request(
        url, headers={"User-Agent": "Ledger/1.0 (stockcharter-scan)"}), timeout=20).read().decode()
    body = txt[txt.index('id="changes"'):]
    out = []
    for row in body.split("\n|-\n")[2:]:
        cells = [c.strip() for c in re.findall(r"^\|\|(.*)$", row, re.M)]
        if len(cells) < 6: continue
        try: eff = datetime.datetime.strptime(cells[0], "%B %d, %Y").date()
        except ValueError: continue
        name = lambda c: re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]*)\]\]", r"\1", c).strip()
        ann = re.search(r"\|\s*date\s*=\s*([^|}]+)", row)
        out.append(dict(effective=str(eff), added=cells[1], added_name=name(cells[2]),
                        removed=cells[3], removed_name=name(cells[4]),
                        reason=re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]*)\]\]", r"\1", cells[5])[:120],
                        announced=ann.group(1).strip() if ann else ""))
        if len(out) >= n: break
    return out


# ── the AI-bubble plan (2026-09-28; BofA/Hartnett's two signals; thesis/bubble-plan.md) ──
# Signal 2 is typed by hand: set the date the day SpaceX or OpenAI prices its IPO.
IPO_SIGNALS = {"SpaceX": "2026-06-11", "OpenAI": None}   # SpaceX priced 2026-06-11 at $135 (SPCX, $75B raised)
BUBBLE_STATE = os.path.join(DOCS, ".bubble-state.json")
PHASES = [
    dict(n=1, name="Ride it", when="No signal has fired",
         do=["Deposits: 60% SPY / 40% QQQ", "Take Setup F BUY cards (~7% each)", "Hold what you own"]),
    dict(n=2, name="One signal", when="CPI 4%+ OR a SpaceX/OpenAI IPO prices",
         do=["Stop adding to QQQ -- new deposits go to SPY only", "Sell half of any position up 50%+", "Keep taking F cards"]),
    dict(n=3, name="Both signals", when="CPI 4%+ AND a mega-IPO has priced",
         do=["Sell the QQQ part, keep SPY", "Deposits pile up as cash", "No puts or shorts as a bet against the bubble; short-term trades follow the trade rules"]),
    dict(n=4, name="The drop", when="Phase 3, then QQQ 19.5%+ off its high in the last 2 weeks AND VIX 25+ then 3 lower closes in a row",
         do=["Put the cash into QQQ (Setup VIX)", "F fires more after drops -- take the cards", "Deposits back to 60/40"]),
]


def cpi_yoy(months=36):
    """[(month, CPI % vs a year earlier)] from FRED, newest last."""
    x = urllib.request.urlopen(urllib.request.Request("https://fred.stlouisfed.org/graph/fredgraph.csv?id=CPIAUCNS",
                               headers=YF), timeout=45).read().decode().strip().split("\n")[1:]
    v = {r.split(",")[0][:7]: float(r.split(",")[1]) for r in x if r.split(",")[1]}
    ks = sorted(v)
    return [(k, round((v[k] / v[f"{int(k[:4]) - 1}{k[4:]}"] - 1) * 100, 2)) for k in ks[-months:] if f"{int(k[:4]) - 1}{k[4:]}" in v]


QQQ_LINE = -19.5   # 2026-11-23 owner's rule: a close within half a point of -20% counts ("targets can be extra close")


def qqq_hit(off, hist, today, days=14):
    """Pure. True if QQQ closed at/under QQQ_LINE today or on any scan date in the last `days` days.
    The hit is remembered for 2 weeks, like the VIX 25+ window, so a bounce before VIX fades does not erase it."""
    lo = (datetime.date.fromisoformat(today) - datetime.timedelta(days=days)).isoformat()
    return off <= QQQ_LINE or any(k >= lo and (v.get("qqq_off") or 0) <= QQQ_LINE for k, v in (hist or {}).items())


def closes_only(rows, now=None):
    """Pure. Daily bars without today's unfinished bar: before 4:15pm ET the last Yahoo bar is a live reading, not a close.
    2026-11-25: the gate fired at a 1pm scan on a live VIX reading; the rule says closes."""
    now = now or datetime.datetime.now(ZoneInfo("America/New_York"))
    live = bool(rows) and rows[-1][0] == str(now.date()) and (now.hour, now.minute) < (16, 15)
    return rows[:-1] if live else rows


def falling3(v):
    """Pure. True when the last 3 closes are each lower than the one before, so it needs 4 closes.
    2026-11-25 owner's wording: 'VIX closes lower three days in a row'. The old check (3 closes in a falling line) was only 2 lower days."""
    return len(v) >= 4 and v[-1] < v[-2] < v[-3] < v[-4]


def sessions_only(rows, days):
    """Pure. Bars dated on a stock-market session only. Yahoo prints a VIX bar on market holidays
    (2026-11-26, Thanksgiving, 26.80); that reading is not a close and must not count as a lower day."""
    return [x for x in rows if x[0] in days]


def gap_numbers(bb):
    """Phase-3 -> Phase-4 progress: (pct, qqq share, vix share, checks ok list). Pure."""
    off, vmax, v3 = bb["qqq_off"], bb.get("vix_max") or 15, bb.get("vix3") or []   # vix3 = the last 4 closes (3 lower days need 4)
    falling = falling3(v3)
    ok = [True, bool(bb.get("qqq_hit")) or off <= QQQ_LINE, vmax >= 25 and falling]
    qp = 1.0 if ok[1] else max(0.0, min(1.0, off / -20)); vp = 1.0 if ok[2] else max(0.0, min(0.99, (vmax - 15) / 10))
    return min(100 if all(ok) else 99, round(100 * (qp + vp) / 2)), qp, vp, ok, falling   # never show 100% with a check still open


GAP_ALERTS = [("pct60", lambda n, bb: n[0] >= 60, "Phase 4 is 60% of the way"), ("pct80", lambda n, bb: n[0] >= 80, "Phase 4 is 80% of the way"),
              ("qqq15", lambda n, bb: bb["qqq_off"] <= -15, "QQQ is 15%+ below its high (Phase 4 needs 20%)"),
              ("vix25", lambda n, bb: (bb.get("vix_max") or 0) >= 25, "VIX hit 25 (Phase 4 then needs it to fall 3 days in a row)")]


def phase_gap(bb):
    """Plain lines: what the NEXT phase needs, each check with today's number and the distance (2026-10-30)."""
    if bb.get("phase") == 3:
        if any(bb.get(k) is None for k in ("qqq_hi", "qqq", "qqq_off")):   # an old kept reading without QQQ fields: say so, never crash the report
            return ["<b>Distance to Phase 4:</b> QQQ reading missing this scan (the last bubble reading was kept)"]
        hi, q, off = bb["qqq_hi"], bb["qqq"], bb["qqq_off"]; line = hi * 0.8
        vmax, v3 = bb.get("vix_max"), bb.get("vix3") or []
        pct, qp, vp, ok, falling = gap_numbers(bb)   # QQQ share of the 20% drop; VIX from a calm 15 toward 25 (100% only once it fades from 25+)
        head = (f"<b>Distance to Phase 4: {pct}% of the way</b> (QQQ drop {round(100 * qp)}% · VIX {round(100 * vp)}% · {sum(ok)} of 3 checks met)" if vmax is not None
                else f"<b>Distance to Phase 4:</b> QQQ drop {round(100 * qp)}% of the way · VIX reading missing this scan")
        vix_line = (f"· {'✅' if ok[2] else '❌'} VIX 25+ in the last 2 weeks, then falling 3 days: 2-week high {vmax}" + (f", needs {25 - vmax:.1f} more" if vmax < 25 else "")
                    + f" · last 4 closes {' → '.join(str(x) for x in v3)} ({'3 lower in a row' if falling else 'not 3 lower in a row'})") if vmax is not None \
                   else "· ❔ VIX check: no fresh VIX reading in this scan (the last bubble reading was kept)"
        L = [head, "· ✅ Phase 3 is on (both signals fired)",
             f"· {'✅' if ok[1] else '❌'} QQQ 19.5%+ below its high on a close in the last 2 weeks: now {off:+.1f}% (high ${hi:,.2f}; the line is ${line:,.2f}, "
             + (f"{(1 - line / q) * 100:.1f}% below today's ${q:,.2f})" if not ok[1] else "reached)"), vix_line]
        L.append("<i>Phase 4 is the buy-back stage: all three must be true at once. Until then the Phase 3 rules stand.</i>")
        return L
    if bb.get("phase") == 2:
        miss = "a mega-IPO (SpaceX/OpenAI) pricing" if not bb.get("ipo_fired") else "CPI at 4%+ (now " + f"{bb.get('cpi')}%)"
        return [f"<b>Distance to Phase 3:</b> the one signal still missing is {miss}."]
    return []


TREND_STATE = os.path.join(DOCS, ".trend-state.json")


def trend_state(prev, dc, c4, hold=6):
    """Pure. QQQ trend from the 10/30 EMA on daily closes `dc` and 4-hour closes `c4`.
    'down' = daily 10 under 30 AND the 4-hour 10 under 30 for `hold` bars (3 days); 'up' is the mirror; else keep `prev`.
    Returns (state, daily_down, run) where run counts 4-hour bars on the current side (negative = down).
    Lookback 2026-11-20: this describes the trend, it does not forecast (thesis/trend-alert-lookback-2026-11-20.md)."""
    d10, d30 = ema(dc, 10), ema(dc, 30); f10, f30 = ema(c4, 10), ema(c4, 30)
    dn = d10[-1] < d30[-1]; side = f10[-1] < f30[-1]; run = 0
    for a, b in zip(reversed(f10), reversed(f30)):
        if (a < b) != side: break
        run += 1
    state = "down" if dn and side and run >= hold else "up" if not dn and not side and run >= hold else prev
    return state, dn, -run if side else run


def trend(d):
    """QQQ trend flag for the report, with a one-time alert when it flips (2026-11-23, the owner's ask after the Oct-Nov drop).
    4-hour bars = the regular session split 9:30-13:30 / 13:30-16:00 ET, built from Yahoo 30-minute bars."""
    st_ = json.load(open(TREND_STATE)) if os.path.exists(TREND_STATE) else {}
    r = get("https://query1.finance.yahoo.com/v8/finance/chart/QQQ?range=60d&interval=30m")["chart"]["result"][0]   # 60 days is Yahoo's limit for 30-minute bars: ~120 four-hour bars
    h4 = {}
    for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
        z = datetime.datetime.fromtimestamp(t, ZoneInfo("America/New_York")); m = z.hour * 60 + z.minute
        if c is not None and 570 <= m < 960: h4[(z.date().isoformat(), m >= 810)] = c   # the last close in each block wins
    c4 = [h4[k] for k in sorted(h4)]; dc = [x[1] for x in bars("QQQ")]
    state, dn, run = trend_state(st_.get("state"), dc, c4)
    changed = state is not None and state != st_.get("state")
    if changed: st_ = dict(state=state, since=d["date"], qqq=dc[-1]); json.dump(st_, open(TREND_STATE, "w"))
    return dict(state=state, since=st_.get("since"), qqq_then=st_.get("qqq"), changed=changed, daily_down=dn, h4_run=run)


def trend_lines(tr, bb=None):
    """Plain lines for the trend flag. Pure."""
    if not tr or not tr.get("state"): return []
    down = tr["state"] == "down"
    L = [f"<b>{'📉 QQQ TREND: DOWN' if down else '📈 QQQ TREND: UP'}</b> flagged {tr['since'][5:]} (10/30 EMA on the daily and the 4-hour, held 3 days)",
         "· Your Oct–Nov record: calls bought while the trend was down went 4 wins in 20" if down else "· The down-trend flag is off",
         "· This says where the trend is now. In tests it did not forecast the next 60 sessions"]
    if bb and bb.get("phase"): L.append(f"· AI bubble plan: Phase {bb['phase']} ({bb['phases'][bb['phase'] - 1]['name']})")
    return L


def weekly_trend_row(sym, wc, dd, dc):
    """Pure. One plain line for the weekend report from weekly closes `wc`, daily dates `dd` and daily closes `dc`:
    weekly 10/30 EMA side and how long, the gap now vs 4 weeks ago, the daily side and its cross date,
    distance from the 52-week high, and the 20-week Bollinger band position. Describes; it does not forecast."""
    w10, w30 = ema(wc, 10), ema(wc, 30); gap = lambda i: (w10[i] - w30[i]) / wc[i] * 100
    down = w10[-1] < w30[-1]; run = next((k for k in range(1, len(wc)) if (w10[-1 - k] < w30[-1 - k]) != down), len(wc))
    d10, d30 = ema(dc, 10), ema(dc, 30); ddn = d10[-1] < d30[-1]
    k = next((k for k in range(1, len(dc)) if (d10[-1 - k] < d30[-1 - k]) != ddn), len(dc) - 1)
    m = sum(wc[-20:]) / 20; sd = (sum((x - m) ** 2 for x in wc[-20:]) / 20) ** 0.5
    band = "under the 20-week lower band" if wc[-1] < m - 2 * sd else "over the 20-week upper band" if wc[-1] > m + 2 * sd else "inside the 20-week bands"
    near = abs(gap(-1)) < 1.5 and abs(gap(-1)) < abs(gap(-5)) and (gap(-5) < 0) == down    # lines closing in: a cross may be near
    return (f"· <b>{sym}</b> weekly 10 {'under' if down else 'over'} 30 for {run} week{'s' * (run != 1)} (gap {gap(-1):+.1f}%, was {gap(-5):+.1f}% four weeks ago)"
            f"{' ⚠️ lines closing' if near else ''} · daily 10 {'under' if ddn else 'over'} 30 since {dd[-k][5:]}"
            f" · {(1 - wc[-1] / max(wc[-52:])) * 100:.1f}% off the high · {band}")


def weekly_trend(syms=("QQQ", "SPY")):
    """Weekend report section (2026-11-25, the owner's ask): the weekly picture he reads off his charts, in words."""
    L = []
    for s in syms:
        r = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{s}?range=5y&interval=1wk")["chart"]["result"][0]
        wk = {}   # Yahoo adds a live bar inside the current week: keep one close per ISO week, the last one
        for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
            if c: wk[tuple(datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isocalendar()[:2])] = c
        b = bars(s); L.append(weekly_trend_row(s, [wk[k] for k in sorted(wk)], [x[0] for x in b], [x[1] for x in b]))
    return ["<b>WEEKLY TREND</b> (10/30 EMA on weekly and daily closes)"] + L + \
           ["<i>Where the trend is, not a forecast. The weekly cross is late: in Nov 2026 it came at the low. The daily cross is earlier and wrong more often.</i>"]


REFERENCE_URL = "https://arringtonc.github.io/stockcharter-scan/reference.html"   # built by reference.py
DIRECTION_SYMS = "QQQ SPY NVDA GOOGL AMZN META MSFT AAPL TSLA".split()   # the two indexes + the names the owner trades options on


def direction_row(sym, dd, dc):
    """Pure. (sym, down, days, since) from finished daily closes: the 10/30 EMA side, how many closes it has held, its first date."""
    a, b = ema(dc, 10), ema(dc, 30); down = a[-1] < b[-1]
    k = next((k for k in range(1, len(dc)) if (a[-1 - k] < b[-1 - k]) != down), len(dc) - 1)
    px = dc[-1]; against = "price above both averages" if down and px > max(a[-1], b[-1]) else "price below both averages" if not down and px < min(a[-1], b[-1]) else ""
    return sym, down, k, dd[-k], against


def _dir_row(s, dn, k, since, against=""):
    """Pure. One scan line: dot, ticker, side, days held, start date; NEW TREND on the first close of a new side."""
    try: when = datetime.date.fromisoformat(since).strftime("%b %-d")
    except ValueError: when = since[5:]
    return f"{'🔴' if dn else '🟢'} <b>{s}</b> {'DOWN' if dn else 'UP'} · {k} trading day{'s' * (k != 1)} · since {when}" + (f" · {against}" if against else "") + (" · <b>NEW TREND</b>" if k == 1 else "")


def direction_index_lines(rows):
    """Pure. QQQ and SPY rows of the DIRECTION CHECK, apart from the stocks. A label, not a rule and not a forecast."""
    ix = sorted((r for r in rows if r[0] in ("QQQ", "SPY")), key=lambda r: r[0])
    if not ix: return []
    L = ["<b>Direction check</b> · 10-day average vs the 30-day"] + [_dir_row(*r) for r in ix]
    q = next((r for r in ix if r[0] == "QQQ"), None)
    if q: L.append(f"QQQ is {'DOWN' if q[1] else 'UP'}: {'puts' if q[1] else 'calls'} go WITH the trend, {'calls' if q[1] else 'puts'} go AGAINST it")
    return L


def direction_stock_lines(rows):
    """Pure. One row per stock, A to Z, with the breadth count on top."""
    st_ = sorted((r for r in rows if r[0] not in ("QQQ", "SPY")), key=lambda r: r[0])
    if not st_: return []
    up = sum(1 for r in st_ if not r[1])
    return [f"{up} of {len(st_)} stocks are UP · {len(st_) - up} are DOWN"] + [_dir_row(*r) for r in st_]


DIRECTION_NOTE = "<i>A label for your trades, not a forecast.</i>"


def direction_lines(rows):
    """Pure. The whole DIRECTION CHECK (2026-11-25, the owner's ask; one row per symbol since 2026-12-01).
    The long test history moved to reference.py (thesis/direction/study.py)."""
    if not rows: return []
    return direction_index_lines(rows) + direction_stock_lines(rows) + [DIRECTION_NOTE]


def direction(syms=DIRECTION_SYMS, now=None):
    out = []
    for s in syms:
        try: b = closes_only(bars(s), now); out.append(direction_row(s, [x[0] for x in b], [x[1] for x in b]))
        except Exception: pass   # one missing symbol must not drop the block
    return out


def streak_rows(syms, now=None):
    """{sym: streaks.streak_row} from finished daily closes. Information for the report and the signal cards."""
    out = {}
    for s in dict.fromkeys(syms):
        try: b = closes_only(bars(s), now); out[s] = streaks.streak_row(s, [x[0] for x in b], [x[1] for x in b])
        except Exception: pass   # one missing symbol must not drop the block
    return out


def bubble(d):
    """Current phase of the AI-bubble plan + the two chart series for the site."""
    st_ = json.load(open(BUBBLE_STATE)) if os.path.exists(BUBBLE_STATE) else {}
    try: cpi = cpi_yoy(); st_["cpi_cache"] = cpi
    except Exception as e:                                                       # FRED times out now and then: keep going on the last good CPI
        if not st_.get("cpi_cache"): raise
        cpi = [tuple(x) for x in st_["cpi_cache"]]; print(f"  bubble: CPI from cache ({str(e)[:40]})")
    now_cpi = cpi[-1][1]
    # a signal stays fired once it fires (the replay's rule). Look back a year, dated the
    # 15th of the next month -- when that CPI number was actually published.
    hot = [m for m, v in cpi[-12:] if v >= 4]
    if hot and not st_.get("cpi"):
        y_, m_ = int(hot[0][:4]), int(hot[0][5:])
        st_["cpi"] = f"{y_ + (m_ == 12)}-{m_ % 12 + 1:02d}-15"
    ipo = {k: v for k, v in IPO_SIGNALS.items() if v}
    if ipo and not st_.get("ipo"): st_["ipo"] = min(ipo.values())
    q = bars("QQQ", "2y"); qc = [x[1] for x in q]; hi = max(qc)
    off = (qc[-1] / hi - 1) * 100
    v = bars("^VIX", "6mo"); vc = [x[1] for x in v]
    # The Phase 4 gate reads finished closes only; the display numbers (qqq, off, vix) stay live.
    vcc = [x[1] for x in sessions_only(closes_only(v), {x[0] for x in q})]; qcc = [x[1] for x in closes_only(q)]
    vix_buy = max(vcc[-11:]) >= 25 and falling3(vcc)
    phase = 1 + bool(st_.get("cpi")) + bool(st_.get("ipo"))
    past = {k: x for k, x in (st_.get("gap_hist") or {}).items() if k < d["date"]}   # today's saved reading may be a live one
    hit = qqq_hit((qcc[-1] / max(qcc) - 1) * 100, past, d["date"])
    if st_.get("phase") == 4 or (phase == 3 and hit and vix_buy): phase = 4
    changed_from = st_.get("phase") if st_.get("phase") and phase != st_.get("phase") else None
    if phase != st_.get("phase"):
        st_["phase"] = phase
        st_["since"] = max([x for x in (st_.get("cpi"), st_.get("ipo")) if x], default=d["date"]) if phase in (2, 3) else d["date"]
    json.dump(st_, open(BUBBLE_STATE, "w"))
    R0 = dict(phase=phase, qqq=qc[-1], qqq_hi=hi, qqq_off=round(off, 1), qqq_hit=hit, vix_max=round(max(vcc[-11:]), 2), vix3=[round(x, 2) for x in vcc[-4:]])
    new_alerts = []
    if phase == 3:
        n = gap_numbers(R0)
        st_.setdefault("gap_hist", {})[d["date"]] = dict(pct=n[0], qqq_off=R0["qqq_off"], vix_max=R0["vix_max"], vix=round(vc[-1], 2))
        st_["gap_hist"] = dict(sorted(st_["gap_hist"].items())[-500:])
        sent = st_.setdefault("gap_alerts", {})
        for key, cond, text in GAP_ALERTS:                                      # once per threshold per 30 days
            if cond(n, R0) and (not sent.get(key) or (datetime.date.fromisoformat(d["date"]) - datetime.date.fromisoformat(sent[key])).days > 30):
                sent[key] = d["date"]; new_alerts.append(text)
    json.dump(st_, open(BUBBLE_STATE, "w"))
    runhi, dd = 0, []
    for x in q[::5] + [q[-1]]:
        runhi = max(runhi, x[1]); dd.append((x[0], round((x[1] / runhi - 1) * 100, 1)))
    return dict(phase=phase, since=st_["since"], phases=PHASES, changed_from=changed_from, cpi=now_cpi, cpi_month=cpi[-1][0],
                cpi_peak=max(cpi[-12:], key=lambda x: x[1]),
                cpi_fired=st_.get("cpi"), ipo=IPO_SIGNALS, ipo_fired=st_.get("ipo"),
                qqq=qc[-1], qqq_hi=hi, qqq_off=round(off, 1), qqq_hit=hit, vix=vc[-1], vix_buy=vix_buy, vix_max=R0["vix_max"], vix3=R0["vix3"],
                cpi_series=cpi, qqq_dd=dd, gap_alerts=new_alerts, gap_hist=st_.get("gap_hist", {}))


def playbook():
    """Live status of every bear-watch light (thesis/plan-backtest.md, portfolio-gaps.md)."""
    out = {}
    try:   # Rule A: S&P 500 vs its 200-day line, with the 20-close confirmation
        q = get(f"https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=2y&interval=1d")["chart"]["result"][0]
        c = [x for x in q["indicators"]["quote"][0]["close"] if x]
        sma = [sum(c[i - 199:i + 1]) / 200 for i in range(199, len(c))]; cc = c[199:]
        state, run = True, 0
        for x, m in zip(cc, sma):
            side = x > m; run = run + 1 if side != state else 0
            if run >= 20: state, run = side, 0
        streak = 0
        for x, m in zip(reversed(cc), reversed(sma)):
            if (x > m) != (cc[-1] > sma[-1]): break
            streak += 1
        out["rule_a"] = dict(spx=cc[-1], sma200=sma[-1], gap=(cc[-1] / sma[-1] - 1) * 100,
                             above=cc[-1] > sma[-1], streak=streak, invested=state, pending=run)
    except Exception as e:
        out["rule_a_err"] = str(e)[:60]
    try:   # yield curve, 10-year minus 3-month (FRED, daily)
        x = urllib.request.urlopen(urllib.request.Request("https://fred.stlouisfed.org/graph/fredgraph.csv?id=T10Y3M",
                                   headers=YF), timeout=45).read().decode().strip().split("\n")
        last = [r.split(",") for r in x[-400:] if r.split(",")[1] not in ("", ".")]
        v = float(last[-1][1]); inv_days = sum(1 for r in last[-250:] if float(r[1]) < 0)
        out["curve"] = dict(value=v, date=last[-1][0], inverted=v < 0, inverted_days_1y=inv_days)
    except Exception as e:
        out["curve_err"] = str(e)[:60]
    try:   # OOZEMeter household score (public repo)
        j = get("https://raw.githubusercontent.com/ArringtonC/oozemeter/main/data/latest.json")
        out["household"] = dict(score=j["ooze"], prev=j.get("prevOoze"), month=j.get("monthLabel"))
    except Exception as e:
        out["household_err"] = str(e)[:60]
    # remember the last reading of each light so a change can be announced once
    path = os.path.join(DOCS, ".playbook-state.json")
    prev = json.load(open(path)) if os.path.exists(path) else {}
    now = dict(rule_a=out.get("rule_a", {}).get("invested"), curve=out.get("curve", {}).get("inverted"),
               household=(out.get("household", {}).get("score") or 0) >= 50)
    out["flips"] = {k: v for k, v in now.items() if v is not None and k in prev and prev[k] is not None and prev[k] != v}
    json.dump({k: (v if v is not None else prev.get(k)) for k, v in now.items()}, open(path, "w"))
    return out


def market(d, open_):
    """What can be known about today's index move, before and during. None of it
    says which way -- thesis/scalp.md: nothing predicted QQQ/SPY direction."""
    m = dict(events=[EVENTS[d["date"]]] if d["date"] in EVENTS else [])
    for s in ("QQQ", "SPY", "USO", "NQ=F", "CL=F", "^TNX", "^VIX"):
        try:
            q = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{s}?range=1d&interval=5m")["chart"]["result"][0]["meta"]
            m[s] = (q["regularMarketPrice"] / q["chartPreviousClose"] - 1) * 100
            m[s + "_px"] = q["regularMarketPrice"]
            m[s + "_chg"] = q["regularMarketPrice"] - q["chartPreviousClose"]
        except Exception:
            pass
    # earnings today for the basket or anything held
    try:
        mine = set(CORE) | {r["symbol"] for r in open_}
        rows = get(f"https://api.nasdaq.com/api/calendar/earnings?date={d['date']}",
                   {"User-Agent": "Mozilla/5.0", "Accept": "application/json"})["data"]["rows"] or []
        m["events"] += [f"{r['symbol']} earnings" + (" after close" if "after" in r["time"] else
                        " before open" if "pre" in r["time"] else "") for r in rows if r["symbol"] in mine]
    except Exception:
        pass
    # expected move = at-the-money straddle to the nearest Friday
    t = datetime.date.fromisoformat(d["date"]); fri = t + datetime.timedelta((4 - t.weekday()) % 7)
    m["exp_by"] = fri.strftime("%a")
    for s in ("QQQ", "SPY"):
        try:
            k = round(m.get(s + "_px") or d["qqq"]); c = alpaca_quote(s, str(fri), k); p = alpaca_quote(s, str(fri), k, "P")
            if c and p: m[s + "_exp"] = c + p
        except Exception:
            pass
    m["fut"] = futures()
    # premarket last trade vs yesterday's close, for the price lines
    for s in ("QQQ", "SPY", "USO", "^VIX"):
        try:
            r = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{s}?range=1d&interval=1m&includePrePost=true")["chart"]["result"][0]
            last = [c for c in r["indicators"]["quote"][0]["close"] if c]
            # regularMarketPrice is yesterday's close before the open; chartPreviousClose is the day before that
            base = r["meta"]["regularMarketPrice"] if s != "^VIX" else m.get("^VIX_px", 0) - m.get("^VIX_chg", 0)
            if last and base: m[s + "_pre"] = (base, last[-1])
        except Exception:
            pass
    # premarket gappers (2026-10-26): watch list + Setup F names 1%+ away from yesterday's close; information only
    # (thesis/gaps/gap-rules.md: a gap does not predict the rest of the day; it tells how often it fills)
    ny_ = datetime.datetime.now(ZoneInfo("America/New_York"))
    if ny_.weekday() < 5 and (4, 0) <= (ny_.hour, ny_.minute) < (9, 30):
        m["gaps"] = gappers(d)
    # two market headlines for the write-up; keyword filter, no AI
    try:
        import re, html
        heads = []
        for u in ("https://www.cnbc.com/id/100003114/device/rss/rss.html",
                  "https://www.cnbc.com/id/20910258/device/rss/rss.html"):
            x = urllib.request.urlopen(urllib.request.Request(u, headers=YF), timeout=20).read().decode()
            heads += [html.unescape(t) for t in re.findall(r"<item>.*?<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", x, re.S)]
        # war and diplomacy move oil and rates before the numbers do; they rank first
        geo = re.compile(r"\b(iran|israel|russia|ukraine|china|xi|opec|war|strike|sanction|peace|ceasefire)", re.I)
        mkt = re.compile(r"\b(yields?|rates?|fed|warsh|oil|crude|stocks?|futures|nasdaq|s&p|dow|inflation|cpi|jobs|treasur\w*|tariffs?|chips?)\b", re.I)
        u = list(dict.fromkeys(heads))
        ipo = re.compile(rf"\b({MEGA_IPOS})\b.*\b(IPO|prices|priced|pricing|debut|listing|goes public)\b", re.I)
        m["heads"] = ([h for h in u if ipo.search(h)][:1] + [h for h in u if geo.search(h) and not ipo.search(h)][:2]
                      + [h for h in u if mkt.search(h) and not geo.search(h) and not ipo.search(h)])[:3]
    except Exception:
        m["heads"] = []
    # is the 10-year at a multi-year high? (monthly history, highest-since year)
    try:
        t = bars("^TNX", "max"); now = m.get("^TNX_px")
        older = [x for x in t if x[0] < d["date"][:4] and max(x[1], x[2]) >= now]
        m["tnx_since"] = older[-1][0][:4] if older else None
    except Exception:
        pass
    # biggest basket movers, only once today's bar exists
    mv = []
    for s in CORE:
        if s in ("QQQ", "SPY"): continue
        b = _bars.get(s) or []
        if len(b) > 1 and b[-1][0] == d["date"]: mv.append((s, (b[-1][1] / b[-2][1] - 1) * 100))
    m["movers"] = sorted(mv, key=lambda x: -abs(x[1]))[:3]
    return m


FUTS = [("ES=F", "S&P"), ("NQ=F", "Nasdaq"), ("YM=F", "Dow"), ("RTY=F", "Russell"), ("CL=F", "Oil"), ("GC=F", "Gold")]


def session_start(now):
    """Most recent CME open: 5 PM Central, Sunday through Thursday."""
    t = now.replace(hour=17, minute=0, second=0, microsecond=0)
    if t > now: t -= datetime.timedelta(days=1)
    while t.weekday() in (4, 5): t -= datetime.timedelta(days=1)   # no session opens Fri or Sat
    return t


def futures(now=None):
    """[(name, price, % vs the prior session's close, trading now?)] for the main futures."""
    ct = ZoneInfo("America/Chicago"); now = now or datetime.datetime.now(ct); s0 = session_start(now)
    out = []
    for sym, name in FUTS:
        try:
            q = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=5d&interval=15m")["chart"]["result"][0]
            pts = [(datetime.datetime.fromtimestamp(t, ct), c) for t, c in zip(q["timestamp"], q["indicators"]["quote"][0]["close"]) if c]
            last = pts[-1]; live = last[0] >= s0
            base = s0 if live else session_start(s0 - datetime.timedelta(minutes=1))
            prev = [c for t, c in pts if t < base]
            if prev: out.append((name, last[1], (last[1] / prev[-1] - 1) * 100, live))
        except Exception:
            pass
    return out


def move_bucket(m):
    """QQQ+1 / SPY-2 ... the push fires when this changes, i.e. on crossing 1% or 2%."""
    b = []
    for s in ("QQQ", "SPY"):
        v = m.get(s)
        if v is not None and abs(v) >= 1: b.append(f"{s}{'+' if v > 0 else '-'}{min(int(abs(v)), 2)}")
    return b


ALERT_STATE = os.path.join(DOCS, ".alert-state.json")

def alert_key(d, open_):
    """What would make this message worth reading. Price alone is not it."""
    fired = sorted([x["sym"] for x in d["F"]]
                   + (["VIX"] if d["vix_fires"] else [])
                   + ([x["sym"] for x in d["S"]] if d["vix"] >= 25 else []))
    soon = sorted(f"{r['symbol']}{r.get('dte')}" for r in open_
                  if r.get("kind") == "call" and (r.get("dte") or 99) <= 21)
    steps = sorted(f"{r['symbol']}{int((r.get('pl_pct') or 0) // 10)}{'!' if (r.get('dte') or 99) <= 7 else ''}"
                   f"{'^' if (r.get('to_target') if r.get('to_target') is not None else 99) <= 5 else ''}"
                   for r in open_ if r.get("acct") in ("real", "paper-auto", "bot", "bot-leaps", "bot-tickets", "paper", "small", "big"))
    return json.dumps(dict(date=d["date"], fired=fired, soon=soon, steps=steps,
                           watch=sorted(w["sym"] + w["date"] for w in d.get("watch", [])),
                           levels=sorted(x["symbol"] + x["way"] for x in d.get("levels", [])),
                           errs=len(d["errors"]), regime=d["regime"]), sort_keys=True)


def should_push(d, open_, name="key", key=None):
    """(send?, why). Closing run and first-of-day always go; the rest must earn it.
    name="key" is the trade report; name="mkt" the market report, keyed on the 1%/2% bucket."""
    now = datetime.datetime.now(datetime.timezone.utc)
    closing = now.astimezone(ZoneInfo("America/New_York")).hour >= 16   # after the 4pm ET close (DST-safe; was UTC hour 20)
    prev = {}
    if os.path.exists(ALERT_STATE):
        try: prev = json.load(open(ALERT_STATE))
        except Exception: prev = {}
    key = key or alert_key(d, open_)
    first = prev.get("date") != d["date"] or name not in prev
    changed = prev.get(name) != key
    json.dump({**(prev if prev.get("date") == d["date"] else {}),
               "date": d["date"], name: key, "at": now.isoformat()}, open(ALERT_STATE, "w"))
    if closing: return True, "close"
    if first:   return True, "first run today"
    if changed: return True, "something changed"
    return False, "nothing changed"


SENT = os.path.join(DOCS, ".sent-trades.json")


def fresh(d, mark=False, res=None, hold=None):
    """Weekdays only send what is NEW: a Setup F signal that STARTS (f_signals.track: NEW or RE-QUALIFIED get a card; the
    same signal on a later scan or day, and a flicker, get none), a Setup G watch not sent before, and level breaks (those
    fire once anyway). Arrington 2026-10-03: "one or two new trades vs sending all the trades".
    2026-12-03: the old memory was the symbol for 30 days, so a signal that ended and started again was silent (ZS 11-25).
    mark=True records the sends; res = what each channel answered for each stock (all failed -> not marked, tried again)."""
    import f_signals as FS, f_full
    today = datetime.date.fromisoformat(d["date"]); old = FS._mem(SENT)["F"]
    newF = FS.track("66", d.get("F", []), d.get("f_bar") or d["date"], SENT, hold=hold, meta=f_full.REV_META,   # first run on the new memory: what the old 30-day memory still covers is not new
                    seed=[s for s, day in old.items() if s != "VIX" and (today - datetime.date.fromisoformat(day)).days <= 30])
    if mark: FS.sent("66", res if res is not None else {r["sym"]: None for r in newF}, SENT)
    st_ = FS._mem(SENT)
    newG = [w for w in d.get("watch", []) if w["sym"] + w["date"] not in st_["G"]]
    newV = bool(d.get("vix_fires")) and ("VIX" not in st_["F"] or (today - datetime.date.fromisoformat(st_["F"]["VIX"])).days > 30)
    if mark:
        for w in newG: st_["G"][w["sym"] + w["date"]] = d["date"]
        if newV: st_["F"]["VIX"] = d["date"]
        json.dump(st_, open(SENT, "w"), indent=1)
    return {**d, "F": newF, "watch": newG, "taken": [], "vix_fires": newV}


def position_events(open_, closed, d):
    """Meaningful position events (real and bot books), each one sent once: a position closed today,
    entering the last 5% before its target, or entering its last 7 days before expiry."""
    ev = []
    for r in closed:
        if r.get("acct") in ("real", "paper-auto", "bot", "bot-leaps", "bot-tickets", "paper", "small", "big") and r.get("closed") == d["date"]:
            ev.append(("closed", r["id"]))
    for r in open_:
        if r.get("acct") not in ("real", "paper-auto", "bot", "bot-leaps", "bot-tickets", "paper", "small", "big"): continue
        if r.get("to_target") is not None and r["to_target"] <= 5: ev.append(("near", r["id"]))
        if r.get("expiry") and (datetime.date.fromisoformat(r["expiry"]) - datetime.date.fromisoformat(d["date"])).days <= 7:
            ev.append(("expiry", r["id"]))
    return ev


def f_sms(r):
    return f"LEDGER TESTED SETUP F: {r['sym']} bullish, ${r['px']:,.2f}, target ${r['tgt']:,.0f}, no stop, sell after 1 year. Chart and full card in Discord. You place any order yourself."


def pieces(text, limit=1900):
    """Pure. A message cut into pieces of at most `limit` characters, between blocks (blank lines). A single block longer than the limit is cut at line ends."""
    out, cur = [], ""
    for block in (text or "").split("\n\n"):
        while len(block) > limit:                                   # one huge block: cut at the last line end that fits
            k = block.rfind("\n", 0, limit); k = k if k > 0 else limit
            if cur: out.append(cur); cur = ""
            out.append(block[:k]); block = block[k:].lstrip("\n")
        if cur and len(cur) + 2 + len(block) > limit: out.append(cur); cur = block
        else: cur = (cur + "\n\n" + block) if cur else block
    return out + ([cur] if cur else [])


def dispatch(d, open_, closed, dow, send_tg=None, send_dc=None, send_file=None, send_sms=None):
    """Who gets what, when (Arrington 2026-10-03):
      every run   market report when it has news (first run of the day = the premarket briefing)
      weekdays    a trade message ONLY for new things: a new Setup F opportunity, a new Setup G watch,
                  a level break, a new Setup VIX, or a meaningful position event -- each sent once
      Saturday    the weekend report: every position, the week's closes, all current F fires
      Sunday      the futures briefing only (market report)
    Paper fills (the bots' confirmed orders) are sent by autotrade.py to #paper-portfolio, apart from these."""
    send_tg = send_tg or (lambda t: notify(t, discord_too=False)); send_dc = send_dc or discord
    send_file = send_file or (lambda t, png, r: discord_file(t, png, r, want_id=True) if send_dc is discord else send_dc(t, r))
    from autotrade import SHARE_REAL
    import f_signals
    pub = lambda R: [r for r in R if SHARE_REAL or r.get("acct") != "real"]
    out = []
    # THE CUT (Arrington 2026-10-17): no Setup G watch, F FORMING, level or VIX cards, no shorts list -- untested
    # or failed in the gauntlets. The data stays in data.json for the site, the bot and Version 1; only the
    # Discord/Telegram message goes. Pattern #7 (ihs) still rides in the "watch" part, so that part goes to #trades.
    # 2026-12-03: F FORMING comes back as a PRELIMINARY card only when alerts_config.json says approaching: true (off by default).
    d = {**d, "watch": [], "forming": d.get("forming", []) if f_signals.cfg()["approaching"] else [], "levels": [], "vix_fires": False, "S": []}
    if dow >= 5:   # a close first read on a weekend is logged now; its card goes out at the next weekday scan
        try: fresh(d, hold="weekend")
        except Exception as e: print(f"  setup F record failed: {str(e)[:60]}")
    send, why = should_push(d, open_, "mkt", market_key(d))
    if send:
        t = market_report(d); send_tg(t); send_dc(t, "market"); out.append(("market", why))
    if dow == 5:
        full = dict(title="WEEKEND REPORT · ALL TRADES", closed_days=7)
        # 2026-12-05 (approved by the owner): a Setup F signal reported before is listed as an existing opportunity, never under BUY / NEW TRADES.
        # A new or re-qualified signal keeps its own card (the weekday branch below); on a Saturday it is only named here.
        try:
            ex, wait = f_signals.existing(d["F"], lambda s, day: next((x[1] for x in reversed(bars(s)) if x[0] <= day), None), mem=SENT)
            if wait: ex += [f"New since the last report: {', '.join(wait)} · each gets its own card at the next weekday scan", ""]
        except Exception as e: ex = [f"Setup F stocks on the list: {', '.join(r['sym'] for r in d['F'])} (details failed: {str(e)[:40]})", ""] if d["F"] else []
        wd = {**d, "F": []}
        send_tg(summary(wd, open_, closed, extra=ex, **full))
        P = summary(wd if SHARE_REAL else {**wd, "taken": []}, pub(open_), pub(closed), parts=True, **full)
        if ex: P["trades"] = "\n".join(ex).strip()
        for route, part in P.items():
            for piece in pieces(part): send_dc(piece, "trades" if route == "watch" else route)   # 2026-12-05 (approved): Discord takes 2,000 characters; a longer part goes out as several messages, cut between positions, so none is lost
        out.append(("weekend", "all positions"))
    elif dow < 5:
        nd = fresh(d)
        st_ = json.load(open(SENT)) if os.path.exists(SENT) else {"F": {}, "G": {}}
        sent_e = set(st_.get("E", []))
        ev = []   # position cards are weekly (Saturday) since 2026-10-17; the bot's live board and exit texts cover the week
        ids = {i for _, i in ev}
        ev_open = [r for r in open_ if r["id"] in ids]; ev_closed = [r for r in closed if r["id"] in ids]
        if nd["F"] or nd["watch"] or nd.get("levels") or nd.get("ihs") or nd.get("ihs_gone") or nd.get("forming") or nd.get("vix_fires") or ev:
            late = datetime.datetime.now(ZoneInfo("America/Chicago")).hour >= 15   # the 16:30 run: act tomorrow
            # phone texts (2026-12-02): each event reaches this block once (pattern state file, Setup F run memory), so each texts once;
            # a pattern whose valid time has passed still shows in Discord but does not text
            for x in nd.get("ihs", []):
                if x.get("qty", 0) >= 1 and "passed" not in x.get("valid", ""): (send_sms or sms)(streaks.sms_pattern(x, (nd.get("streaks") or {}).get(x["sym"])))
            res = {r["sym"]: dict(sms=(send_sms or sms)(f_sms(r))) for r in nd["F"]}   # Setup F: what each channel answered for each stock
            for x in nd.get("ihs_gone", []): (send_sms or sms)(f"LEDGER: {x['sym']} Pattern #7 ({x['tf']}, alerted {x['at'][5:10]}) INVALIDATED. Closed ${x['close']:,.2f} under the stop ${x['stop']:,.2f}.")
            msg = summary(nd, ev_open, ev_closed, title=("NEW TRADE" if (nd["F"] or nd.get("vix_fires")) else "UPDATE")
                          + (" · AFTER CLOSE · for tomorrow" if late else ""))
            tg = send_tg(msg)
            for route, part in summary({**nd, "F": []}, [], pub(ev_closed), parts=True, after_close=late).items():
                if part: send_dc(part, "trades" if route == "watch" else route)
            for r in pub(ev_open):   # one message per position event: its chart, the update card under it
                try: png = chart_pos(r)
                except Exception as e: png = None; print(f"  chart {r['symbol']} failed: {str(e)[:40]}")
                send_file(summary({**nd, "F": [], "watch": [], "levels": [], "vix_fires": False}, [r], parts=True)["updates"], png, "updates")
            for r in nd["F"]:   # one message per new Setup F trade: its chart, the card under it
                card = summary({**nd, "F": [r], "watch": [], "levels": [], "vix_fires": False}, [], parts=True, after_close=late)["trades"]
                try: png = chart_f(r["sym"], r["px"], r["tgt"], option="CALL" in card)
                except Exception as e: png = None; print(f"  chart {r['sym']} failed: {str(e)[:40]}")
                res[r["sym"]].update(telegram=tg, discord=send_file(card, png, "trades"))
            fresh(d, mark=True, res=res)   # a stock is marked sent only if one channel took it; else it is tried again at the next scan
            st_ = json.load(open(SENT)); st_["E"] = sorted(sent_e | {"|".join(e) for e in ev}); json.dump(st_, open(SENT, "w"), indent=1)
            out.append(("trades", f"F {[r['sym'] for r in nd['F']]} · G {[w['sym'] for w in nd['watch']]} · events {ev}"))
    for o in out: print(f"  {o[0]} pushed ({o[1]})")
    if not out: print("  nothing new to send")
    return out


def market_key(d):
    ny = datetime.datetime.now(ZoneInfo("America/New_York"))
    return json.dumps([(ny.hour, ny.minute) < (9, 30), move_bucket(d.get("market", {})), (d.get("bubble") or {}).get("phase"), (d.get("bubble") or {}).get("gap_alerts"), (d.get("trend") or {}).get("state"),
                       sorted(((d.get("playbook") or {}).get("flips") or {}).items()),
                       mega_ipo_headlines(d.get("market", {}))[:1], sorted(x["acc"] for x in d.get("filings", [])),
                       sorted(c["effective"] + c["added"] + c["removed"] for c in d.get("sp500", [])[:6])])


# ── push ───────────────────────────────────────────────────────────────────────
# Nine days in ten this message saves you opening the page at all. On the tenth
# it reaches you before the open. No token set means it silently does nothing.
def to_discord(text):
    """Telegram HTML -> Discord markdown. The same message, both places."""
    import re, html
    t = re.sub(r'<a href="([^"]+)">(.*?)</a>', r"[\2](<\1>)", text)
    t = t.replace("<b>", "**").replace("</b>", "**").replace("<i>", "*").replace("</i>", "*")
    return html.unescape(t)


# channel -> env var holding that channel's webhook. Any unset one falls back to DISCORD_WEBHOOK.
ROUTES = {"watch": "DISCORD_WEBHOOK_WATCH", "market": "DISCORD_WEBHOOK_MARKET", "trades": "DISCORD_WEBHOOK_TRADES",
          "updates": "DISCORD_WEBHOOK_UPDATES", "ledger": "DISCORD_WEBHOOK_LEDGER",
          "paper": "DISCORD_WEBHOOK_PAPER"}


_SENT = [0, 0]   # [ok, failed] for delivery.py; printed at exit as LEDGER_SENT
import atexit; atexit.register(lambda: print(f"LEDGER_SENT ok={_SENT[0]} failed={_SENT[1]}"))


def discord(text, route=None):
    """Post to a Discord channel webhook. Unset means it does nothing."""
    if route == "watch" and not os.environ.get("DISCORD_WEBHOOK_WATCH"): route = "updates"
    url = os.environ.get(ROUTES.get(route, "")) or os.environ.get("DISCORD_WEBHOOK")
    if not url: return False
    try:
        urllib.request.urlopen(urllib.request.Request(
            url, data=json.dumps(dict(content=to_discord(text)[:2000])).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "Ledger (stockcharter-scan)"}), timeout=20).read()
        _SENT[0] += 1; return True
    except Exception as e:
        print(f"discord failed: {str(e)[:60]}"); _SENT[1] += 1
        return False


def _chart(sym, title, lines, start=-190, mark=None):
    """Phone-sized PNG: daily candles, 30/200-day EMAs, labeled flat lines [(price, label, color, style)],
    a circle at mark=(index, price). None if matplotlib is missing (the post goes out as text)."""
    try:
        import io, matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
    except ImportError: return None
    b = bars(sym); c = [x[1] for x in b]; e10, e30 = ema(c, 10)[start:], ema(c, 30)[start:]; b = b[start:]; n = len(b)
    fig, ax = plt.subplots(figsize=(8, 5), dpi=110)
    for k, (_, cl, hi, lo, op, _v) in enumerate(b):
        col = "#26a69a" if cl >= op else "#ef5350"   # TradingView colors
        ax.vlines(k, lo, hi, color=col, lw=0.8); ax.bar(k, abs(cl - op) or cl * 0.001, bottom=min(cl, op), color=col, width=0.7)
    ax.plot(e10, color="#43a047", lw=1.6, label="10 EMA"); ax.plot(e30, color="#1e88e5", lw=1.6, label="30 EMA")
    for k in range(5, n):   # the EMA cross (not in the first bars, where the legend sits): green + when the 10 crosses over the 30, red X when it crosses under
        if (e10[k] > e30[k]) != (e10[k - 1] > e30[k - 1]):
            up = e10[k] > e30[k]   # big green + up, big red X down
            ax.plot(k, e30[k], "P" if up else "X", ms=18, color="#43a047" if up else "#e53935", mec="white", mew=1, zorder=5)
    box = dict(facecolor="white", edgecolor="none", alpha=0.85, pad=1.5)
    for y, lbl, col, ls, *right in lines:      # a 5th item True puts the label on the right edge
        ax.axhline(y, color=col, ls=ls, lw=1.2)
        ax.text(n - 2 if right else 2, y, lbl, va="bottom", ha="right" if right else "left", fontsize=10, color=col, bbox=box)
    if mark: ax.plot(mark[0] if mark[0] >= 0 else n + mark[0], mark[1], "o", ms=8, mfc="none", mec="#000", mew=1.5)
    ax.set_xlim(-2, n + 2); step = max(1, n // 6)
    ax.set_xticks(range(0, n, step), [datetime.date.fromisoformat(b[k][0]).strftime("%b %-d" if n < 90 else "%b") for k in range(0, n, step)], fontsize=9)
    ax.set_title(title, fontsize=12, loc="left"); ax.legend(loc="lower left", fontsize=9, frameon=False); ax.grid(alpha=0.2); fig.tight_layout()
    buf = io.BytesIO(); fig.savefig(buf, format="png"); plt.close(fig)
    return buf.getvalue()


def chart_f(sym, px, tgt, option=False):
    """New Setup F trade: ~9 months, entry and target."""
    return _chart(sym, f"{sym} · Setup F signal {bars(sym)[-1][0][5:]} · daily" + (" · UNDERLYING STOCK, not the call" if option else ""),
                  [(tgt, f"TARGET ${tgt:,.2f} (old high) · +{(tgt / px - 1) * 100:.0f}%", "#2e7d32", "--"),
                   (px, f"ENTRY ${px:,.2f}", "#000", ":")], mark=(-1, px))


def chart_pos(r):
    """Position update: price since the trade opened (+20 sessions before), the target, and the
    active exit level (once the target is touched, the stop sits at the target)."""
    b = bars(r["symbol"]); k = next((i for i, x in enumerate(b) if x[0] >= r["opened"]), len(b) - 1)
    start = max(0, k - 20) - len(b); ent = b[k][1]; tgt = float(r["target"]) if r.get("target") else None
    lines = [(ent, f"OPENED {b[k][0][5:]} · stock ${ent:,.2f}", "#000", ":")]
    if tgt: lines.append((tgt, (f"STOP AT TARGET ${tgt:,.2f} (target touched)" if r.get("armed") else f"TARGET ${tgt:,.2f}"),
                          "#c62828" if r.get("armed") else "#2e7d32", "--"))
    return _chart(r["symbol"], f"{r['symbol']} · since entry" + (" · UNDERLYING STOCK, not the call" if r.get("kind") == "call" else ""),
                  lines, start=start, mark=(k - (len(b) + start), ent))


def discord_file(text, png, route=None, name="chart.png", want_id=False):
    """Webhook post with one image attached (multipart). Falls back to text only.
    want_id (2026-12-03, Setup F cards): ask Discord to answer with the message it made (?wait=true) and return
    dict(id, ch) instead of True, so the bot can later read the owner's ✅ on that card (f_signals.poll_seen)."""
    if route == "watch" and not os.environ.get("DISCORD_WEBHOOK_WATCH"): route = "updates"
    url = os.environ.get(ROUTES.get(route, "")) or os.environ.get("DISCORD_WEBHOOK")
    if not url: return False
    if not png and not want_id: return discord(text, route)
    k = "ledgerboundary7MA4YWxk"
    body = (f"--{k}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\nContent-Type: application/json\r\n\r\n"
            + json.dumps(dict(content=to_discord(text)[:2000]))).encode()
    if png: body += (f"\r\n--{k}\r\nContent-Disposition: form-data; name=\"files[0]\"; "
                     f"filename=\"{name}\"\r\nContent-Type: image/png\r\n\r\n").encode() + png
    body += f"\r\n--{k}--\r\n".encode()
    try:
        raw = urllib.request.urlopen(urllib.request.Request(url + (("&" if "?" in url else "?") + "wait=true" if want_id else ""), data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={k}", "User-Agent": "Ledger (stockcharter-scan)"}), timeout=30).read()
        _SENT[0] += 1
        try: m = json.loads(raw) if want_id else {}
        except Exception: m = {}
        m = m if isinstance(m, dict) else {}   # the post went out: an odd answer must never reach the except below and post it twice
        return dict(id=m["id"], ch=m["channel_id"]) if m.get("id") and m.get("channel_id") else True
    except Exception as e:
        print(f"discord chart failed: {str(e)[:60]}"); return discord(text, route)


def sms(text):
    """A real text message through Textbelt (2026-12-02). Off until TEXTBELT_KEY and SMS_TO are in the env file (never in the repo).
    If Textbelt refuses (quota used up, bad number) or is down, the same words go to Telegram at once."""
    key, to = os.environ.get("TEXTBELT_KEY"), os.environ.get("SMS_TO")
    if not (key and to): return False
    import phone
    if phone.cfg()["via"] == "relay": return phone.text("entry", text)   # 2026-12-05: the provider refuses the server's country, so the Mac reads the outbox and sends it. True = queued; no text id comes back
    try:
        r = json.loads(urllib.request.urlopen("https://textbelt.com/text", urllib.parse.urlencode(dict(phone=to, message=text[:450], key=key)).encode(), timeout=20).read())
        if r.get("success"):
            _SENT[0] += 1; print(f"sms sent · {r.get('quotaRemaining')} texts left"); return r.get("textId") or True   # the id lets f_signals.check_sms ask later if it was DELIVERED
        why = str(r.get("error"))[:60]
    except Exception as e: why = type(e).__name__   # the name only: an error text could carry the request
    print(f"sms failed: {why}"); _SENT[1] += 1
    notify(f"{html.escape(text)}\n<i>(sent here because the text message failed: {html.escape(why)})</i>", discord_too=False)
    return False


def notify(text, route=None, discord_too=True):
    if discord_too: discord(text, route)
    tok, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT")
    if not (tok and chat): return False
    try:
        body = urllib.parse.urlencode(dict(chat_id=chat, text=text,
                                           parse_mode="HTML",
                                           disable_web_page_preview="true")).encode()
        urllib.request.urlopen(
            urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=body),
            timeout=20).read()
        _SENT[0] += 1; return True
    except Exception as e:
        print(f"notify failed: {str(e)[:60]}"); _SENT[1] += 1
        return False


def writeup(d, m, pre=True):
    """Plain sentences from the numbers, the way a person would brief it. Rules, not AI.
    Before the open it leads with futures; during the day with QQQ's move so far."""
    W, P = ["<b>1 · MARKET DIRECTION</b>"], []
    # the 15-minute futures series knows about the Sunday open; the daily quote does not
    nq = next((c for n, p, c, live in m.get("fut") or [] if n == "Nasdaq"), m.get("NQ=F")) if pre else None
    q = m.get("QQQ")
    if not pre and q is not None:
        size = "a big day" if abs(q) >= 1 else "a normal day" if abs(q) >= 0.3 else "a quiet day"
        P.append(f"<b>QQQ is {'up' if q > 0 else 'down'} {abs(q):.1f}% today</b>, {size}.")
    nq_live = next((live for n, p, c, live in m.get("fut") or [] if n == "Nasdaq"), True)
    ct = datetime.datetime.now(ZoneInfo("America/Chicago"))
    if ct.weekday() == 5 or (ct.weekday() == 6 and ct.hour < 17) or (ct.weekday() == 4 and ct.hour >= 16):
        nq_live = False     # futures are shut from Friday 4 PM to Sunday 5 PM CT
    if nq is not None and not nq_live:   # weekend: say what the last session did, not "an open"
        P.append(f"<b>Futures are closed until Sunday 5 PM CT.</b> The last session, Nasdaq futures "
                 f"{'rose' if nq > 0 else 'fell'} {abs(nq):.1f}%.")
    elif nq is not None:
        size = "a big open" if abs(nq) >= 1 else "a normal open" if abs(nq) >= 0.3 else "a flat open"
        P.append(f"<b>Nasdaq futures are {'up' if nq > 0 else 'down'} {abs(nq):.1f}%</b>, {size}.")
    r, rc = m.get("^TNX_px"), m.get("^TNX_chg")
    if r is not None:
        since = f", the highest since {m['tnx_since']}" if m.get("tnx_since") and int(m["tnx_since"]) < int(d["date"][:4]) - 1 else ""
        if rc >= 0.05: P.append(f"Rates jumped: the 10-year is {r:.2f}%{since}. Rising rates hit tech and QQQ hardest.")
        elif rc <= -0.05: P.append(f"Rates fell to {r:.2f}%. Falling rates help tech.")
        else: P.append(f"Rates are steady at {r:.2f}%{since}.")
    o = m.get("CL=F")
    if o is not None and abs(o) >= 1:
        P.append(f"Oil is {'up' if o > 0 else 'down'} {abs(o):.1f}% to ${m['CL=F_px']:.0f}"
                 + (", which feeds inflation fear." if o > 0 else ", which eases inflation fear."))
    v, vc = m.get("^VIX_px"), m.get("^VIX_chg")
    if v is not None:
        zone = "calm" if v < 16 else "normal" if v < 20 else "elevated, big swings both ways" if v < 25 else "high"
        P.append(f"VIX is {v:.1f} ({'+' if vc >= 0 else ''}{vc:.1f}), {zone}.")
    W.append(" ".join(P))
    for e in m.get("events", []): W += ["", f"<b>Today:</b> {e}."]
    if m.get("heads"): W += [""] + [f"· <i>{h}</i>" for h in m["heads"]]
    if not pre and move_bucket(m) and m.get("movers"):
        W += ["", "Biggest basket moves: " + " · ".join(f"{s} {v:+.1f}%" for s, v in m["movers"])]
    fut = m.get("fut") or []
    if pre and fut:
        live = any(f[3] for f in fut)
        W += ["", "<b>FUTURES</b>" + ("" if live else " · closed, last session")]
        W += [f"{n} {p:,.2f} {c:+.1f}%" for n, p, c, _ in fut]
    # yesterday's close -> now, the same arrow as the trade cards
    W.append("")
    for s in ("QQQ", "SPY", "USO", "^VIX"):
        name = s.lstrip("^")
        if not pre and m.get(s + "_px") and m.get(s) is not None:   # in session: prior close from the day change
            m = {**m, s + "_pre": (m[s + "_px"] / (1 + m[s] / 100), m[s + "_px"])}
        if not m.get(s + "_pre"):   # no premarket print yet: yesterday's close alone
            if m.get(s + "_px"): W.append(f"{name} ${m[s + '_px']:,.2f}")
            continue
        a, b = m[s + "_pre"]
        chg = f"{b - a:+.1f}" if s == "^VIX" else f"{(b / a - 1) * 100:+.1f}%"
        u = "" if s == "^VIX" else "$"   # VIX is points, not dollars
        W.append(f"{name} {u}{a:,.2f} → <b>{u}{b:,.2f}</b> {chg}"
                 + (f" · ±${m[s + '_exp']:.0f} {m['exp_by']}" if m.get(s + "_exp") else ""))
    # S&P 500 changes effective in the last 7 days or still ahead -- index funds must trade them
    today = datetime.date.fromisoformat(d["date"]); mine = set(UNIVERSE) | set(CORE)
    for c in d.get("sp500", []):
        days = (datetime.date.fromisoformat(c["effective"]) - today).days
        if days < -7: continue
        when = f"on {datetime.date.fromisoformat(c['effective']).strftime('%b %-d')}"
        who = lambda t: f"<b>{t}</b>" + (" (you scan it)" if t in mine else "")
        if c["added"]: W.append(f"<b>S&P 500:</b> {who(c['added'])} joins {'' if days < 0 else 'effective '}{when}"
                                + (f", replacing {who(c['removed'])}" if c["removed"] else "") + ".")
        elif c["removed"]: W.append(f"<b>S&P 500:</b> {who(c['removed'])} leaves {when}.")
    rows = d.get("direction") or []
    if rows: W += [""] + direction_index_lines(rows)
    if (d.get("trend") or {}).get("state"):   # a different rule from the direction check: daily AND 4-hour EMAs, held 3 days
        W += ["", "<b>Trend flag</b> · a separate, slower rule"] + trend_lines(d["trend"])[:1]
    sk = streaks.stock_lines([r for s, r in (d.get("streaks") or {}).items() if s in DIRECTION_SYMS])   # 2026-12-02: arrows and streaks, no averages
    if sk: W += ["", "<b>2 · STOCK DIRECTION</b>"] + sk
    bb = d.get("bubble")
    if bb and bb["phase"] > 1:
        ph = bb["phases"][bb["phase"] - 1]
        W += ["", "<b>3 · MARKET PHASES</b>", f"<b>AI BUBBLE PLAN · PHASE {bb['phase']}: {ph['name'].upper()}</b> (since {bb['since'][5:]})"] \
             + [f"Why: {ph['when']}.", "What to do:"] + [f"· {x}" for x in ph["do"]] + [""] + phase_gap(bb)
    f = [x["sym"] for x in d.get("F", [])]
    W += ["", "<b>4 · TRADE SETUPS</b>", f"<b>Setup F:</b> {', '.join(f)}. Details in the trade report." if f else "<b>Setup F:</b> nothing fires."]
    if pre and nq is not None and abs(nq) >= 1:
        W.append("<b>Big open expected. Do not trade the first 30 minutes.</b>")
    return W


ALERT_TEXT = {
    ("rule_a", False): ("🚨 BEAR RULE A FIRED", ["S&P closed 20 days in a row under its 200-day line",
                         "Move the SPY core to cash · deposits wait in cash", "Back in after 20 closes above the line"]),
    ("rule_a", True): ("✅ BEAR RULE A CLEARED", ["S&P closed 20 days in a row back above its 200-day line", "Buy back the SPY core"]),
    ("household", True): ("🟡 HOUSEHOLD SCORE 50+", ["No new Setup F trades", "Deposits wait in cash"]),
    ("household", False): ("✅ HOUSEHOLD SCORE BACK UNDER 50", ["Setup F trades back on"]),
    ("curve", True): ("🟡 YIELD CURVE INVERTED", ["Recession odds up for the next 1-3 years", "Watch the banks first: XLF, KRE", "Nothing to sell on this alone"]),
    ("curve", False): ("✅ YIELD CURVE BACK TO NORMAL", ["Recessions often start after this -- keep watching"]),
}


def alerts(d, m):
    """Loud lines at the very top of the market report, on the run where something changed."""
    A = []
    bb = d.get("bubble") or {}
    if bb.get("changed_from"):
        ph = bb["phases"][bb["phase"] - 1]
        A += [f"<b>🚨 AI BUBBLE PLAN: PHASE {bb['changed_from']} → PHASE {bb['phase']} ({ph['name'].upper()})</b>", f"<i>A 4-step plan for a possible AI bubble. Phase {bb['phase']} = {ph['when']}.</i>"] + [f"· {x}" for x in ph["do"]] + [""]
    if (d.get("trend") or {}).get("changed"): A += trend_lines(d["trend"], bb) + [""]
    for t in bb.get("gap_alerts") or []:
        A += [f"<b>📉 AI BUBBLE PLAN: {t}</b>"] + [x for x in phase_gap(bb)] + [""]
    for k, v in ((d.get("playbook") or {}).get("flips") or {}).items():
        t, lines = ALERT_TEXT[(k, v)]
        A += [f"<b>{t}</b>"] + [f"· {x}" for x in lines] + [""]
    ipo = mega_ipo_headlines(m)
    if ipo and not any((d.get("bubble") or {}).get("ipo", {}).values()):
        A += ["<b>⚠ POSSIBLE BUBBLE SIGNAL 2 (mega-IPO)</b>", f"· <i>{ipo[0]}</i>", "· Tell Claude to confirm it -- that would move the plan to Phase 3", ""]
    elif ipo:   # signal 2 already fired: another mega-IPO is a late-bubble heads-up, not a phase change
        A += ["<b>⚠ ANOTHER MEGA-IPO (late-bubble sign)</b>", f"· <i>{ipo[0]}</i>",
              "· Signal 2 already fired (SpaceX) -- no phase change", "· Bubbles tend to top as the biggest companies sell stock", ""]
    return A


MEGA_IPOS = r"SpaceX|OpenAI|Anthropic|xAI"   # 2026-10-02: Anthropic reported to target a ~$2T listing by Nov 2026


ITEMS_8K = {"1.01": "signed a major agreement", "1.02": "ended a major agreement", "1.05": "cybersecurity incident",
            "2.01": "completed a purchase or sale", "2.02": "earnings results", "2.03": "took on new debt",
            "2.05": "restructuring / layoffs", "2.06": "wrote down assets", "3.01": "listing problem (delisting notice)",
            "3.02": "sold new shares", "4.01": "changed auditor", "4.02": "past results can't be relied on (restatement)",
            "5.01": "change in control", "5.02": "executive or board change", "5.03": "changed bylaws or fiscal year",
            "5.07": "shareholder vote results", "7.01": "investor presentation", "8.01": "other news"}


def company_filings(syms, days=3):
    """New SEC filings for the stocks you hold or Setup F fired on (2026-10-09). 8-K = official news a
    company must file within 4 business days (earnings, CEO changes, deals, layoffs); also 10-Q/10-K
    and S-1/424B (new shares). EDGAR is free and official. ponytail: company press-release feeds are
    not uniform, so they are skipped -- an earnings release is filed as an 8-K item 2.02 anyway."""
    global _cik
    if _cik is None:
        m = get("https://www.sec.gov/files/company_tickers.json", SEC_UA)
        _cik = {v["ticker"]: str(v["cik_str"]).zfill(10) for v in m.values()}
    since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat(); out = []
    for sym in sorted(set(syms)):
        c = _cik.get(sym.replace(".", "-")) or _cik.get(sym)
        if not c: continue
        try: r = get(f"https://data.sec.gov/submissions/CIK{c}.json", SEC_UA)["filings"]["recent"]
        except Exception: continue
        for i, form in enumerate(r["form"]):
            if r["filingDate"][i] < since: break
            if form not in ("8-K", "10-Q", "10-K", "S-1", "424B5", "SC 13D"): continue
            what = ", ".join(ITEMS_8K[x] for x in (r.get("items") or [""] * (i + 1))[i].split(",") if x in ITEMS_8K) if form == "8-K" else \
                   {"10-Q": "quarterly report", "10-K": "annual report", "S-1": "registering new shares", "424B5": "selling new shares",
                    "SC 13D": "an investor took a 5%+ stake"}[form]
            acc = r["accessionNumber"][i]
            out.append(dict(sym=sym, form=form, date=r["filingDate"][i], what=what or "filing", acc=acc,
                            url=f"https://www.sec.gov/Archives/edgar/data/{int(c)}/{acc.replace('-', '')}/{r['primaryDocument'][i]}"))
        time.sleep(0.12)   # SEC asks for under 10 requests a second
    return out


def mega_ipo_headlines(m):
    import re
    return [h for h in (m.get("heads") or []) if re.search(rf"\b({MEGA_IPOS})\b.*\b(IPO|prices|priced|pricing|debut|listing|goes public)\b", h, re.I)]


def gap_pct(base, last):
    """Pure. Premarket gap in % from yesterday's close."""
    return None if not base or not last else round((last / base - 1) * 100, 1)


def gappers(d, n=8):
    """Premarket last trade vs yesterday's close for the watch list and today's Setup F names; |gap| >= 1%, biggest first."""
    names = list(dict.fromkeys([x for x in UNIVERSE + CORE if x not in ("QQQ", "SPY")] + [r["sym"] for r in d.get("F", [])]
                               + [r["sym"] for r in (json.load(open(os.path.join(DOCS, "f_full.json"))).get("F", []) if os.path.exists(os.path.join(DOCS, "f_full.json")) else [])]))
    out = []
    for s in names:
        try:
            r = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{s}?range=1d&interval=1m&includePrePost=true")["chart"]["result"][0]
            last = [c for c in r["indicators"]["quote"][0]["close"] if c]; g = gap_pct(r["meta"].get("regularMarketPrice"), last[-1] if last else None)
            if g is not None and abs(g) >= 1: out.append((s, g))
        except Exception:
            pass
    return sorted(out, key=lambda x: -abs(x[1]))[:n]


def market_report(d):
    """Message 1 of 2: where the market is. Separate from the trades on purpose."""
    M = []
    m = d.get("market", {})
    ny = datetime.datetime.now(ZoneInfo("America/New_York"))
    weekend = ny.weekday() >= 5
    pre = weekend or (ny.hour, ny.minute) < (9, 30)   # on weekends the futures are the only live market
    head = (("SUNDAY FUTURES" if ny.weekday() == 6 and ny.hour >= 18 else "WEEKEND REPORT") if weekend else
            "PREMARKET REPORT" if pre else
            f"{'▲' if (m.get('QQQ') or 0) > 0 else '▼'} BIG MOVE TODAY" if move_bucket(m) else "MARKET REPORT")
    F_ = [f"· <b>{x['sym']}</b> {x['form']} {x['date'][5:]}: {x['what']} · <a href=\"{x['url']}\">filing</a>" for x in d.get("filings", [])]
    G_ = ([f"· <b>{s}</b> {g:+.1f}%" for s, g in m.get("gaps") or []] + ["<i>A gap does not tell which way the day goes.</i>"]) if pre and m.get("gaps") else []
    M += [f"<b>{head}</b>", ""] + writeup(d, m, pre) + (["", "<b>GAPS</b> (premarket vs yesterday's close, 1%+, watch list + Setup F)"] + G_ if G_ else []) \
         + (["", "<b>COMPANY FILINGS</b> (your stocks + Setup F, last 3 days)"] + F_ if F_ else []) + ["", f"<i>Not a signal. Test history: <a href=\"{REFERENCE_URL}\">reference page</a></i>"]
    if weekend:
        try: M += [""] + weekly_trend()
        except Exception as e: print(f"weekly trend failed: {str(e)[:60]}")
    if head == "WEEKEND REPORT":   # delivery check (delivery.py): how the scheduled runs went this week
        try:
            import delivery; w = delivery.week()
            M += ["", f"<b>DELIVERY THIS WEEK</b> · {w['ok']} of {w['slots']} runs went out · {w['recovered_after_retry']} needed a retry"
                      f" · {w['never_ran_ok']} never succeeded · {w['ran_but_sent_nothing']} closing runs sent nothing"]
        except Exception as e: print(f"delivery summary failed: {str(e)[:60]}")
        try:
            import hedge_watch; M += ["", hedge_watch.line()]   # paper log of the put-hedge idea, not a rule
        except Exception as e: print(f"hedge line failed: {str(e)[:60]}")
    M = alerts(d, m) + M
    return "\n".join(M)


def panic_day(sym, look=21):
    """Latest day in the last `look` sessions the stock fell 5%+ on 3x its 50-day volume, or None.
    thesis/volume/volume.md: those keep lagging for about a month (-1.46pp without top 5)."""
    try:
        b = bars(sym)
        for i in range(len(b) - 1, max(len(b) - 1 - look, 51), -1):
            v = [x[5] for x in b[i - 50:i] if x[5]]
            if not b[i][5] or len(v) < 40: continue
            chg, rv = b[i][1] / b[i - 1][1] - 1, b[i][5] / (sum(v) / len(v))
            if chg <= -0.05 and rv >= 3: return (b[i][0], chg * 100, rv)
    except Exception:
        pass
    return None


# ── pattern #1 forward test (2026-09-29): falling channel -> base -> breakout ──────────
# thesis/patterns: no edge 2016-2026 (60% fail within 10 days, 67% reach the old high within
# a year). Arrington spots it on his own charts (SG, META), so CORE names get a WATCH card --
# never a BUY card -- and every one is logged to docs/pattern-watch.json for a live record.
WATCH_LOG = os.path.join(DOCS, "pattern-watch.json")


def channel_breakout(sym, recent=3):
    """Pattern #1 breakout in the last `recent` sessions, or None. Same rule as thesis/patterns/patterns.py."""
    b_ = bars(sym)
    d = [x[0] for x in b_]; c = [x[1] for x in b_]; h = [x[2] for x in b_]; l = [x[3] for x in b_]
    if len(b_) < 300: return None
    e10, e30 = ema(c, 10), ema(c, 30)
    for b in range(len(b_) - 1, len(b_) - 1 - recent, -1):
        p = max(range(b - 252, b - 60), key=lambda k: h[k])
        if h[p] < max(h[b - 252:b]) or b - 15 <= p + 20: continue
        t = min(range(p + 20, b - 15), key=lambda k: l[k])
        if l[t] > h[p] * 0.75 or min(l[t + 1:b]) < l[t]: continue
        piv = [k for k in range(p + 10, b - 10) if h[k] == max(h[k - 5:k + 6]) and h[k] < h[p]]
        if not piv: continue
        q = max(piv, key=lambda k: h[k]); slope = (h[q] - h[p]) / (q - p)
        if slope >= 0: continue
        base_hi = max(h[b - 25:b])
        if c[b] > base_hi and c[b] > h[p] + slope * (b - p) and e10[b] > e30[b] and c[b - 1] <= max(h[b - 26:b - 1]):
            return dict(sym=sym, date=d[b], close=c[b], base_high=base_hi, peak=h[p], peak_date=d[p], low=l[t],
                        e10=e10[-1], e30=e30[-1], e30_up=e30[-1] > e30[-11], above30=c[-1] > e30[-1])
    return None


def watch_patterns(d):
    """Scan CORE for pattern #1; append new ones to the live log."""
    log = json.load(open(WATCH_LOG)) if os.path.exists(WATCH_LOG) else []
    seen = {(x["sym"], x["date"]) for x in log}; hits = []
    for s in CORE:
        try:
            w = channel_breakout(s)
        except Exception:
            w = None
        if w:
            hits.append(w)
            if (w["sym"], w["date"]) not in seen:
                log.append({**w, "pattern": "channel-base-breakout", "logged": d["date"]})
    json.dump(log, open(WATCH_LOG, "w"), indent=1)
    return hits


# ── chart levels Arrington logs from his own charts (thesis/patterns/patterns.db, table levels) ──
LEVELS = os.path.join(DOCS, "levels.json")


def check_levels():
    """Price through a logged chart trigger -> one card, once. Price = the latest quote at run time."""
    if not os.path.exists(LEVELS): return []
    L = json.load(open(LEVELS)); hits = []
    for x in L:
        if x.get("fired"): continue
        if x.get("close") and datetime.datetime.now(ZoneInfo("America/New_York")).hour < 16: continue   # close-only: after the bell
        try:
            q = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{x['symbol']}?range=1d&interval=5m")["chart"]["result"][0]["meta"]
            p = q["regularMarketPrice"]
        except Exception:
            continue
        way = "up" if p >= x["up"] else "down" if p <= x["down"] else None
        if x.get("cross"):   # green +: the 10-day EMA closes above the 30-day (after the bell)
            c = [r[1] for r in bars(x["symbol"])]
            way = "up" if ema(c, 10)[-1] > ema(c, 30)[-1] else None
        if way:
            x["fired"] = dict(way=way, price=p, at=datetime.datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M"))
            hits.append({**x, "price": p, "way": way})
    json.dump(L, open(LEVELS, "w"), indent=1)
    return hits


def left(dte, today=None):
    """114d left is information; the last week is a warning; the last 3 days name the day."""
    if dte is None: return ""
    if dte <= 3:
        day = (today or datetime.date.today()) + datetime.timedelta(days=dte)
        return "<b>EXPIRES TODAY</b>" if dte <= 0 else f"<b>EXPIRES {day.strftime('%a').upper()}</b>"
    return f"<b>⚠ {dte}d left</b>" if dte <= 10 else f"{dte}d left"


def summary(d, open_, closed=(), parts=False, title="TRADE REPORT", closed_days=0, after_close=False, extra=()):   # extra: ready lines placed after the buys (the Saturday "existing opportunities" part)
    """BUY -> UPDATE -> CLOSED. One job per line, so the whole thing reads without
    doing any arithmetic: what it is, what to do, what it is worth."""
    cap = round(PLAN["balance"] * 0.07 / 50) * 50
    D = lambda x: f"${x:,.0f}"

    def when(iso):
        return datetime.date.fromisoformat(iso).strftime("%b %-d").upper()

    B = []
    for r in d["F"]:
        sym, px = r["sym"], r["px"]
        c = affordable(sym, px, budget=cap)
        B.append(f"<b>BUY {sym} ${px:,.2f}</b>" + (" · CORE" if sym in CORE else ""))
        bar = r.get("bar") or d.get("f_bar")   # 2026-12-03: every Setup F card names the finished close it was confirmed at, and why it is sent now
        if bar: B.append({"NEW": "NEW · ", "REQUALIFIED": f"RE-QUALIFIED (the last signal ended {when(r.get('ended') or bar)}) · "}.get(r.get("kind"), "")
                         + ("FULL S&P 500 LIST · " if r.get("list") == "sp500" else "") + f"CONFIRMED at the {when(bar)} close")
        sh = max(1, int(cap // px))
        shares = f"BUY {sh} SHARE{'S' if sh != 1 else ''} · {D(sh*px)}"
        if c:
            # price per share of one call, the number a broker shows
            n = max(c["n"], 1)
            B.append(f"{when(c['expiry'])} · {n} × ${c['strike']:g} CALL{'S' if n != 1 else ''}"
                     f" · ${c['cost'] / n / 100:,.2f}")
            # over the cap the setup still wants the call; the cap only reaches the stock
            B.append(f"OVER CAP → {shares}" if c["over"] else f"{D(c['cost'])} TOTAL")
        else:
            B.append(shares)
        B.append(f"TARGET ${r['tgt']:,.0f} · +{r['up']:.0f}%")
        B += streaks.card_lines((d.get("streaks") or {}).get(sym))
        B.append("EXIT: at the target the stop moves up to it · else sell after 1 year · calls: sell 30 days before expiry")
        p = panic_day(sym)
        if p: B.append(f"⚠ PANIC SELL {p[0][5:]}: {p[1]:.0f}% ON {p[2]:.1f}× VOLUME · <i>these usually keep lagging a month</i>")
        B.append("")

    W_ = []
    for x in d.get("levels", []):
        up = x["way"] == "up"
        W_ += [f"<b>📍 LEVEL {x['symbol']} ${x['price']:,.2f} · {'BROKE OUT' if up else 'BROKE DOWN'}</b>",
               f"{x['tf']} CHART NOTE: {x['pattern'].upper()}",
               ("10-DAY EMA CLOSED OVER THE 30 (green +)" if x.get("cross") else f"{'OVER' if up else 'UNDER'} ${x['up' if up else 'down']:,.2f}")
               + f" · TARGET ${x['target_up' if up else 'target_down']:,.2f}",
               f"<i>{'fails on a close back under $' + format(x['down'], ',.2f') if up else 'a chart level, not a tested setup'}</i>", ""]
    for x in d.get("forming", []):
        W_ += [f"<b>PRELIMINARY · NOT A SIGNAL · 🟡 F FORMING · {x['sym']} ${x['px']:,.2f}</b>" + (" · CORE" if x["sym"] in CORE else ""),   # sent only when alerts_config approaching is true
               f"{x['dd']:.0f}% UNDER ITS 1-YEAR HIGH · TARGET ${x['tgt']:,.2f} (+{x['up']:.0f}%)",
               f"10-DAY EMA {x['gap']:.1f}% UNDER THE 30 AND RISING · the green + would make it Setup F",
               "<i>get ready, not a buy · check it in #ask-ledger when it fires</i>", ""]
    for x in d.get("ihs", []):   # a full ticket: what, how many, what price, when too late, stop, dollars at risk
        q = x.get("qty", 0)
        sk = streaks.card_lines((d.get("streaks") or {}).get(x["sym"]))
        W_ += [f"<b>🔔 PATTERN #7 · BULLISH BREAKOUT · PAPER TEST</b>",
               f"<b>{x['sym']}</b> · Inverse head and shoulders · {x['tf']} · SHARES",
               f"Closed over ${x['neck']:,.2f} · confirmed {x['at'][5:10]} {x.get('asof', x['at'])} (bar close)"]
        if q < 1:
            W_ += [f"<b>PASS</b> · 1 share ${x['entry']:,.2f} is over the ${x.get('cap', 0):,.0f} cap", ""]; continue
        W_ += [f"ORDER · BUY {q} SHARE{'S' if q != 1 else ''} · LIMIT ${x['entry']:,.2f} · DON'T CHASE ABOVE ${x['chase']:,.2f}",
               f"INITIAL STOP ${x['stop']:,.2f} · RISK ${x['risk']:,.2f}/SHARE · ${q * x['risk']:,.0f} TOTAL",
               f"TRAIL ACTIVATES ${x['target']:,.2f} · then trail ${x['trail']:,.2f} under the highest {x['tf'].lower()} close",
               *sk,
               f"VALID UNTIL {x.get('valid', 'the next bar')} · " + '<a href="https://arringtonc.github.io/stockcharter-scan/#charts">chart</a>',
               "<i>paper test · not validated · not a buy card · place any order yourself</i>", ""]
    for x in d.get("ihs_gone", []):
        W_ += [f"<b>❌ PATTERN #7 INVALIDATED · {x['sym']} · {x['tf']}</b>",
               f"Closed ${x['close']:,.2f} at {x['when']}, under the stop ${x['stop']:,.2f}",
               f"<i>the paper alert from {x['at'][5:10]} is over</i>", ""]
    for w in d.get("watch", []):
        W_ += [f"<b>👀 SETUP G · WATCH {w['sym']} ${w['close']:,.2f}</b>" + (" · CORE" if w["sym"] in CORE else ""),
               f"CHANNEL BREAKOUT {w['date'][5:]} · OVER ${w['base_high']:,.2f}",
               f"OLD HIGH ${w['peak']:,.2f} · +{(w['peak'] / w['close'] - 1) * 100:.0f}%",
               (f"10 EMA ${w['e10']:,.2f} {'>' if w['e10'] > w['e30'] else '<'} 30 EMA ${w['e30']:,.2f}"
                f" · 30 {'rising' if w.get('e30_up') else 'flat/falling'}"
                f" · price {'above' if w.get('above30') else 'BELOW'} the 30") if w.get("e10") else "",
               "<i>WATCH, NOT AN ENTRY: a chart pattern with no tested edge yet · 40% hold, 67% reach the old high in a year</i>", ""]
    if d["vix_fires"]:
        c = pick_contract("QQQ", d["qqq"], days=30, budget=1000)
        if c:
            n = max(1, c["n"])
            B += [f"<b>BUY QQQ</b>", f"{when(c['expiry'])} · ${c['strike']:g} CALL",
                  f"BUY {n} CONTRACT{'S' if n != 1 else ''} · {D(c['cost'])}",
                  "HOLD 21 SESSIONS", ""]
    if d["vix"] >= 25:
        for r in d["S"]:
            B += [f"<b>SHORT {r['sym']}</b>", f"${r['px']:,.2f} · {r['below']:.1f}% UNDER 20-DAY LOW",
                  "UP TO 10 SESSIONS", ""]

    # every real position, where it started and where it is
    U = []
    for r in open_:
        if r["acct"] not in ("real", "paper-auto", "bot", "bot-leaps", "bot-tickets", "paper", "small", "big"): continue
        n = int(r.get("contracts") or 1)
        mult = 100 if r.get("kind") == "call" else 1
        a, b = float(r["entry"]) * mult * n, (r.get("now") or 0) * mult * n
        head = f"{r['symbol']} · {when(r['expiry'])} · ${float(r['strike']):g} CALL" if r.get("kind") == "call" \
               else f"{r['symbol']} · {n} SHARES"
        bot = " · 👤 ARRINGTON'S REAL ACCOUNT" if r["acct"] == "real" else " · 💡 PAPER IDEA" if r["acct"] in ("paper", "small", "big") else " · 🤖 PAPER"
        U += [f"<b>{'↑' if b >= a else '↓'} TRADE UPDATE</b>{bot}", head,
              f"{D(a)} → <b>{D(b)}</b>",
              f"{'+' if b >= a else '−'}{D(abs(b - a))} · {r['pl_pct']:+.0f}%"
              + (f" · {left(r['dte'])}" if r.get("dte") is not None else "")]
        if r.get("to_target") is not None and r["to_target"] <= 5:
            U.append(f"<b>NEAR TARGET ${float(r['target']):,.2f}</b> · {max(r['to_target'], 0):.0f}% away")
        U.append("")

    C = []
    # the trade log first (it knows the expiry), TAKEN only for anything the log lacks
    done = []
    since = (datetime.date.fromisoformat(d["date"]) - datetime.timedelta(days=closed_days)).isoformat()
    for r in closed:
        if r.get("acct") not in ("real", "paper-auto", "bot", "bot-leaps", "bot-tickets", "paper", "small", "big") or not (since <= (r.get("closed") or "") <= d["date"]): continue
        n = int(r.get("contracts") or 1); mult = 100 if r.get("kind") == "call" else 1
        a = float(r["entry"]) * mult * n
        done.append(dict(bot=r["acct"] != "real", sym=r["symbol"], contract=f"{when(r['expiry'])} · ${float(r['strike']):g} CALL" if r.get("kind") == "call" else f"{n} SHARES",
                         cost=a, pl=float(r["exit"]) * mult * n - a, pct=float(r["pl_pct"] or 0), closed=r["closed"]))
    seen = {t["sym"] for t in done}
    done += [t for t in d.get("taken", []) if since <= (t.get("closed") or "") <= d["date"] and t["sym"] not in seen]
    for t in done:
        C += [(f"<b>✓ CLOSED THIS WEEK · {when(t['closed'])}</b>" if closed_days else "<b>✓ TRADE CLOSED</b>") + (" · 🤖 PAPER" if t.get("bot") else " · 👤 ARRINGTON'S REAL ACCOUNT"), f"{t['sym']} · {t['contract'].upper()}".replace("  ", " "),
              f"{D(t['cost'])} → <b>{D(t['cost'] + t['pl'])}</b>",
              f"FINAL {'+' if t['pl'] >= 0 else '−'}{D(abs(t['pl']))} · {t['pct']:+.0f}%", ""]

    if parts:   # Discord splits the report by channel: new buys, movement, finished trades
        j = lambda X: "\n".join(X).strip()
        head = "<b>NEW TRADES · AFTER CLOSE · for tomorrow</b>" if after_close else "<b>NEW TRADES</b>"
        return dict(trades=j([head, ""] + B) if B else "", watch=j(["<b>WATCHLIST</b>", ""] + W_) if W_ else "",
                    updates=j(U), ledger=j(C))
    L = [f"<b>{title}</b>", ""] + C + B + list(extra) + W_ + U
    if not (C + B + U): L += ["NOTHING TO BUY TODAY", ""]
    while L and L[-1] == "": L.pop()

    intra = datetime.datetime.now(ZoneInfo("America/New_York")).hour < 16
    # direction earns one word: it flips the sign at 20-25 and is the whole of
    # Setup VIX at 25+ (thesis/vix-trend.md, 2026-09-22). Under 16 it changes nothing.
    v5 = d.get("vix5") or []
    dirn = ("" if len(v5) < 5 or abs(d["vix"] / v5[0] - 1) < 0.03
            else (" rising" if d["vix"] > v5[0] else " falling"))
    L += ["", '<a href="https://arringtonc.github.io/stockcharter-scan/">Ledger</a>'
          + f" · VIX {d['vix']:.1f} {d['regime'].lower()}{dirn}"
          + (" · intraday" if intra and not d["F"] else "")   # a Setup F card is always from a finished close (2026-12-02)
          + (f" · <b>{len(d['errors'])} failed</b>" if d["errors"] else "")]
    return "\n".join(L)


if __name__ == "__main__":
    if os.environ.get("LEDGER_FAKE_FAIL"): raise SystemExit("LEDGER_FAKE_FAIL: forced failure for the delivery test")
    os.makedirs(DOCS, exist_ok=True)
    d = scan()
    open_, closed = mark_trades()
    p2 = dict(F=[], D=[], C=[], S=[], blocked=[])
    for sym in PART2:
        try: check(sym, p2["F"], p2["D"], p2["C"], p2["S"], p2["blocked"])
        except Exception as e: d["errors"].append(f"{sym}: {str(e)[:40]}")
    # part 2 F fires join the BUY list; D/C/S stay watchlist-only exactly as in part 1
    d["F"] += p2["F"]; d["part2"] = p2
    d["market"] = market(d, open_)
    try: d["playbook"] = playbook()
    except Exception as e: d["errors"].append(f"playbook: {str(e)[:40]}")
    try: d["filings"] = company_filings([r["symbol"] for r in open_ if r.get("acct") == "real"] + [r["sym"] for r in d.get("F", [])])
    except Exception as e: d["filings"] = []; d["errors"].append(f"filings: {str(e)[:40]}")
    try: d["forming"] = new_forming(d)
    except Exception as e: d["forming"] = []; d["errors"].append(f"forming: {str(e)[:40]}")
    try: d["ihs"], d["ihs_gone"] = check_ihs()
    except Exception as e: d["ihs"] = []; d["ihs_gone"] = []; d["errors"].append(f"ihs: {str(e)[:40]}")
    try: d["levels"] = check_levels()
    except Exception as e: d["levels"] = []; d["errors"].append(f"levels: {str(e)[:40]}")
    try: d["watch"] = watch_patterns(d)
    except Exception as e: d["watch"] = []; d["errors"].append(f"watch: {str(e)[:40]}")
    try: d["bubble"] = bubble(d)
    except Exception as e:
        # FRED times out from GitHub's runners now and then: keep the last good reading
        # rather than blanking the section (seen 2026-09-29 01:05 UTC)
        try: d["bubble"] = json.load(open(os.path.join(DOCS, "data.json")))["bubble"]; print(f"  bubble: kept last reading ({str(e)[:40]})")
        except Exception: d["errors"].append(f"bubble: {str(e)[:40]}")
    try: d["trend"] = trend(d)
    except Exception as e: d["errors"].append(f"trend: {str(e)[:40]}")
    d["direction"] = direction()
    d["streaks"] = streak_rows(DIRECTION_SYMS + [r["sym"] for r in d.get("F", [])])
    try: d["sp500"] = sp500_changes()
    except Exception as e: d["sp500"] = []; d["errors"].append(f"sp500: {str(e)[:40]}")
    hist = json.load(open(HIST)) if os.path.exists(HIST) else []
    entry = dict(date=d["date"], vix=d["vix"], regime=d["regime"], vix_fires=d["vix_fires"],
                 F=[x["sym"] for x in d["F"]], D=[x["sym"] for x in d["D"]],
                 C=[x["sym"] for x in d["C"]], S=[x["sym"] for x in d["S"]])
    hist = [h for h in hist if h["date"] != d["date"]] + [entry]
    json.dump(hist, open(HIST, "w"), indent=1)
    fs = focus_syms(d, open_)
    d.update(open=open_, closed=closed, week=week(d, hist, closed, open_), setups=SETUPS,
             charts=chart_data(d, open_, hourly_for=fs), report=report(d, hist, open_, closed))
    json.dump(d, open(os.path.join(DOCS, "data.json"), "w"), indent=1, default=str)
    try: json.dump(focus_data(d, open_, hist, open_ + closed), open(os.path.join(DOCS, "focus.json"), "w"), separators=(",", ":"))
    except Exception as e: print("focus failed", str(e)[:80])
    try: spy_event(d)
    except Exception as e: print("spy event failed", str(e)[:80])
    try: n = signal_ledger(d, open_); print(f"  signal ledger: {n} candidates logged" if n else "  signal ledger: already logged today")
    except Exception as e: print(f"  signal ledger failed: {str(e)[:60]}")
    try: import opportunities as O; n = O.from_scan(d); print(f"  opportunities: {n} new plan rows")   # plan at alert time (trade-plan-design.md)
    except Exception as e: print("opportunities failed", str(e)[:80])
    print(f"{d['date']}  vix {d['vix']:.2f} {d['regime']}  F={len(d['F'])} D={len(d['D'])} C={len(d['C'])} "
          f"S={len(d['S'])}  open={len(open_)} closed={len(closed)}  errors={len(d['errors'])}"
          f"  charts={len(d['charts'])}")
    dispatch(d, open_, closed, datetime.datetime.now(ZoneInfo("America/Chicago")).weekday())
    try: import f_signals; n = f_signals.check_sms(); print(f"  setup F texts: {n} delivery answer(s) recorded") if n else None   # asks the text provider about earlier Setup F texts; nothing stored -> nothing asked
    except Exception as e: print(f"  sms delivery check failed: {str(e)[:60]}")
