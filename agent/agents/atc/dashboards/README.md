# Incident Capture dashboards

Stage-2 dashboards for the incident capture feature (`agent/agents/atc`): Incident Detail, Service Decision, Cost and Health.
"Incident Capture — rules and perceptron (shadow)" (`rules-and-perceptron.json`) is the lab demo view: per engine
(MySQL, PostgreSQL) the shadow score with the shadow cut of the embedded model (`build.py` reads it from the model file
the engine's `go:embed` names), the rules firing, bursts, incidents and capture counts. The perceptron starts nothing in
shadow mode.

- Edit `build.py`, then `python3 build.py` writes the JSON files.
- `python3 check.py` checks them: datasource only through `$datasource`, PMM's `environment`, `cluster`, `node_name` and
  `service_name` variables, and only Incident Capture metrics (spec 7.9), burst series (`atc_burst_*`) and PMM's
  thread gauges. It also rejects a time panel fed only by instant queries, a time panel reading `atc_guard_active` or
  `atc_incident_active` (exported only while on) without an `or ... vector(0)` fallback, and a table whose `Value` or
  `Value #X` column is not renamed or excluded by an `organize` transformation. Tests: `python3 -m unittest discover -s agent/agents/atc/dashboards -p 'test_*.py'`.
- `GRAFANA_TOKEN=<token> ./import.sh <grafana url>` (or `GRAFANA_USER` and `GRAFANA_PASSWORD` instead of the token) imports them into the "Incident Capture" folder.
- Incident Detail has an `incident` variable; its Blocking statement, Waiting statements, Top statements and Signals at
  detection tables read `atc_incident_query_seconds` and `atc_incident_signal_value`, which the agent exports while an
  incident is open and for 10 minutes after it ends. A digest links to its Query Analytics details (PMM's perfschema
  agent uses the digest as the query id).
- Every dashboard has an `engine` variable (`label_values(atc_mode, engine)`, default All) before `service_name`, which
  it filters. `check.py` requires `engine=~"$engine"` in every `atc_*` selector; the only exemption is
  `atc_burst_mysql_global_status_threads_running`, whose series carry the exporter's labels and no `engine`. Incident
  Detail ends with a collapsed "PostgreSQL" row holding "Lock waiters and idle in transaction", which also filters
  `engine="postgresql"` and so is empty for MySQL.
