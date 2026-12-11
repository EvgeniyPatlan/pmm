"""Checks the Incident Capture dashboards: datasource only through the variable, PMM's variables, and metrics
from the spec 7.9 set and the incident evidence series, burst series (atc_burst_*) or PMM's baseline thread gauges.

python3 check.py [file...]   exits 1 and lists the problems.
"""
import json
import pathlib
import re
import sys

ALLOWED = {
    "atc_mode", "atc_risk", "atc_signal_value", "atc_signal_threshold", "atc_policy_action", "atc_burst_active",
    "atc_bursts_total", "atc_guard_active", "atc_incident_active", "atc_incident_info",
    "atc_incident_start_timestamp_seconds", "atc_incident_end_timestamp_seconds", "atc_blocked_sessions",
    "atc_digest_wait_seconds_total", "atc_latency_seconds", "atc_sampler_seconds_total", "atc_connections",
    "atc_scrape_duration_seconds", "atc_model_info", "atc_incident_query_seconds", "atc_incident_signal_value",
    "mysql_global_status_threads_running", "mysql_global_status_threads_connected",
}
BURST_PREFIX = "atc_burst_"
VARIABLES = ("datasource", "environment", "cluster", "node_name", "service_name")
DATASOURCE_REFS = {"$datasource", "${datasource}"}
PROMQL_WORDS = {
    "sum", "min", "max", "avg", "count", "topk", "bottomk", "quantile", "stddev", "stdvar", "group", "count_values",
    "by", "without", "on", "ignoring", "group_left", "group_right", "bool", "and", "or", "unless", "offset",
    "rate", "irate", "increase", "delta", "idelta", "deriv", "changes", "resets", "abs", "ceil", "floor", "round",
    "clamp", "clamp_min", "clamp_max", "time", "timestamp", "vector", "scalar", "sort", "sort_desc", "absent",
    "label_replace", "label_join", "histogram_quantile", "max_over_time", "min_over_time", "avg_over_time",
    "sum_over_time", "count_over_time", "last_over_time", "present_over_time", "quantile_over_time", "inf", "nan",
}


def panels(dash):
    stack = list(dash.get("panels", []))
    while stack:
        p = stack.pop(0)
        yield p
        stack.extend(p.get("panels", []))


def metrics(expr):
    text = re.sub(r'"(?:[^"\\]|\\.)*"', "", expr)
    text = re.sub(r"\{[^}]*\}", " ", text)
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", " ", text)
    names = set(re.findall(r"[A-Za-z_:][A-Za-z0-9_:]*", text))
    return {n for n in names if n.lower() not in PROMQL_WORDS and not n.startswith("$")}


def _datasources(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "datasource":
                yield value
            yield from _datasources(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _datasources(value)


def problems(dash):
    out = []
    names = [v.get("name") for v in dash.get("templating", {}).get("list", [])]
    out += [f"variable {v} is missing" for v in VARIABLES if v not in names]
    for ds in _datasources({k: v for k, v in dash.items() if k != "templating"}):
        ref = ds.get("uid") if isinstance(ds, dict) else ds
        if ref not in DATASOURCE_REFS:
            out.append(f"datasource {ref} is not the datasource variable")
    for p in panels(dash):
        for t in p.get("targets", []):
            for m in sorted(metrics(t.get("expr", ""))):
                if m not in ALLOWED and not m.startswith(BURST_PREFIX):
                    out.append(f"panel '{p.get('title')}' uses {m}, which is not an Incident Capture metric")
    return out


def main(argv):
    files = argv or sorted(str(p) for p in pathlib.Path(__file__).parent.glob("*.json"))
    bad = 0
    for f in files:
        for problem in problems(json.loads(pathlib.Path(f).read_text())):
            print(f"{f}: {problem}")
            bad += 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
