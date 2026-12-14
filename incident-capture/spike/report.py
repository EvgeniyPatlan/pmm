"""The spike report: one row per stage 1 criterion (spec section 11), built from what is in results/.

Rules: pass only when shown; inconclusive is never pass; a missing result is "not run"; any fail is an overall stop;
anything else asks the user. A retest scenario passes by the gate rule: one complete attempt with 3 passes. Earlier fails
and voided runs are always listed, never hidden. Standard library only (plus the spike's own parsers).
"""
import argparse
import json
import re
import sys
from pathlib import Path

from spike import overhead as O
from spike.scenarios import RETEST_RUNS, _event, _proves_pass, _unrecorded, mask_uuids
from spike.stats import MIN_PAIRS

ORDER = ["fail", "inconclusive", "not run", "pass"]          # the worse word wins
RESULTS = Path("/work/results")
CRITERIA = [
    ("C1", "No PMM scrape fails that would have succeeded without the agent, and `up` panels are unchanged"),
    ("C2", "All bursts end on time, including after each kill test"),
    ("C3", "95% interval of the median p99 change under 2% at 30% and 70% load, under 5% in the lock storm"),
    ("C4", "Burst vmagent under 64 MB (64 to 128 MB: limit raised and reported; above: stop)"),
    ("C5", "Bursts can start on a default install in at least half of attempts"),
]
OTHER_NOTES = {
    "db_time_estimate": "failed in the quick run (3 of 5 within 25%, 4 needed); decided by the user: use the spec section 7.7 "
                        "fallback (scrape duration and connections) and drop the metric. Not a criterion.",
    "memory": "original quick run failed at the 128 MiB guard; decided by the user: GOMAXPROCS=2 and a repeat as a new test (see C4).",
    "memory_pmm_outage": "as memory.",
}
C3_V1, C3_V2 = "overhead.json", "overhead-c3v2.json"
DECISIONS = {
    "C3": {"source": C3_V2, "accepts": "inconclusive",
           "text": "Accepted for stage 2 (user, 2026-12-09). At 30% load the tool shows no measurable p99 cost, but on this shared "
                   "laptop the 95% interval is wider than the 2% limit. At 70% and in the lock storm the tool-off runs were too "
                   "unsteady to judge, so their pairs are void. The 70% and lock-storm proof moves to a dedicated idle host in "
                   "stage 3. The tool's own cost per 10-minute run is in the overhead table below."},
}


def combine(words):
    words = list(words)
    return next((w for w in ORDER if w in words), "not run")


def _read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _quick(results):
    doc = _read_json(Path(results) / "quick.json") or {}
    return {s["name"]: s for s in doc.get("scenarios", [])}


def _voids(results):
    """{(attempt stamp, run number): file name} from results/void-host-suspend/ (and any other void-* directory)."""
    found = {}
    for path in sorted(Path(results).glob("void-*/retest-*-run*.md")):
        m = re.fullmatch(r"retest-(\w+?)-run(\d+)\.md", path.name)
        if m:
            found[(m.group(1), int(m.group(2)))] = path.name
    return found


def _logs(results):
    return {p.name: [_event(line) for line in p.read_text(errors="replace").splitlines()]
            for p in sorted(Path(results).glob("retest-*.jsonl"))}


def gate(results, name):
    """{"result", "notes", "peak_mib"} of one retest scenario by the gate rule."""
    voids, logs = _voids(results), _logs(results)
    fails, voided, unrecorded, proved, peaks, seen = [], [], [], [], [], False
    for log_name, events in logs.items():
        stamp = next((s for s, _ in voids if log_name.startswith(f"retest-{s}")), None)
        for e in events:
            if e.get("name") != name:
                continue
            seen = True
            run, is_void = e.get("run"), (stamp, e.get("run")) in voids
            if e.get("event") == "verdict" and e.get("result") == "fail":
                (voided if is_void else fails).append(f"{log_name} run {run}" + (f" (voided: {voids[(stamp, run)]})" if is_void else ""))
        unrecorded += [f"{log_name} run {r}" for r in _unrecorded(events, name)]
        if _proves_pass(events, name):
            proved.append(log_name)
            peaks += [e["entry"]["evidence"].get("peak_rss_mib") for e in events
                      if e.get("event") == "evidence" and e.get("name") == name and isinstance(e.get("entry"), dict)]
    peaks = [p for p in peaks if isinstance(p, (int, float))]
    if proved:
        word = "pass"
    elif fails:
        word = "fail"
    else:
        word = "inconclusive" if seen else "not run"
    return {"result": word, "proved_by": proved, "fails": fails, "voided": voided, "unrecorded": unrecorded,
            "peak_mib": max(peaks) if peaks else None}


def _gate_text(name, g):
    parts = [f"{name}: {g['result']}"]
    if g["proved_by"]:
        parts.append(f"complete attempt with {RETEST_RUNS} passes in {g['proved_by'][-1]}")
    if g["peak_mib"] is not None:
        parts.append(f"peak {g['peak_mib']} MiB")
    if g["fails"]:
        parts.append("earlier fail: " + ", ".join(g["fails"]))
    if g["voided"]:
        parts.append("voided, not counted as fail: " + ", ".join(g["voided"]))
    if g["unrecorded"]:
        parts.append("outcome unknown: " + ", ".join(g["unrecorded"]))
    return "; ".join(parts)


def _overhead_source(results):
    """Section 17: the C3 v2 runs replace round 1 once they exist; round 1 stays on disk and is named as void."""
    return C3_V2 if (Path(results) / C3_V2).exists() else C3_V1


def _overhead(results):
    doc = _read_json(Path(results) / _overhead_source(results)) or {"conditions": {}}
    return {c: O.evaluate(c, doc["conditions"].get(c, {}).get("runs", [])) for c in O.CONDITIONS}


def _decided(results, rows):
    """The user's decisions that apply: made on this source and for exactly this result; never for a fail."""
    source = _overhead_source(results)
    return {cid: d["text"] for cid, d in DECISIONS.items()
            if d["source"] == source and rows[cid][0] == d["accepts"] != "fail"}


def _pct(x):
    return "n/a" if x is None else f"{x * 100:+.2f}%"


def _c3_text(c, ev):
    if ev["result"] == "not run":
        return f"{c}: not run"
    interval = "" if ev["interval"] is None else f" [{_pct(ev['interval'][0])}, {_pct(ev['interval'][1])}]"
    need = f", needs at least {MIN_PAIRS}" if ev["pairs_measured"] < MIN_PAIRS else ""
    return (f"{c}: {ev['result']}, {ev['pairs_measured']} pairs{need}, median change {_pct(ev['change'])}{interval}, "
            f"limit {_pct(ev['limit'])[1:]}; {ev['reason']}")


def _rows(results):
    quick, oh = _quick(results), _overhead(results)
    kill, mem, outage = (gate(results, n) for n in ("kill_tests", "memory", "memory_pmm_outage"))
    for g, n in ((mem, "memory"), (outage, "memory_pmm_outage")):
        if g["result"] == "not run" and n in quick:           # no retest: the quick run stands, as it was
            g["result"] = quick[n]["result"]
    headroom = quick.get("headroom")
    ev = headroom["evidence"] if headroom else {}
    renamed = quick.get("renamed_series", {}).get("result", "not run")
    miss = {c: e["missed_result"] for c, e in oh.items()}
    rows = {
        "C1": (combine([renamed, *miss.values()]),
               f"up unchanged (renamed_series): {renamed}; extra missed scrapes: " +
               ", ".join(f"{c}: {oh[c].get('extra_missed_scrapes', 'not run')}" for c in oh) + "; extra failed scrapes (up=0): " +
               ", ".join(f"{c}: {oh[c].get('extra_down_scrapes', 'not run')}" for c in oh)),
        "C2": (combine([kill["result"], *[e["burst_result"] for e in oh.values()]]),
               _gate_text("kill_tests", kill) + "; bursts in overhead runs: " +
               ", ".join(f"{c}: {e['burst_result']}" for c, e in oh.items())),
        "C3": (combine(e["result"] for e in oh.values()), " | ".join(_c3_text(c, e) for c, e in oh.items())),
        "C4": (combine([mem["result"], outage["result"]]), _gate_text("memory", mem) + " | " + _gate_text("memory_pmm_outage", outage)),
        "C5": (headroom["result"] if headroom else "not run",
               f"{ev.get('allowed', '?')} of {ev.get('attempts', '?')} attempts allowed (needs half)" if headroom else "not run"),
    }
    return rows, quick, oh, {"kill_tests": kill, "memory": mem, "memory_pmm_outage": outage}


def _overall(rows, decided=None):
    decided = decided or {}
    words = [w for w, _ in rows.values()]
    if "fail" in words:
        return "STOP"
    if all(w == "pass" for w in words):
        return "GO"
    if all(w == "pass" or cid in decided for cid, (w, _) in rows.items()):
        return "GO, with the user's decisions above"
    return "ASK THE USER"


def _table(rows):
    lines = ["| ID | Criterion (spec section 11) | Result | Measured |", "|---|---|---|---|"]
    for cid, text in CRITERIA:
        word, numbers = rows[cid]
        lines.append(f"| {cid} | {text} | {word} | {numbers.replace('|', '/')} |")
    return lines


def _history(results, gates, quick, oh):
    lines = ["", "## What the table does not show on its face", ""]
    stale = (_read_json(Path(results) / "retest.json") or {}).get("worst")
    if stale:
        lines.append(f"- `retest.json` lists `worst` = {stale}: it keeps any fail forever. The gate rule used here is one complete "
                     f"attempt with {RETEST_RUNS} passes. Both are shown; neither file was edited.")
    for name, g in gates.items():
        for f in g["fails"]:
            lines.append(f"- {name}: fail recorded in {f}.")
        for v in g["voided"]:
            lines.append(f"- {name}: {v}. A voided run is not a fail and not a pass.")
        for u in g["unrecorded"]:
            lines.append(f"- {name}: no known outcome for {u}.")
    aside = sorted(p.name for d in Path(results).glob("aborted-*") if d.is_dir() for p in d.iterdir())
    if aside:
        lines.append("- Set aside as aborted launches, not counted: " + ", ".join(aside) + ".")
    if _overhead_source(results) == C3_V2 and (Path(results) / C3_V1).exists():
        lines.append(f"- `{C3_V1}` (round 1) is void for C3 (spec section 17): its load measured the host, not the tool. "
                     f"C3 is judged from `{C3_V2}`; the round-1 file stays on disk.")
    for c, e in oh.items():
        void, cut = e.get("pairs_void_unstable", []), e.get("pairs_interrupted", [])
        unhealthy = sorted(set(e.get("pairs_excluded", [])) - set(void) - set(cut))
        if void:
            lines.append(f"- overhead {c}: pairs {void} void, their tool-off run was not stable (section 17).")
        if cut:
            lines.append(f"- overhead {c}: pairs {cut} interrupted, a run's wall-clock window outgrew its plan (host sleep).")
        if unhealthy:
            lines.append(f"- overhead {c}: pairs {unhealthy} left out, PMM was not healthy when they began or cleanup failed.")
    return lines


def _other(quick, oh):
    lines = ["", "## Other measured results (not criteria)", "", "| Scenario | Result | Note |", "|---|---|---|"]
    for name in ("renamed_series", "late_timestamps", "lock_query_cost", "db_time_estimate", "memory", "memory_pmm_outage", "kill_tests"):
        if name in quick:
            lines.append(f"| {name} | {quick[name]['result']} | {OTHER_NOTES.get(name, 'quick run')} |")
    lines += ["", "## Overhead per condition", "", "| Condition | Pairs | Result | p99 off / on (ms) | Tool CPU s | PMM vmagent CPU s off / on | Own / estimated db s |",
              "|---|---|---|---|---|---|---|"]
    for c, e in oh.items():
        if e["result"] == "not run":
            lines.append(f"| {c} | 0 | not run | | | | |")
            continue
        cpu = e["pmm_vmagent_cpu_s_median"]
        lines.append(f"| {c} | {e['pairs_measured']} | {e['result']} | {e['median_p99_off_ms']:.1f} / {e['median_p99_on_ms']:.1f} | "
                     f"{e['tool_cpu_s_median']} | {cpu['off']} / {cpu['on']} | {e['own_db_s_median']} / {e['estimated_db_s_median']} |")
    return lines


def report(results_dir):
    results = Path(results_dir)
    rows, quick, oh, gates = _rows(results)
    decided = _decided(results, rows)
    decisions = ["", "## Decided by the user", "", *(f"- {cid}: {text}" for cid, text in decided.items())] if decided else []
    lines = ["# PMM capture safety spike: stage 1 report", "",
             "Measured in the lab (PMM 3.11.0, Percona Server 8.4.13, one server, shared laptop); numbers are indicative.",
             "A criterion passes only when shown. Inconclusive is never a pass, a missing result is `not run`, any fail is a stop.", "",
             *_table(rows), *_history(results, gates, quick, oh), *_other(quick, oh), *decisions, "", "## Overall", "",
             f"**{_overall(rows, decided)}**", ""]
    if rows["C5"][0] == "fail":
        lines.insert(-2, "Per the spec the user decides here whether to require a higher connection limit.")
    return mask_uuids("\n".join(lines))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m spike.report")
    parser.add_argument("--results", default=str(RESULTS))
    args = parser.parse_args(argv)
    text = report(Path(args.results))
    (Path(args.results) / "REPORT.md").write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
