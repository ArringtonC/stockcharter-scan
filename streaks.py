"""Short-term direction (2026-12-02, the owner's ask): what the last finished sessions did, in arrows. Pure, no network.
INFORMATION ONLY. Tested 2016-2026 on the same names (research repo, thesis/streaks): after 2 or 3 same-way closes the next
session was no more likely to go the same way. No rule reads this.  python3 streaks.py = self-check."""
# shortcut: no link in a text, Textbelt refuses URLs until the key is verified (textbelt.com/whitelist); add the chart link back after that
LOOK = 20   # sessions for the "new high / new low close" flag: today's close vs the 20 closes before it


def streak_row(sym, dd, dc):
    """[sym, last3, streak, broke, mark, date] from finished daily closes `dc` (dates `dd`).
    last3 = +1/-1/0 for the last three sessions, oldest first (each close vs the close before it).
    streak = signed count of same-way closes in a row ending at the last close (0 = flat day).
    broke = signed length of the streak the last close ended, when that streak was 2+ sessions (else 0).
    mark = 'high' / 'low' when the last close is above / below every one of the LOOK closes before it."""
    d = [(b > a) - (b < a) for a, b in zip(dc, dc[1:])]

    def run(i):   # same-way closes in a row ending at d[i]
        n = 0
        while i - n >= 0 and d[i - n] == d[i] and d[i]: n += 1
        return n
    n = run(len(d) - 1); prev = run(len(d) - 2) * d[-2] if n <= 1 and len(d) > 1 and d[-2] != d[-1] else 0
    past = dc[-1 - LOOK:-1]; mark = "high" if dc[-1] > max(past) else "low" if dc[-1] < min(past) else ""
    return [sym, d[-3:], n * d[-1], prev if abs(prev) >= 2 else 0, mark if len(past) == LOOK else "", dd[-1]]


def arrows(last3):
    return "".join("🟢▲" if x > 0 else "🔴▼" if x < 0 else "⚪–" for x in last3)


def streak_line(r):
    """One report row: ticker, three arrows, the streak, a broken streak, a new 20-session high or low close."""
    sym, last3, k, broke, mark = r[:5]
    s = f"<b>{sym}</b> {arrows(last3)} · " + (f"{'UP' if k > 0 else 'DOWN'} {abs(k)} day{'s' * (abs(k) != 1)} in a row" if k else "FLAT")
    if broke: s += f" · ended a {abs(broke)}-day {'UP' if broke > 0 else 'DOWN'} streak"
    if mark: s += f" · <b>new {LOOK}-day {mark} close</b>"
    return s


NOTE = "<i>Information only. Tested 2016–2026: a streak did not make the next day more likely to go the same way.</i>"


def stock_lines(rows, skip=("QQQ", "SPY")):
    """The STOCK DIRECTION block: the count on top, one row per stock, A to Z."""
    st = sorted((r for r in rows if r[0] not in skip), key=lambda r: r[0])
    if not st: return []
    return [f"Last 3 sessions, oldest first · each close vs the close before · through {st[0][5][5:]}",
            f"{sum(r[2] > 0 for r in st)} of {len(st)} closed UP last session · {sum(r[2] < 0 for r in st)} closed DOWN"] + [streak_line(r) for r in st] + [NOTE]


def card_lines(r, bullish=True):
    """Two lines for a signal card: the row, and whether the signal points the same way as the last close."""
    if not r: return []
    way = "bullish" if bullish else "bearish"; same = (r[2] > 0) == bullish and r[2] != 0
    return ["SHORT-TERM DIRECTION · information only", streak_line(r),
            f"Signal is {way} · last close {'UP' if r[2] > 0 else 'DOWN' if r[2] < 0 else 'FLAT'}: {'WITH' if same else 'AGAINST'} the short-term direction"]


def sms_pattern(x, r=None):
    """Plain text under 300 characters for a phone alert on a pattern #7 break."""
    return (f"LEDGER PAPER TEST: {x['sym']} Pattern #7 bullish break, {x['tf']}. Closed over ${x['neck']:,.2f} at {x.get('asof', x['at'])}. "
            f"Limit ${x['entry']:,.2f}, stop ${x['stop']:,.2f}, valid until {x.get('valid', 'the next bar')}."
            + (f" Last 3 days {''.join('+' if v > 0 else '-' if v < 0 else '0' for v in r[1])}." if r else "") + " Not a buy card. Chart and full card in Discord.")


if __name__ == "__main__":
    c = [100.0] * 25 + [101, 102, 103]; r = streak_row("X", [f"2026-11-{i:02d}" for i in range(1, 29)], c)
    assert r[1:5] == [[1, 1, 1], 3, 0, "high"] and "🟢▲🟢▲🟢▲ · UP 3 days in a row · <b>new 20-day high close" in streak_line(r), r
    r = streak_row("X", list("x" * 29), c + [102.5]); assert r[1:5] == [[1, 1, -1], -1, 3, ""] and "DOWN 1 day in a row · ended a 3-day UP streak" in streak_line(r), r
    r = streak_row("X", list("x" * 30), c + [102.5, 102.5]); assert r[2] == 0 and r[3] == 0 and "FLAT" in streak_line(r)
    r = streak_row("X", list("x" * 30), c + [104, 90]); assert r[2:5] == [-1, 4, "low"], r                 # a 4-day run ended on a new low close
    r = streak_row("X", list("x" * 30), c + [102, 103]); assert r[2:4] == [1, 0], r                        # a 1-day dip is not a "streak" that broke
    assert streak_row("X", list("x" * 5), [1, 2, 3, 2, 1])[4] == ""                                        # too little history: no high/low flag
    up = streak_row("SPY", list("x" * 28), c); assert "WITH" in card_lines(up)[2] and "AGAINST" in card_lines(up, bullish=False)[2] and card_lines(None) == []
    L = stock_lines([up, ["NVDA", [-1, -1, 1], 1, -2, "", "2026-12-01"], ["AAPL", [1, 1, -1], -1, 0, "", "2026-12-01"]])
    assert L[1] == "1 of 2 closed UP last session · 1 closed DOWN" and L[2].startswith("<b>AAPL") and "ended a 2-day DOWN streak" in L[3] and stock_lines([up]) == []
    t = sms_pattern(dict(sym="SPY", tf="30-MIN", neck=731.89, at="x", asof="11:30 AM CT", entry=732.48, stop=695.47, valid="12:00 PM CT"), up); assert len(t) < 300 and "+++" in t, t
    print("streaks ok")
