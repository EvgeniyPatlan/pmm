"""Writes the Incident Capture dashboards; edit here, then run python3 build.py and python3 check.py."""
import json
import pathlib
import re

SEL = 'environment=~"$environment", cluster=~"$cluster", node_name=~"$node_name", service_name=~"$service_name", engine=~"$engine"'
DS = {"type": "prometheus", "uid": "${datasource}"}
QAN = "/graph/d/pmm-qan/pmm-query-analytics?var-service_name=${service_name}&${__url_time_range}"
# PMM's perfschema agent sends the statement digest as the QAN query id, so a digest opens its own QAN details.
QAN_DIGEST = ("/graph/d/pmm-qan/pmm-query-analytics?group_by=queryid&filter_by=${__value.raw}&var-service_type=mysql"
              '&var-service_name=${__data.fields["service_name"]}&query_selected=true&details_tab=details&${__url_time_range}')
INCIDENT = '$incident'
# Names from agent/agents/atc/guard and scrape.Kind. atc_guard_active and atc_incident_active exist only while
# something is on, so a quiet range gave an empty frame and a state timeline said "Data does not have a time field".
GUARDS = ("length", "cooldown", "rate", "host", "connections", "backoff", "memory", "cpu", "fault", "services")
FAULT_GUARDS = ("backoff", "memory", "cpu", "fault", "connections")
POLICIES = ("rules", "classifier", "assist")
INCIDENT_TYPES = ("locks", "connections", "disk", "query plan", "replication", "memory", "unknown")
ON_OFF = {"defaults": {"mappings": [{"type": "value", "options": {"0": {"text": "off", "color": "transparent"},
                                                                  "1": {"text": "on", "color": "red"}}}]},
          "overrides": []}


def var(name, label, source="atc_mode"):
    query = f"label_values({source}, {name})"
    return {"name": name, "label": label, "type": "query", "datasource": DS, "refresh": 2, "includeAll": True,
            "multi": True, "allValue": ".*", "current": {"text": "All", "value": "$__all"},
            "query": {"query": query, "refId": name}, "definition": query, "sort": 1}


TEMPLATING = {"list": [
    {"name": "datasource", "label": "Metrics", "type": "datasource", "query": "prometheus", "current": {}},
    var("environment", "Environment"), var("cluster", "Cluster"), var("node_name", "Node"),
    var("engine", "Engine"), var("service_name", "Service", 'atc_mode{engine=~"$engine"}'),
]}
INCIDENT_VAR = {"name": "incident", "label": "Incident", "type": "query", "datasource": DS, "refresh": 2, "includeAll": False,
                "multi": False, "current": {}, "sort": 2,
                "query": {"query": f"label_values(atc_incident_info{{{SEL}}}, id)", "refId": "incident"},
                "definition": f"label_values(atc_incident_info{{{SEL}}}, id)"}


class Layout:
    def __init__(self):
        self.y, self.x, self.row_h, self.next_id = 0, 0, 0, 1

    def place(self, w, h):
        if self.x + w > 24:
            self.y, self.x, self.row_h = self.y + self.row_h, 0, 0
        pos = {"x": self.x, "y": self.y, "w": w, "h": h}
        self.x, self.row_h = self.x + w, max(self.row_h, h)
        self.next_id += 1
        return pos, self.next_id - 1


def target(expr, legend="", ref="A", instant=False, fmt="time_series"):
    t = {"datasource": DS, "expr": expr, "legendFormat": legend, "refId": ref, "format": fmt}
    if instant:
        t.update(instant=True, range=False)
    return t


def panel(layout, kind, title, targets, w=12, h=8, description="", **extra):
    pos, pid = layout.place(w, h)
    p = {"id": pid, "type": kind, "title": title, "description": description, "gridPos": pos, "datasource": DS,
         "targets": targets}
    p.update(extra)
    return p


def text(layout, title, content, w=24, h=6):
    pos, pid = layout.place(w, h)
    return {"id": pid, "type": "text", "title": title, "gridPos": pos, "options": {"mode": "markdown", "content": content}}


def dashboard(uid, title, description, build, extra_vars=()):
    layout = Layout()
    return {"uid": uid, "title": title, "description": description, "tags": ["incident-capture"], "editable": True,
            "schemaVersion": 39, "time": {"from": "now-6h", "to": "now"}, "refresh": "30s", "timezone": "browser",
            "templating": {"list": TEMPLATING["list"] + list(extra_vars)}, "links": [], "panels": build(layout)}


def states(metric, label, values, only=False):
    """One series per value: the metric where it exists, 0 elsewhere, so every range has a time field.
    only keeps just these values; otherwise a value the dashboard does not know still shows."""
    sel = f'{label}=~"{"|".join(values)}", {SEL}' if only else SEL
    on = f'max by ({label}) ({metric}{{{sel}}})'
    off = " or ".join(f'label_replace(vector(0), "{label}", "{v}", "", "")' for v in values)
    return f"{on} or {off}"


def statements(l, title, role, value, description, w, h):
    expr = (f'max by (service_name, digest, text) (last_over_time(atc_incident_query_seconds'
            f'{{role="{role}", id="{INCIDENT}", {SEL}}}[$__range]))')
    return panel(l, "table", title, [target(expr, ref="A", instant=True, fmt="table")], w=w, h=h, description=description,
                 transformations=[{"id": "organize", "options": {"excludeByName": {"Time": True},
                                                                 "indexByName": {"digest": 0, "text": 1, "Value": 2, "service_name": 3},
                                                                 "renameByName": {"Value": value}}},
                                  {"id": "sortBy", "options": {"sort": [{"field": value, "desc": True}]}}],
                 fieldConfig={"defaults": {}, "overrides": [
                     {"matcher": {"id": "byName", "options": "digest"}, "properties": [
                         {"id": "links", "value": [{"title": "Open in Query Analytics", "url": QAN_DIGEST}]},
                         {"id": "custom.width", "value": 150}]},
                     {"matcher": {"id": "byName", "options": "text"}, "properties": [{"id": "custom.inspect", "value": True}]},
                     {"matcher": {"id": "byName", "options": value}, "properties": [{"id": "unit", "value": "s"},
                                                                                    {"id": "custom.width", "value": 140}]}]})


def postgresql_row(l):
    pos, pid = l.place(24, 1)
    row = {"id": pid, "type": "row", "title": "PostgreSQL", "collapsed": True, "gridPos": pos}
    row["panels"] = [panel(
        l, "timeseries", "Lock waiters and idle in transaction",
        [target(f'max by (signal, service_name) (atc_signal_value{{signal=~"lock_waiters|idle_in_xact|oldest_xact_age_s", '
                f'engine="postgresql", {SEL}}})', "{{signal}} {{service_name}}")],
        w=24, h=8, description="PostgreSQL services only: sessions waiting for a lock, sessions idle in a transaction and "
                               "the oldest open transaction, each as a ratio to the service's own normal. Empty for MySQL.")]
    return row


def evidence(l):
    return [
        statements(l, "Blocking statement", "blocker", "transaction open for", "The blocking session's statement "
                   "(normalized digest text): the one it was running or, if it sat idle, its last write or locking read in the "
                   "open transaction. 'idle in transaction' with no digest when no statement could be read.", w=12, h=6),
        statements(l, "Waiting statements", "waiter", "longest wait", "Up to 3 statements that waited for the blocker, "
                   "one row per digest.", w=12, h=6),
        statements(l, "Top statements", "top", "statement time", "Digests with the most statement time in the 60 s before "
                   "detection. Text with a quoted literal is withheld; click a digest for Query Analytics.", w=14, h=9),
        panel(l, "table", "Signals at detection", [
            target(f'max by (signal) (last_over_time(atc_incident_signal_value{{id="{INCIDENT}", {SEL}}}[$__range]))',
                   ref="A", instant=True, fmt="table"),
            target(f"max by (signal) (atc_signal_threshold{{{SEL}}} > 0)", ref="B", instant=True, fmt="table"),
        ], w=10, h=9, description="Each signal as a ratio to the service's own normal when the incident started, "
                                  "beside the rule threshold where one exists. disk_write_latency has no rule: at 4x "
                                  "and 2 ms or more it types the incident disk.",
            transformations=[{"id": "merge", "options": {}},
                             {"id": "organize", "options": {"excludeByName": {"Time": True},
                                                            "renameByName": {"Value #A": "ratio to normal",
                                                                             "Value #B": "rule threshold"}}},
                             {"id": "sortBy", "options": {"sort": [{"field": "ratio to normal", "desc": True}]}}],
            fieldConfig={"defaults": {"decimals": 2}, "overrides": []}),
    ]


def incident_detail(l):
    return [
        panel(l, "table", "Incidents", [
            target(f"max by (id, type, cause, confidence, trigger, service_name) (atc_incident_info{{{SEL}}})", ref="A", instant=True, fmt="table"),
            target(f"max by (id) (atc_incident_start_timestamp_seconds{{{SEL}}}) * 1000", ref="B", instant=True, fmt="table"),
            target(f"max by (id) (atc_incident_end_timestamp_seconds{{{SEL}}}) * 1000", ref="C", instant=True, fmt="table"),
        ], w=24, h=9, description="Captures of the last 24 h: type, cause, confidence and trigger (rules, model or both). End is empty while open.",
            transformations=[{"id": "merge", "options": {}},
                             {"id": "organize", "options": {"excludeByName": {"Time": True, "Value #A": True},
                                                            "renameByName": {"Value #B": "start", "Value #C": "end"}}}],
            fieldConfig={"defaults": {}, "overrides": [
                {"matcher": {"id": "byRegexp", "options": "start|end"}, "properties": [{"id": "unit", "value": "dateTimeAsIso"}]},
                {"matcher": {"id": "byName", "options": "service_name"}, "properties": [
                    {"id": "links", "value": [{"title": "Query Analytics", "url": QAN}]}]}]}),
        *evidence(l),
        panel(l, "state-timeline", "Open incidents by type",
              [target(states("atc_incident_active", "type", INCIDENT_TYPES), "{{type}}")], w=12, h=7, fieldConfig=ON_OFF),
        panel(l, "timeseries", "Blocked sessions", [target(f"sum by (service_name) (atc_blocked_sessions{{{SEL}}})", "{{service_name}}")],
              w=12, h=7, description="Sessions waiting for row locks, from the sampler."),
        panel(l, "timeseries", "Running threads: PMM beside burst", [
            target(f"max by (service_name) (mysql_global_status_threads_running{{{SEL}}})", "PMM {{service_name}}", "A"),
            target(f"max by (service_name) (atc_burst_mysql_global_status_threads_running{{{SEL}}})", "burst {{service_name}}", "B"),
        ], w=12, h=8, description="PMM's own series and the faster burst series; burst data exists only during a burst."),
        panel(l, "timeseries", "Statement latency", [target(f"max by (service_name, quantile) (atc_latency_seconds{{{SEL}}})",
                                                            "p{{quantile}} {{service_name}}")],
              w=12, h=8, fieldConfig={"defaults": {"unit": "s"}, "overrides": []}),
        panel(l, "bargauge", "Top incident digests by statement time",
              [target(f"topk(10, sum by (digest) (increase(atc_digest_wait_seconds_total{{{SEL}}}[$__range])))", "{{digest}}",
                      instant=True)], w=12, h=8, description="At most 10 digests per incident, over the dashboard's time range; "
                                                              "the Top statements table has their text.",
              fieldConfig={"defaults": {"unit": "s", "links": [{"title": "Query Analytics", "url": QAN}]}, "overrides": []}),
        text(l, "Suggestions by cause",
             "| Cause | Suggestion |\n|---|---|\n"
             "| lock_contention | Run `SELECT * FROM sys.innodb_lock_waits` to find the blocking transaction, check its age in "
             "`information_schema.innodb_trx`, and end it if safe (`KILL` its `blocking_pid`); keep transactions short. |\n"
             "| connection_storm | Check the application's pool size and retries, or raise `max_connections` if the load is expected. |\n"
             "| disk_saturation | Look for large scans or sorts among the top digests and check the disk's throughput. |\n"
             "| slow_disk_writes | Disk writes were slow, so commits waited on fsync. Check the storage and other I/O on the host. |\n"
             "| plan_regression | Run `EXPLAIN` on the top digest by hand; look for a changed plan or a missing index. |\n"
             "| replication_lag | Check the replica's SQL thread errors and the source's write rate. |\n"
             "| memory_pressure | Check the buffer pool size and other processes on the host. |\n\n"
             "Confidence `unclear` means the evidence was thin: no suggestion applies.", w=12, h=8),
        postgresql_row(l),
    ]


def service_decision(l):
    return [
        panel(l, "timeseries", "Signals against rule thresholds", [
            target(f"max by (signal) (atc_signal_value{{{SEL}}})", "{{signal}}", "A"),
            target(f"max by (signal) (atc_signal_threshold{{{SEL}}} > 0)", "{{signal}} threshold", "B"),
        ], w=24, h=9, description="Each signal as a ratio to the service's own 10-minute normal; dashed lines are the rule "
                                  "limits. disk_write_latency starts no capture: at 4x and 2 ms or more it types one disk.",
            fieldConfig={"defaults": {}, "overrides": [{"matcher": {"id": "byFrameRefID", "options": "B"}, "properties": [
                {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 10]}}]}]}),
        panel(l, "timeseries", "Classifier score (shadow)", [target(f"max by (service_name) (atc_risk{{{SEL}}})", "{{service_name}}")],
              w=12, h=8, description="The classifier never starts a capture in stage 2; 0.635 is its cut.",
              fieldConfig={"defaults": {"min": 0, "max": 1, "thresholds": {"mode": "absolute", "steps": [
                  {"color": "green", "value": None}, {"color": "red", "value": 0.635}]},
                  "custom": {"thresholdsStyle": {"mode": "line"}}}, "overrides": []}),
        panel(l, "state-timeline", "Would start a capture", [target(states("atc_policy_action", "policy", POLICIES), "{{policy}}")],
              w=12, h=8, description="1 while the policy would start a capture. rules is the shipped rules, classifier the "
                                     "shadow score, assist the rules plus the model.", fieldConfig=ON_OFF),
        panel(l, "stat", "Capture starts by policy", [
            target(f"sum by (policy) (increase(atc_policy_starts_total{{{SEL}}}[$__range]))", "{{policy}}", instant=True)],
              w=12, h=4, description="How many times each policy would have started a capture in the time range."),
        panel(l, "state-timeline", "Guards", [target(states("atc_guard_active", "guard", GUARDS), "{{guard}}")], w=12, h=8,
              description="A guard is on while it blocks or stops bursts; it clears 30 s after its cause.", fieldConfig=ON_OFF),
        panel(l, "table", "Mode and model", [
            target(f"max by (service_name, mode, version) (atc_mode{{{SEL}}} * on (job, instance, engine) group_left (version) "
                   'atc_model_info{engine=~"$engine"})', ref="A", instant=True, fmt="table"),
        ], w=12, h=8, description="Capture mode of each service and the classifier version of its agent.",
            transformations=[{"id": "organize", "options": {"excludeByName": {"Time": True, "Value": True},
                                                            "indexByName": {"service_name": 0, "mode": 1, "version": 2},
                                                            "renameByName": {"service_name": "service",
                                                                             "version": "classifier version"}}}]),
    ]


def cost_and_health(l):
    return [
        panel(l, "timeseries", "Sampler database time", [target(f"sum by (service_name) (rate(atc_sampler_seconds_total{{{SEL}}}[1m]))",
                                                                "{{service_name}}")],
              w=12, h=8, description="Share of one core spent by the sampler's statements; the guard limit is 1%.",
              fieldConfig={"defaults": {"unit": "percentunit"}, "overrides": []}),
        panel(l, "timeseries", "Free connections for the PMM user", [target(f"min by (service_name) (atc_connections{{{SEL}}})",
                                                                          "{{service_name}}")],
              w=12, h=8, description="Bursts start with at least 4 free and stop below 2; raising the user's limit to 20 helps."),
        panel(l, "timeseries", "Bursts", [
            target(f"sum by (service_name) (atc_burst_active{{{SEL}}})", "running {{service_name}}", "A"),
            target(f"sum by (service_name) (increase(atc_bursts_total{{{SEL}}}[1h]))", "started per hour {{service_name}}", "B"),
        ], w=12, h=8),
        panel(l, "timeseries", "Slowest burst scrape", [target(f"max by (service_name) (atc_scrape_duration_seconds{{{SEL}}})",
                                                               "{{service_name}}")],
              w=12, h=8, fieldConfig={"defaults": {"unit": "s"}, "overrides": []}),
        panel(l, "state-timeline", "Back-offs, memory, CPU and faults",
              [target(states("atc_guard_active", "guard", FAULT_GUARDS, only=True), "{{guard}}")], w=24, h=8, fieldConfig=ON_OFF,
              description="On while the guard blocks or stops bursts; off rows mean the guard has not fired."),
    ]


def embedded_cut(engine, go_file):
    """The shadow cut of the model the engine's Go file embeds, so the dashboard's cut line follows the model."""
    engine_dir = pathlib.Path(__file__).resolve().parent.parent / "engine" / engine
    name = re.search(r"//go:embed (\S+\.json)", (engine_dir / go_file).read_text()).group(1)
    return json.loads((engine_dir / name).read_text())["shadow"]["cut"]


SHADOW_NOTE = ("Perceptron in shadow mode: it does not trigger captures; assist failed the calm-firing criterion on MySQL "
               "(round 4) and PostgreSQL PG-2 is pending.")
DEMO_ENGINES = (("mysql", "MySQL", "mysql.go"), ("postgresql", "PostgreSQL", "postgresql.go"))


def row(layout, title):
    pos, pid = layout.place(24, 1)
    return {"id": pid, "type": "row", "title": title, "collapsed": False, "gridPos": pos, "panels": []}


def engine_section(l, engine, name, cut):
    sel = f'{SEL}, engine="{engine}"'
    return [
        row(l, name),
        panel(l, "timeseries", f"{name}: perceptron score (shadow)", [
            target(f"max by (service_name) (atc_risk{{{sel}}})", "{{service_name}}")], w=12, h=9,
            description=f"Scored every second; the red line is the shadow cut {cut:g} of the embedded model. {SHADOW_NOTE}",
            fieldConfig={"defaults": {"min": 0, "max": 1, "thresholds": {"mode": "absolute", "steps": [
                {"color": "green", "value": None}, {"color": "red", "value": cut}]},
                "custom": {"thresholdsStyle": {"mode": "line"}}}, "overrides": []}),
        panel(l, "state-timeline", f"{name}: rules, bursts and incidents", [
            target(f'max by (service_name) (atc_policy_action{{policy="rules", {sel}}})', "{{service_name}} rules firing", "A"),
            target(f"max by (service_name) (atc_burst_active{{{sel}}})", "{{service_name}} burst", "B"),
            target(f"max(atc_incident_active{{{sel}}}) or vector(0)", "incident open", "C"),
            target(f'max by (service_name) (atc_policy_action{{policy="classifier", {sel}}})',
                   "{{service_name}} score over cut", "D"),
        ], w=12, h=9, fieldConfig=ON_OFF,
            description="Rules firing is the shipped rules' decision each second; a burst is the capture they start. The "
                        "last row only shows when the perceptron's score is over its cut: in shadow mode it starts nothing."),
        panel(l, "stat", f"{name}: captures in the time range", [
            target(f"sum(increase(atc_bursts_total{{{sel}}}[$__range]))", "bursts", "A", instant=True),
            target(f'sum(increase(atc_policy_starts_total{{policy="rules", {sel}}}[$__range]))', "rules starts", "B",
                   instant=True),
            target(f'sum(increase(atc_policy_starts_total{{policy="classifier", {sel}}}[$__range]))',
                   "perceptron over cut (shadow)", "C", instant=True),
        ], w=12, h=5, description="Bursts started, times the rules would start a capture, and times the shadow score "
                                  "crossed its cut, over the dashboard's time range."),
        panel(l, "table", f"{name}: incidents in the time range", [
            target(f"max by (service_name, id, type, cause, trigger) (max_over_time(atc_incident_info{{{sel}}}[$__range]))",
                   ref="A", instant=True, fmt="table")], w=12, h=5,
            description="trigger says what started the capture; in shadow mode it is always rules.",
            transformations=[{"id": "organize", "options": {"excludeByName": {"Time": True, "Value": True},
                                                            "indexByName": {"service_name": 0, "id": 1, "type": 2,
                                                                            "cause": 3, "trigger": 4},
                                                            "renameByName": {"service_name": "service"}}}]),
    ]


def rules_and_perceptron(l):
    out = [text(l, "Perceptron in shadow mode", f"**{SHADOW_NOTE}** The rules decide every capture; the score is shown "
                "next to them for comparison only.", h=3)]
    for engine, name, go_file in DEMO_ENGINES:
        out += engine_section(l, engine, name, embedded_cut(engine, go_file))
    return out


DASHBOARDS = {
    "incident-detail.json": ("atc-incident-detail", "Incident Capture: Incident Detail", "What happened, and why?", incident_detail,
                             [INCIDENT_VAR]),
    "service-decision.json": ("atc-service-decision", "Incident Capture: Service Decision", "Why was it captured?", service_decision),
    "cost-and-health.json": ("atc-cost-and-health", "Incident Capture: Cost and Health", "Is it safe?", cost_and_health),
    "rules-and-perceptron.json": ("atc-rules-perceptron", "Incident Capture — rules and perceptron (shadow)",
                                  "Rules and the shadow perceptron, per service, for MySQL and PostgreSQL",
                                  rules_and_perceptron),
}

if __name__ == "__main__":
    here = pathlib.Path(__file__).parent
    for name, (uid, title, desc, build, *extra) in DASHBOARDS.items():
        (here / name).write_text(json.dumps(dashboard(uid, title, desc, build, *extra), indent=2) + "\n")
