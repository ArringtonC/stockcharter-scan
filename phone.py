#!/usr/bin/env python3
"""PHONE TEXTS for the few things that need action (the owner, 2026-12-05): a confirmed entry, an exit, a critical system
failure. Routine messages stay on Discord and Telegram. Standalone on purpose (like delivery.py): it must still work when
the scan file is what crashed. It changes no rule and decides nothing: callers say what happened, this file texts it.

  text(kind, msg)      kind = "entry" | "exit" | "critical". Writes one row to the outbox ~/.ledger-sms-outbox.jsonl and,
                       when alerts_config.json says sms.via = "direct", asks the text provider at once.
                       The same words on the same day text once. Returns a text id, True (queued) or False.
  phone.py relay       MAC SIDE (2026-12-05: the provider refuses requests from the server's country). Reads the server's
                       outbox over SSH (read-only) and sends each row once, from the Mac. A row older than its limit is not
                       sent: a late entry text does harm. Works only while the Mac is awake.
  phone.py status      MAC SIDE. Asks the provider if each sent text was DELIVERED and keeps the answer in ~/.ledger-phone/sent.json.
  phone.py test-send   ONE labelled test through every channel (Discord, Telegram, text). Real messages: run it only on the
                       owner's word. PHONE_TEST=1 adds the provider's test suffix to the key: the request is checked, no text
                       is sent and no credit is used.
  phone.py test        self-check, no network

Settings (alerts_config.json, "sms"): entry / exit / critical true or false (default true), via "direct" | "relay" (in code the
default is "direct"; the repo's settings file says "relay"). Keys TEXTBELT_KEY and SMS_TO come from the environment, never from the repo. The outbox holds no number and no key."""
import datetime as dt, hashlib, json, os, subprocess, sys, urllib.parse, urllib.request
H = os.path.dirname(os.path.abspath(__file__)); OUT = os.path.expanduser("~/.ledger-sms-outbox.jsonl")
KINDS = ("entry", "exit", "critical"); MAX_AGE_MIN = dict(entry=10, exit=10, critical=360)
BOX = "root@178.105.37.149"; SENT = os.path.expanduser("~/.ledger-phone/sent.json")


def cfg():
    c = dict(entry=True, exit=True, critical=True, via="direct")
    try:
        j = json.load(open(os.path.join(H, "alerts_config.json")))["sms"]
        for k in KINDS:
            if isinstance(j.get(k), bool): c[k] = j[k]
        if j.get("via") in ("direct", "relay"): c["via"] = j["via"]
    except Exception: pass
    return c


def provider(msg, post=None):
    """One request to the text provider. Returns (text id or True, None) or (False, the reason). Never raises."""
    key, to = os.environ.get("TEXTBELT_KEY"), os.environ.get("SMS_TO")
    if not (key and to): return False, "no key or number in the environment"
    if os.environ.get("PHONE_TEST"): key += "_test"
    try:
        post = post or (lambda body: json.loads(urllib.request.urlopen("https://textbelt.com/text", urllib.parse.urlencode(body).encode(), timeout=20).read()))
        r = post(dict(phone=to, message=msg[:450], key=key))
        if r.get("success"): print(f"text sent · {r.get('quotaRemaining')} left"); return r.get("textId") or True, None
        return False, str(r.get("error"))[:80]
    except Exception as e: return False, type(e).__name__          # the name only: an error text could carry the request


def text(kind, msg, now=None, post=None):
    """Never raises: a fault here must not stop a card, a paper trade or a failure report."""
    try:
        c = cfg(); now = now or dt.datetime.now(dt.timezone.utc)
        if kind not in KINDS or not c[kind]: return False
        rid = hashlib.sha1(f"{now:%F}|{kind}|{msg}".encode()).hexdigest()[:12]
        have = {json.loads(l)["id"] for l in open(OUT) if l.strip()} if os.path.exists(OUT) else set()
        if rid in have: return True                                   # the same words today: one text
        with open(OUT, "a") as f: f.write(json.dumps(dict(id=rid, at=now.isoformat(timespec="seconds"), kind=kind, text=msg[:450])) + "\n")
        if c["via"] != "direct": return True
        got, why = provider(msg, post)
        if why: print(f"text failed: {why}")
        return got
    except Exception as e: print(f"phone text failed: {type(e).__name__}"); return False


def relay(fetch=None, post=None, now=None, sent_file=None):
    """Mac side. Sends each outbox row once. Returns [(id, result)] for the rows it handled now."""
    sent_file = sent_file or SENT; now = now or dt.datetime.now(dt.timezone.utc); out = []
    fetch = fetch or (lambda: subprocess.run(["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", BOX, "tail -n 200 ~/.ledger-sms-outbox.jsonl 2>/dev/null"], capture_output=True, text=True, timeout=40).stdout)
    try: done = json.load(open(sent_file))
    except Exception: done = {}
    for l in fetch().splitlines():
        try: r = json.loads(l)
        except ValueError: continue
        if r["id"] in done: continue
        age = (now - dt.datetime.fromisoformat(r["at"])).total_seconds() / 60; tid = None
        if age > MAX_AGE_MIN.get(r["kind"], 10): res = f"not sent: {age:.0f} minutes old"
        else:
            got, why = provider(r["text"], post); res = f"failed: {why}" if why else "sent"
            if why and age < MAX_AGE_MIN.get(r["kind"], 10) - 1: out.append((r["id"], res + " (will try again)")); continue
            if isinstance(got, str): tid = got
        done[r["id"]] = dict(at=now.isoformat(timespec="seconds"), result=res, kind=r["kind"], queued=r["at"], **({"text_id": tid} if tid else {})); out.append((r["id"], res))
    if out:
        os.makedirs(os.path.dirname(sent_file), exist_ok=True)
        json.dump(dict(list(done.items())[-500:]), open(sent_file + ".tmp", "w"), indent=1); os.replace(sent_file + ".tmp", sent_file)
    return out


def status(fetch=None, sent_file=None):
    """Mac side. Asks the provider what became of each text it took (its status page for a text id; no key needed) and keeps the answer
    beside the row: DELIVERED, SENT, FAILED, UNKNOWN. A final answer is not asked again. Returns [(id, status)]."""
    sent_file = sent_file or SENT; out = []
    fetch = fetch or (lambda tid: json.loads(urllib.request.urlopen("https://textbelt.com/status/" + urllib.parse.quote(tid, safe=""), timeout=20).read()).get("status"))
    try: done = json.load(open(sent_file))
    except Exception: return out
    for rid, v in done.items():
        if not v.get("text_id") or v.get("status") in ("DELIVERED", "FAILED"): continue
        try: v["status"] = str(fetch(v["text_id"]))[:20]; v["status_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"); out.append((rid, v["status"]))
        except Exception as e: out.append((rid, f"status not read: {type(e).__name__}"))
    if out: json.dump(done, open(sent_file + ".tmp", "w"), indent=1); os.replace(sent_file + ".tmp", sent_file)
    return out


def test_send():
    """One labelled test per channel. Prints what each provider answered. Accepted is not received: the owner confirms."""
    code = hashlib.sha1(str(dt.datetime.now()).encode()).hexdigest()[:4].upper(); msg = f"LEDGER PHONE TEST {code}. Nothing to do. Reply to Claude with the code and where you saw it."
    res = {}
    tok, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT")
    try: urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", urllib.parse.urlencode(dict(chat_id=chat, text=msg + " (Telegram)")).encode(), timeout=20).read(); res["telegram"] = "accepted"
    except Exception as e: res["telegram"] = f"failed: {type(e).__name__}"
    url = os.environ.get("DISCORD_WEBHOOK_UPDATES") or os.environ.get("DISCORD_WEBHOOK")
    try: urllib.request.urlopen(urllib.request.Request(url, data=json.dumps(dict(content=msg + " (Discord)")).encode(), headers={"Content-Type": "application/json", "User-Agent": "Ledger phone test"}), timeout=20).read(); res["discord"] = "accepted"
    except Exception as e: res["discord"] = f"failed: {type(e).__name__}"
    res["text"] = {False: "not sent (kind switched off)", True: "queued for the Mac relay"}.get(text("critical", msg + " (text message)"), "accepted by the text provider")
    print(f"code {code} ·", res); return res


def selftest():
    import tempfile
    global OUT, H
    T = tempfile.mkdtemp(); OUT = os.path.join(T, "outbox.jsonl"); H = T; sf = os.path.join(T, "p", "sent.json")
    at = lambda hm: dt.datetime.fromisoformat(f"2026-12-07T{hm}:00+00:00")
    os.environ.update(TEXTBELT_KEY="k", SMS_TO="5550000000"); asked = []
    ok = lambda body: asked.append(body) or dict(success=True, textId="t1", quotaRemaining=40)
    no = lambda body: asked.append(body) or dict(success=False, error="North America region keys can only be used from North America")
    assert cfg() == dict(entry=True, exit=True, critical=True, via="direct")
    json.dump(dict(sms=dict(via="relay")), open(os.path.join(T, "alerts_config.json"), "w"))
    # relay: a row in the outbox, the provider is NOT asked from here; the same words on the same day -> one row
    assert text("entry", "ENTER AAPL", at("15:00"), ok) is True and text("entry", "ENTER AAPL", at("15:01"), ok) is True and asked == []
    assert text("routine", "report", at("15:00"), ok) is False and len(open(OUT).readlines()) == 1
    raw = open(OUT).read(); assert "5550000000" not in raw and '"k"' not in raw                       # no number, no key in the outbox
    # the Mac relay: sends once, never twice; a late entry is not sent; a late critical row still is; a refusal is tried again, then given up
    rows = lambda: open(OUT).read()
    assert [r for _, r in relay(rows, ok, at("15:02"), sf)] == ["sent"] and asked[-1]["message"] == "ENTER AAPL" and relay(rows, ok, at("15:03"), sf) == []
    text("exit", "EXIT AAPL", at("15:10"), ok); text("critical", "scan failed twice", at("15:10"), ok); n = len(asked)
    got = dict((r, i) for i, r in relay(rows, ok, at("16:00"), sf)); assert set(got) == {"not sent: 50 minutes old", "sent"} and len(asked) == n + 1 and asked[-1]["message"] == "scan failed twice"
    text("entry", "ENTER GOOG", at("17:00"), ok)
    assert [r for _, r in relay(rows, no, at("17:01"), sf)][0].endswith("(will try again)") and [r for _, r in relay(rows, no, at("17:09"), sf)][0].startswith("failed: North America")
    assert relay(rows, ok, at("17:10"), sf) == []
    # the provider's text id is kept, so the Mac can ask later what became of the text; a final answer is asked once
    kept = json.load(open(sf)); first = next(v for v in kept.values() if v["result"] == "sent"); assert first["text_id"] == "t1" and first["queued"].startswith("2026-12-07T15:00")
    assert set(s for _, s in status(lambda tid: "DELIVERED", sf)) == {"DELIVERED"} and status(lambda tid: 1 / 0, sf) == []
    # direct: asks the provider at once and returns its text id; a refusal returns False; a switched-off kind sends nothing; the test suffix
    json.dump(dict(sms=dict(via="direct", exit=False)), open(os.path.join(T, "alerts_config.json"), "w"))
    assert text("entry", "ENTER MSFT", at("18:00"), ok) == "t1" and text("entry", "ENTER NVDA", at("18:00"), no) is False and text("exit", "EXIT MSFT", at("18:00"), ok) is False
    os.environ["PHONE_TEST"] = "1"; provider("x", ok); assert asked[-1]["key"] == "k_test"; os.environ.pop("PHONE_TEST")
    for k in ("TEXTBELT_KEY", "SMS_TO"): os.environ.pop(k)
    assert provider("x", ok) == (False, "no key or number in the environment")
    OUT = os.path.join(T, "nodir", "x", "o.jsonl"); assert text("entry", "x", at("19:00"), ok) is False              # a fault never raises
    print("phone ok")


if __name__ == "__main__":
    a = sys.argv[1:2]
    if a == ["test"]: selftest()
    elif a == ["relay"]:
        for rid, res in relay(): print(f"{dt.datetime.now():%F %H:%M} {rid} {res}")
    elif a == ["status"]:
        for rid, res in status(): print(f"{dt.datetime.now():%F %H:%M} {rid} {res}")
    elif a == ["test-send"]: test_send()
