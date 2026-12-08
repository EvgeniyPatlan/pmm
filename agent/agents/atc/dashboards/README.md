# Incident Capture dashboards

Stage-2 dashboards for the incident capture feature (`agent/agents/atc`): Incident Detail, Service Decision, Cost and Health.

- Edit `build.py`, then `python3 build.py` writes the JSON files.
- `python3 check.py` checks them: datasource only through `$datasource`, PMM's `environment`, `cluster`, `node_name` and
  `service_name` variables, and only Incident Capture metrics (spec 7.9), burst series (`atc_burst_*`) and PMM's
  thread gauges. Tests: `python3 -m unittest discover -s agent/agents/atc/dashboards -p 'test_*.py'`.
- `GRAFANA_TOKEN=<token> ./import.sh <grafana url>` imports them into the "Incident Capture" folder.
