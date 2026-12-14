"""Helper processes: the burst controller (own process, killed by the kill tests) and the fault sessions."""
import json
import os
import signal
import sys
import time

from spike.common import BURST_KIND
from spike.labenv import Env


def controller(args):
    """Own process: one burst, ticking once a second, writing events to --state. Killed by the kill tests."""
    env = Env()
    state = open(args.state, "a", buffering=1)

    def say(**event):
        state.write(json.dumps(event) + "\n")
        state.flush()

    tool = None
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__("flag", True))
    try:
        tool = env.new_tool(args.data_dir, args.port)
        tool.begin(BURST_KIND, args.seconds)
        say(event="begin", wall=time.time(), vmagent_pid=tool.pid)
        deadline = time.time() + args.seconds + 300
        ended, lowest = False, None
        while not stop["flag"] and time.time() < deadline:
            start = time.time()
            reason = tool.tick()
            if tool.min_free != lowest:
                lowest = tool.min_free
                say(event="free", min=lowest)
            if reason and not ended:
                ended = True
                say(event="end", wall=time.time(), reason=reason)
            time.sleep(max(0.05, 1 - (time.time() - start)))
        tool.close()
        say(event="closed", wall=time.time())
    except BaseException as exc:                           # noqa: BLE001 - reported to the parent
        say(event="error", wall=time.time(), error=f"{type(exc).__name__}: {exc}")
        if tool is not None:
            try:
                tool.close()
            except Exception:                              # noqa: BLE001
                pass
        raise


PLAN_TABLES = 10
PLAN_RETRY_S = 1


def plan_statement(i):
    """The i-th scan of the `plan` fault: a full scan (pad has no index) of sbtest1..sbtest10 in turn."""
    return f"SELECT COUNT(*) FROM sbtest.sbtest{i % PLAN_TABLES + 1} WHERE pad LIKE '%zz9%'"


def plan_loop(connect, first, stop, conn=None):
    """One `plan` session: scans until `stop` is set; a failed scan (killed session) reconnects after a pause."""
    i = first
    while not stop.is_set():
        try:
            if conn is None:
                conn = connect()
            with conn.cursor() as cur:
                cur.execute(plan_statement(i))
                cur.fetchone()
            conn.commit()                                  # ends the read view, so purge is not held back
            i += 1
        except Exception as exc:                           # noqa: BLE001 - the session goes on with a new connection
            print(f"plan session: {type(exc).__name__}; reconnecting", flush=True)
            conn = None
            stop.wait(PLAN_RETRY_S)


def fault_sessions(kind, count):
    """Runs in its own container: `lock` keeps `count` sessions waiting on one row, `conn` keeps `count` idle,
    `plan` keeps `count` sessions running unindexed full scans."""
    import threading

    import pymysql
    password = os.environ["MYSQL_SBTEST_PASS"]

    def connect():
        return pymysql.connect(host="127.0.0.1", port=3306, user="sbtest", password=password, database="sbtest",
                               autocommit=False, connect_timeout=5)

    probe = connect()
    with probe.cursor() as cur:
        cur.execute("SHOW VARIABLES LIKE 'max_connections'")
        max_conn = int(cur.fetchone()[1])
        cur.execute("SHOW GLOBAL STATUS LIKE 'Threads_connected'")
        used = int(cur.fetchone()[1])
    spare = max_conn - used - 20
    n = max(0, min(count, spare))
    print(f"max_connections={max_conn} in_use={used} requested={count} using={n}", flush=True)
    if n == 0:
        sys.exit("no safe number of sessions")
    conns = []
    stop = threading.Event()
    if kind == "conn":
        for _ in range(n):
            conns.append(connect())
    elif kind == "plan":
        sessions = [connect() for _ in range(n)]           # opened here, so the count printed is what runs
        for j, conn in enumerate(sessions):
            threading.Thread(target=plan_loop, args=(connect, j, stop, conn), daemon=True).start()
    else:
        with probe.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS sbtest.atc_lock (id INT PRIMARY KEY, v INT)")
            cur.execute("REPLACE INTO sbtest.atc_lock VALUES (1, 0)")
        probe.commit()
        holder = connect()
        with holder.cursor() as cur:
            cur.execute("SET SESSION innodb_lock_wait_timeout = 600")
            cur.execute("START TRANSACTION")
            cur.execute("SELECT v FROM sbtest.atc_lock WHERE id = 1 FOR UPDATE")
        conns.append(holder)

        def waiter():
            conn = connect()
            conns.append(conn)
            try:
                with conn.cursor() as cur:
                    cur.execute("SET SESSION innodb_lock_wait_timeout = 600")
                    cur.execute("START TRANSACTION")
                    cur.execute("SELECT v FROM sbtest.atc_lock WHERE id = 1 FOR UPDATE")
            except Exception:                              # noqa: BLE001 - killed sessions end here
                pass

        for _ in range(n - 1):
            threading.Thread(target=waiter, daemon=True).start()
    print("ready", flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        while True:
            time.sleep(1)
    finally:
        stop.set()
