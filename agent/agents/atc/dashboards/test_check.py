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


if __name__ == "__main__":
    unittest.main()
