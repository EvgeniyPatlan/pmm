"""Tests for check.py: python3 -m unittest discover -s agent/agents/atc/dashboards -p 'test_*.py'."""
import copy
import json
import pathlib
import unittest

import check

HERE = pathlib.Path(__file__).parent
FILES = ["incident-detail.json", "service-decision.json", "cost-and-health.json"]


def load(name):
    return json.loads((HERE / name).read_text())


def first_target(dash):
    for panel in check.panels(dash):
        if panel.get("targets"):
            return panel["targets"][0]
    raise AssertionError("no target")


class CheckTest(unittest.TestCase):
    def test_accepts_the_three_dashboards(self):
        for name in FILES:
            self.assertEqual([], check.problems(load(name)), name)

    def test_rejects_hardcoded_datasource(self):
        dash = load(FILES[0])
        first_target(dash)["datasource"] = {"type": "prometheus", "uid": "PA58DA793C7250F1B"}
        self.assertTrue(any("datasource" in p for p in check.problems(dash)))

    def test_rejects_unknown_metric(self):
        dash = load(FILES[1])
        first_target(dash)["expr"] = 'rate(atc_db_time_seconds_total{service_name=~"$service_name"}[1m])'
        self.assertTrue(any("atc_db_time_seconds_total" in p for p in check.problems(dash)))
        first_target(dash)["expr"] = "mysql_global_status_questions"
        self.assertTrue(any("mysql_global_status_questions" in p for p in check.problems(dash)))

    def test_allows_burst_and_baseline_series(self):
        dash = load(FILES[0])
        first_target(dash)["expr"] = ('max by (service_name) (atc_burst_mysql_global_status_threads_running'
                                      '{service_name=~"$service_name"}) or mysql_global_status_threads_running')
        self.assertEqual([], check.problems(dash))

    def test_rejects_missing_variable(self):
        for var in ["datasource", "environment", "cluster", "node_name", "service_name"]:
            dash = load(FILES[2])
            dash["templating"]["list"] = [v for v in dash["templating"]["list"] if v["name"] != var]
            self.assertTrue(any(var in p for p in check.problems(dash)), var)

    def test_metric_names_ignore_functions_labels_and_strings(self):
        expr = 'sum by (guard) (max_over_time(atc_guard_active{guard="backoff", service_name=~"$service_name"}[5m])) > 0'
        self.assertEqual({"atc_guard_active"}, check.metrics(expr))
        self.assertEqual({"atc_bursts_total"}, check.metrics("increase(atc_bursts_total[$__range])"))

    def test_allows_incident_evidence_metrics(self):
        dash = load(FILES[0])
        first_target(dash)["expr"] = ('max by (digest, text) (last_over_time(atc_incident_query_seconds{id="$incident"}[$__range]))'
                                      ' or atc_incident_signal_value')
        self.assertEqual([], check.problems(dash))


class IncidentDetailTest(unittest.TestCase):
    EVIDENCE = {"Blocking statement": "blocker", "Waiting statements": "waiter", "Top statements": "top"}

    def setUp(self):
        self.dash = load(FILES[0])
        self.panels = {p["title"]: p for p in check.panels(self.dash)}

    def test_has_incident_variable(self):
        incident = [v for v in self.dash["templating"]["list"] if v["name"] == "incident"]
        self.assertEqual(1, len(incident))
        self.assertIn("atc_incident_info", incident[0]["definition"])
        self.assertFalse(incident[0]["includeAll"])

    def test_evidence_tables_filter_by_the_incident(self):
        for title, role in self.EVIDENCE.items():
            panel = self.panels[title]
            self.assertEqual("table", panel["type"], title)
            expr = panel["targets"][0]["expr"]
            self.assertIn("atc_incident_query_seconds", expr, title)
            self.assertIn(f'role="{role}"', expr, title)
            self.assertIn('id="$incident"', expr, title)
            self.assertIn("text", expr, title)

    def test_signals_at_detection(self):
        panel = self.panels["Signals at detection"]
        self.assertEqual("table", panel["type"])
        exprs = [t["expr"] for t in panel["targets"]]
        self.assertTrue(any("atc_incident_signal_value" in e and 'id="$incident"' in e for e in exprs))

    def test_digest_links_to_query_analytics_by_queryid(self):
        for title in self.EVIDENCE:
            overrides = self.panels[title]["fieldConfig"]["overrides"]
            links = [prop["value"] for o in overrides if o["matcher"]["options"] == "digest"
                     for prop in o["properties"] if prop["id"] == "links"]
            self.assertEqual(1, len(links), title)
            url = links[0][0]["url"]
            self.assertTrue(url.startswith("/graph/d/pmm-qan/pmm-query-analytics?"), title)
            self.assertIn("filter_by=${__value.raw}", url, title)
            self.assertIn("group_by=queryid", url, title)

    def test_lock_suggestion_is_sql_a_dba_can_run(self):
        content = self.panels["Suggestions by cause"]["options"]["content"]
        row = next(line for line in content.splitlines() if line.startswith("| lock_contention |"))
        self.assertNotIn("pmm-agent atc", row)
        self.assertIn("sys.innodb_lock_waits", row)
        self.assertIn("information_schema.innodb_trx", row)


if __name__ == "__main__":
    unittest.main()
