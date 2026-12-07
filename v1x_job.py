#!/usr/bin/env python3
"""The 1.1x paper tracks' OWN job (2026-12-05, the owner: the experimental engine must be isolated so it cannot interfere with
Version 1 or the real-trade alerts, also across minute-job boundaries). systemd runs it apart from the trade manager:
cloud/ledger-v1x.service + .timer, once a minute at second 25, killed after 50 seconds, low priority, its own memory limit.

It does one thing: ledger_v1.v1x_pass(say). That pass reads Version 1's state file (never writes it) and writes only the tracks'
own state and records files. Nothing in the trade manager's minute job calls the tracks any more.
A pass that is still running holds a lock file in the job's own folder (~/.ledger-v1x): a second start sees it and leaves at once.
PAPER ONLY: no order. Its cards go to the bot channel through the trade manager's own sender, only when v1x_config.json says so.
Self-test: python3 v1x_job.py test"""
import fcntl, os, sys
LOCK = os.path.expanduser("~/.ledger-v1x/job.lock")


def run(say=None, now=None, budget=25.0):
    """One pass under the lock. -> "busy" (another pass holds the lock: nothing is done) or "done"."""
    os.makedirs(os.path.dirname(LOCK), exist_ok=True); f = open(LOCK, "w")
    try:
        try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError: return "busy"
        import ledger_v1 as V
        if say is None: import trade_manager; say = trade_manager.say     # the bot channel's sender; importing the trade manager runs nothing (checked 2026-12-05: definitions only)
        V.v1x_pass(say, now, budget); return "done"
    finally: f.close()                                                     # closing the file gives the lock back


def selftest():
    import tempfile, ledger_v1 as V
    global LOCK
    LOCK = os.path.join(tempfile.mkdtemp(), "own", "job.lock"); calls = []; real = V.v1x_pass
    V.v1x_pass = lambda say, now, budget: calls.append((say, now, budget))
    try:
        assert run(say="S", now="N") == "done" and calls == [("S", "N", 25.0)]                    # one pass, 25 seconds of budget
        held = open(LOCK, "w"); fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)                   # a pass that is still running
        assert run(say="S") == "busy" and len(calls) == 1                                          # the second start does nothing
        held.close(); assert run(say="S") == "done" and len(calls) == 2                            # the lock is free again
        V.v1x_pass = lambda *a: 1 / 0
        try: run(say="S"); raise SystemExit("the error was swallowed")
        except ZeroDivisionError: pass
        V.v1x_pass = lambda *a: calls.append(a); assert run(say="S") == "done"                     # a pass that crashed gave the lock back
    finally: V.v1x_pass = real
    print("v1x job ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]: selftest()
    else: run()
