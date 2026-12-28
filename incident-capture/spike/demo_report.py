"""Dashboard demo report: for each fault window in a `lab/lab.sh demo` log, what the agent recorded in PMM.

    lab/lab.sh demo-report [results/demo/demo-<stamp>.log]
    (= lab/lab.sh tool python -m spike.demo_report results/demo/demo-<stamp>.log)

Prints markdown and writes it next to the log as demo-<stamp>.md. Read-only: PMM metrics queries only.
"""
import argparse
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from spike import pmmq
from spike.common import PMM_LAG_S

SETTLE_S = 60                  # incidents that start at the very end of the demo still land in PMM
TOP_SIGNALS = 3
LINE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) (.*)$")
FAULT = re.compile(r"^fault (start|stop|failed) ([\w:]+)")


def engine_of(kind):
    """lab/demo.sh names PostgreSQL faults pg:<kind>; the others are MySQL faults."""
    return "postgresql" if kind.startswith("pg:") else "mysql"


def _ts(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def _clock(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%H:%M:%SZ")


def parse_log(text):
    """{start, end, windows: [{kind, start, end, failed}]}; a window left open ends at the log's last line."""
    stamps, windows, open_ = [], [], None
    for line in text.splitlines():
        m = LINE.match(line)
        if not m:
            continue
        t = _ts(m.group(1))
        stamps.append(t)
        f = FAULT.match(m.group(2))
        if not f:
            continue
        what, kind = f.groups()
        if what == "start":
            open_ = {"kind": kind, "start": t, "end": None, "failed": False}
            windows.append(open_)
        elif open_ is not None and open_["kind"] == kind:
            if what == "failed":
                open_["failed"] = True
            else:
                open_["end"], open_ = t, None
    if not windows:
        raise ValueError("no fault window in the log")
    for w in windows:
        if w["end"] is None:
            w["end"] = stamps[-1]
    return {"start": stamps[0], "end": stamps[-1], "windows": windows}


def _rows(query, expr, at):
    return [(r.get("metric", {}), float(r["value"][1])) for r in query(expr, at) if "value" in r]


def incidents(query, doc, now):
    """Incidents that started between the demo's start and its end (plus SETTLE_S), oldest first; end None = still open."""
    at = min(now, doc["end"] + SETTLE_S)
    rng = f"[{int(at - doc['start']) + 1}s]"
    starts = _rows(query, f"max by (id) (max_over_time(atc_incident_start_timestamp_seconds{rng}))", at)
    ends = {m.get("id"): v for m, v in
            _rows(query, f"max by (id) (max_over_time(atc_incident_end_timestamp_seconds{rng}))", at)}
    info = {}
    for m, _v in _rows(query, f"max by (id, type, cause, confidence, engine) (max_over_time(atc_incident_info{rng}))", at):
        info.setdefault(m.get("id"), m)
    out = []
    for m, start in starts:
        if doc["start"] <= start <= at:
            labels = info.get(m.get("id"), {})
            out.append({"id": m.get("id"), "start": start, "end": ends.get(m.get("id")), "type": labels.get("type"),
                        "cause": labels.get("cause"), "confidence": labels.get("confidence"),
                        "engine": labels.get("engine")})
    return sorted(out, key=lambda i: i["start"])


def window_facts(query, w, now):
    """Burst (1, 0, or None when nothing landed), active guards, max blocked sessions and the top signal ratios of
    the services of the fault's engine."""
    at = min(now, w["end"] + PMM_LAG_S)
    rng = f'{{engine="{engine_of(w["kind"])}"}}[{max(1, int(at - w["start"]))}s]'
    burst = _rows(query, f"max(max_over_time(atc_burst_active{rng}))", at)
    guards = _rows(query, f"max by (guard) (max_over_time(atc_guard_active{rng}))", at)
    blocked = _rows(query, f"max(max_over_time(atc_blocked_sessions{rng}))", at)
    signals = _rows(query, f"max by (signal) (max_over_time(atc_signal_value{rng}))", at)
    top = sorted(((m.get("signal"), v) for m, v in signals), key=lambda s: -s[1])[:TOP_SIGNALS]
    return {"burst": (1 if burst[0][1] >= 1 else 0) if burst else None,
            "guards": sorted(m.get("guard") for m, v in guards if v >= 1),
            "blocked": blocked[0][1] if blocked else None,
            "signals": top}


def in_window(i, w):
    """Started inside the window, or opened earlier and still open when the fault started (an unknown incident
    the fault's signals later typed), on a service of the fault's engine."""
    if i.get("engine") and i["engine"] != engine_of(w["kind"]):
        return False
    if w["start"] <= i["start"] <= w["end"]:
        return True
    return i["start"] < w["start"] and (i["end"] is None or i["end"] >= w["start"])


def judge(found, facts, failed):
    if failed:
        return "fault did not start"
    if found:
        return "captured"
    return {1: "burst, no incident", 0: "nothing recorded"}.get(facts["burst"], "no agent data in PMM")


def _incident(i, since=None):
    after = ""
    if since is not None:
        d = i["start"] - since
        after = f" (+{d:g} s)" if d >= 0 else f" (open {-d:g} s before the fault)"
    return f"`{i['id']}` {i['type']} / {i['cause']} / {i['confidence']}, start {_clock(i['start'])}{after}"


def _window(w, found, facts):
    burst = {1: "yes", 0: "no"}.get(facts["burst"], "no data")
    blocked = "no data" if facts["blocked"] is None else f"{facts['blocked']:g}"
    signals = ", ".join(f"{name} {v:g}" for name, v in facts["signals"]) or "no data"
    lines = [f"## {w['kind']}: {_clock(w['start'])} to {_clock(w['end'])}", "",
             f"- verdict: **{judge(found, facts, w['failed'])}**"]
    lines += ([f"- incidents: {_incident(i, w['start'])}" for i in found] or ["- incidents: none"])
    lines += [f"- burst active: {burst}", f"- guards active: {', '.join(facts['guards']) or 'none'}",
              f"- max blocked sessions: {blocked}", f"- top signals (ratio to normal): {signals}", ""]
    return lines


def report(text, query, now, name):
    doc = parse_log(text)
    every = incidents(query, doc, now)
    lines = [f"# Demo report: {name}", "",
             f"Demo {datetime.fromtimestamp(doc['start'], timezone.utc):%Y-%m-%d %H:%M:%SZ} to {_clock(doc['end'])}; "
             f"faults: {', '.join(w['kind'] for w in doc['windows'])}.", ""]
    inside = set()
    for w in doc["windows"]:
        found = [i for i in every if in_window(i, w)]
        inside.update(i["id"] for i in found)
        lines += _window(w, found, window_facts(query, w, now))
    lines += ["## Unexpected incidents", "", "Incidents that started outside every fault window.", ""]
    lines += [f"- {_incident(i)}" for i in every if i["id"] not in inside] or ["none"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m spike.demo_report")
    p.add_argument("log", help="results/demo/demo-<stamp>.log")
    a = p.parse_args(argv)
    log = Path(a.log)
    try:
        text = report(log.read_text(), pmmq.query, time.time(), log.name)
    except (OSError, ValueError, pmmq.PmmError) as exc:
        sys.exit(f"demo report: {exc}")
    log.with_suffix(".md").write_text(text)
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
