"""One recording: three services, each with a recorder, a fault schedule and a load that changes hourly.

Run inside the tool container through `lab/nvr.sh record dev|test <hours>`, which answers broker requests
(load changes, CPU limits, clean checks) and saves the sysbench truth logs next to these files.
"""
import argparse
import json
import os
import random
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pymysql

from nvr import engines, faults_pg, record_pg
from nvr.faults import LOAD_SKIP, Injector, SqlActions
from nvr.record import Recorder, connect
from nvr.record_pg import PgRecorder
from nvr.schedule import HARMFUL, HARMLESS, Event, draw_events

SERVICES = (1, 2, 3)
TABLES = {"dev": 10, "test": 4, "test2": 6, "test3": 8, "test4": 6, "pg-dev": 20, "pg-test1": 20}  # PostgreSQL: the pgbench scale
LOAD_MIN, LOAD_MAX = 20, 70


def trial_events(kinds, start_s: float = 60, gap_s: float = 60, ramp_s: float = 20, hold_s: float = 20,
                 intensity: float = 1.0) -> list[Event]:
    out, t = [], start_s
    for kind in kinds:
        ev = Event(kind, t, ramp_s, hold_s, intensity)
        out.append(ev)
        t = ev.end_s + gap_s
    return out


def _write_meta(out: Path, meta: dict) -> None:
    tmp = out / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, indent=1))
    tmp.replace(out / "meta.json")


def _wait_until(when: float, stop: threading.Event) -> bool:
    while not stop.is_set():
        left = when - time.time()
        if left <= 0:
            return True
        stop.wait(min(1.0, left))
    return False


def record(set_name: str, hours: float, out: Path, seed: int, broker, recorder_conn: Callable,
           actions_for: Callable, events_for: Callable, period: float = 1.0, load_every_s: float = 3600,
           engine: engines.Engine = engines.MYSQL) -> dict:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    start = time.time()
    meta = {"engine": engine.name, "set": set_name, "seed": seed, "hours": hours, "started": start, "tables": TABLES[set_name],
            "loads": [], "events": {}, "finished": False}
    stop = threading.Event()
    threads = []
    pg = engine.name == engines.POSTGRESQL.name
    recorder_cls = PgRecorder if pg else Recorder
    host_of = (lambda n: f"atc-pgdb{n}") if pg else (lambda n: f"atc-db{n}")
    load_skip = faults_pg.LOAD_SKIP if pg else LOAD_SKIP

    def set_loads():
        for n in SERVICES:
            pct = rng.randint(LOAD_MIN, LOAD_MAX)
            broker("load", n, pct, timeout=120)
            meta["loads"].append({"t": time.time(), "svc": f"{engine.svc_prefix}{n}", "pct": pct})
        _write_meta(out, meta)

    set_loads()
    for n in SERVICES:
        svc = f"{engine.svc_prefix}{n}"
        rec = recorder_cls(recorder_conn(host_of(n)), svc)
        threads.append(threading.Thread(target=rec.run, args=(out / f"rec-{svc}.jsonl", stop, period), daemon=True))
        events = events_for(n, random.Random(seed * 10 + n))
        meta["events"][svc] = [e.__dict__ for e in events]
        inj = Injector(svc, n, actions_for(n), broker, out / f"inject-{svc}.jsonl", load_skip=load_skip)

        def drive(inj=inj, events=events):
            for ev in events:
                if not _wait_until(start + ev.start_s, stop):
                    return
                inj.run(ev, stop)
        threads.append(threading.Thread(target=drive, daemon=True))
    _write_meta(out, meta)
    for th in threads:
        th.start()
    end = start + hours * 3600.0
    next_load = start + load_every_s
    while time.time() < end:
        time.sleep(min(1.0, max(0.0, end - time.time())))
        if time.time() >= next_load and time.time() < end:
            set_loads()
            next_load += load_every_s
    stop.set()
    for th in threads:
        th.join(timeout=120)
    meta["finished"] = not any(th.is_alive() for th in threads)
    meta["ended"] = time.time()
    _write_meta(out, meta)
    return meta


def root_connect(host: str):
    return pymysql.connect(host=host, port=3306, user="root", password=os.environ["MYSQL_ROOT_PASS"],
                           cursorclass=pymysql.cursors.DictCursor, connect_timeout=2, autocommit=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="nvr.run")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("set", choices=sorted(TABLES))
    r.add_argument("--engine", choices=("mysql", "postgresql"), default="mysql")
    r.add_argument("hours", type=float)
    r.add_argument("--out", required=True)
    r.add_argument("--seed", type=int, default=None)
    r.add_argument("--trial", action="store_true", help="each fault kind once, 20 s ramp + 20 s hold")
    r.add_argument("--trial-intensity", type=float, default=1.0)
    a = ap.parse_args(argv)
    from spike.labenv import HostBroker
    broker = HostBroker()
    seed = a.seed if a.seed is not None else int(time.time())
    tables = TABLES[a.set]
    engine = engines.get(a.engine)
    if (a.engine == "postgresql") != a.set.startswith("pg-"):
        ap.error(f"set {a.set} does not belong to engine {a.engine}")
    kinds = engine.harmful + engine.harmless

    def events_for(n, rng):
        if a.trial:
            return trial_events(kinds, intensity=a.trial_intensity)
        return draw_events(rng, a.hours, kinds, harmful=engine.harmful, harmless=engine.harmless)

    if a.engine == "postgresql":
        recorder_conn = lambda host: (lambda: record_pg.connect(host))
        actions_for = lambda n: faults_pg.PgActions(f"atc-pgdb{n}", n, lambda n=n: faults_pg.app_connect(f"atc-pgdb{n}"), broker)
    else:
        recorder_conn = lambda host: (lambda: connect(host))
        actions_for = lambda n: SqlActions(f"atc-db{n}", n, lambda n=n: root_connect(f"atc-db{n}"), broker, tables)
    meta = record(a.set, a.hours, Path(a.out), seed, broker, recorder_conn=recorder_conn, actions_for=actions_for,
                  events_for=events_for, engine=engine)
    print(json.dumps({"out": a.out, "finished": meta["finished"], "seed": seed}))
    return 0 if meta["finished"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
