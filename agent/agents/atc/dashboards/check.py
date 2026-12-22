"""Checks the Incident Capture dashboards: datasource only through the variable, PMM's variables, and metrics
from the spec 7.9 set and the incident evidence series, burst series (atc_burst_*) or PMM's baseline thread gauges.
Also checks panel data: a time panel needs range queries and a fallback for series that exist only while something
is on, and a table names its value columns.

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
    "atc_policy_starts_total",
    "mysql_global_status_threads_running", "mysql_global_status_threads_connected",
}
BURST_PREFIX = "atc_burst_"
TIME_PANELS = {"timeseries", "state-timeline", "status-history"}
# Exported only while something is on: a quiet time range gives an empty frame, which a state timeline shows as
# "Data does not have a time field". A time panel reading one needs an `or ... vector(0)` fallback.
SPARSE = {"atc_guard_active", "atc_incident_active"}
VARIABLES = ("datasource", "environment", "cluster", "node_name", "engine", "service_name")
# atc_* series without an engine label: the burst copy of PMM's thread gauge keeps the exporter's labels only.
NO_ENGINE_LABEL = {"atc_burst_mysql_global_status_threads_running"}
# Variables whose queries only list label values and cannot filter on the engine they offer.
ENGINE_FREE_VARIABLES = {"datasource", "environment", "cluster", "node_name", "engine"}
ENGINE_FILTER = 'engine=~"$engine"'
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


def engine_problems(where, expr):
    out = []
    for name, _, labels in re.findall(r"\b(atc_[A-Za-z0-9_:]*)(\s*\{([^}]*)\})?", expr):
        if name not in NO_ENGINE_LABEL and ENGINE_FILTER not in labels.replace(" ", ""):
            out.append(f"{where} selects {name} without {ENGINE_FILTER}")
    return out


def _datasources(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "datasource":
                yield value
            yield from _datasources(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _datasources(value)


def _time_panel_problems(p):
    targets = p.get("targets", [])
    out = []
    if targets and all(t.get("instant") and not t.get("range") for t in targets):
        out.append(f"panel '{p.get('title')}' is a {p['type']} fed only by instant queries: its data has no time field")
    exprs = [t.get("expr", "") for t in targets]
    for m in sorted(SPARSE & set().union(*map(metrics, exprs))):
        if not any("vector(" in e for e in exprs):
            out.append(f"panel '{p.get('title')}' reads {m}, which exists only while on, without an "
                       "'or ... vector(0)' fallback: a quiet range has no time field")
    return out


def _table_problems(p):
    targets = [t for t in p.get("targets", []) if t.get("format") == "table"]
    if not targets:
        return []
    # Grafana names the value column "Value" for one query and "Value #<refId>" for several.
    columns = ["Value"] if len(targets) == 1 else [f"Value #{t.get('refId')}" for t in targets]
    named = set()
    for tr in p.get("transformations", []):
        if tr.get("id") == "organize":
            opts = tr.get("options", {})
            named |= set(opts.get("renameByName", {})) | {k for k, v in opts.get("excludeByName", {}).items() if v}
    return [f"panel '{p.get('title')}' shows a column '{c}': rename or exclude it in an organize transformation"
            for c in columns if c not in named]


def problems(dash):
    out = []
    names = [v.get("name") for v in dash.get("templating", {}).get("list", [])]
    out += [f"variable {v} is missing" for v in VARIABLES if v not in names]
    for ds in _datasources({k: v for k, v in dash.items() if k != "templating"}):
        ref = ds.get("uid") if isinstance(ds, dict) else ds
        if ref not in DATASOURCE_REFS:
            out.append(f"datasource {ref} is not the datasource variable")
    for v in dash.get("templating", {}).get("list", []):
        if v.get("name") not in ENGINE_FREE_VARIABLES:
            out += engine_problems(f"variable {v.get('name')}", v.get("definition", ""))
    for p in panels(dash):
        for t in p.get("targets", []):
            out += engine_problems(f"panel '{p.get('title')}'", t.get("expr", ""))
            for m in sorted(metrics(t.get("expr", ""))):
                if m not in ALLOWED and not m.startswith(BURST_PREFIX):
                    out.append(f"panel '{p.get('title')}' uses {m}, which is not an Incident Capture metric")
        if p.get("type") in TIME_PANELS:
            out += _time_panel_problems(p)
        if p.get("type") == "table":
            out += _table_problems(p)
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
