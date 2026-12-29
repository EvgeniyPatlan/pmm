"""Tests for check.py: python3 -m unittest discover -s agent/agents/atc/dashboards -p 'test_*.py'."""
import copy
import json
import pathlib
import unittest

import check

HERE = pathlib.Path(__file__).parent
FILES = ["incident-detail.json", "service-decision.json", "cost-and-health.json", "rules-and-perceptron.json"]


def load(name):
    return json.loads((HERE / name).read_text())


def first_target(dash):
    for panel in check.panels(dash):
        if panel.get("targets"):
            return panel["targets"][0]
    raise AssertionError("no target")


class CheckTest(unittest.TestCase):
    def test_accepts_every_dashboard(self):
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
        first_target(dash)["expr"] = ('max by (digest, text) (last_over_time(atc_incident_query_seconds{id="$incident", engine=~"$engine"}[$__range]))'
                                      ' or atc_incident_signal_value{engine=~"$engine"}')
        self.assertEqual([], check.problems(dash))

    def test_every_atc_selector_has_engine(self):
        for name in FILES:
            self.assertEqual([], check.problems(load(name)), name)
        dash = load(FILES[1])
        target = first_target(dash)
        target["expr"] = 'max by (signal) (atc_signal_value{service_name=~"$service_name"})'
        self.assertTrue(any("engine" in p and "atc_signal_value" in p for p in check.problems(dash)))
        target["expr"] = 'max by (signal) (atc_signal_value)'
        self.assertTrue(any("engine" in p and "atc_signal_value" in p for p in check.problems(dash)))
        target["expr"] = 'max by (signal) (atc_signal_value{engine=~"$engine", service_name=~"$service_name"})'
        self.assertEqual([], check.problems(dash))

    def test_burst_threads_running_is_exempt_from_engine(self):
        dash = load(FILES[0])
        first_target(dash)["expr"] = 'max by (service_name) (atc_burst_mysql_global_status_threads_running{service_name=~"$service_name"})'
        self.assertEqual([], check.problems(dash))

    def test_rejects_missing_engine_variable(self):
        dash = load(FILES[2])
        dash["templating"]["list"] = [v for v in dash["templating"]["list"] if v["name"] != "engine"]
        self.assertTrue(any("engine" in p for p in check.problems(dash)))

    def test_rejects_time_panel_fed_only_by_instant_queries(self):
        dash = load(FILES[2])
        panel = next(p for p in check.panels(dash) if p["type"] == "timeseries")
        for t in panel["targets"]:
            t.update(instant=True, range=False)
        self.assertTrue(any(panel["title"] in p and "instant" in p for p in check.problems(dash)))

    def test_rejects_sparse_series_in_time_panel_without_fallback(self):
        # atc_guard_active and atc_incident_active exist only while something is on: a quiet range gives an empty
        # frame, which a state timeline reports as "Data does not have a time field".
        dash = load(FILES[2])
        panel = next(p for p in check.panels(dash) if p["type"] == "state-timeline")
        panel["targets"] = [{"datasource": {"type": "prometheus", "uid": "${datasource}"}, "refId": "A",
                             "expr": 'max by (guard) (atc_guard_active{guard=~"backoff|memory", service_name=~"$service_name"})'}]
        self.assertTrue(any(panel["title"] in p and "atc_guard_active" in p for p in check.problems(dash)))

    def test_rejects_table_value_column_without_a_name(self):
        dash = load(FILES[0])
        panel = next(p for p in check.panels(dash) if p["title"] == "Signals at detection")
        panel["transformations"] = [{"id": "merge", "options": {}}]
        found = check.problems(dash)
        self.assertTrue(any("Value #A" in p for p in found), found)
        self.assertTrue(any("Value #B" in p for p in found), found)

    def test_rejects_single_target_table_value_column_without_a_name(self):
        dash = load(FILES[0])
        panel = next(p for p in check.panels(dash) if p["title"] == "Top statements")
        panel["transformations"] = []
        self.assertTrue(any("'Value'" in p for p in check.problems(dash)))

    def test_table_value_column_may_be_excluded(self):
        dash = load(FILES[0])
        panel = next(p for p in check.panels(dash) if p["title"] == "Top statements")
        panel["transformations"] = [{"id": "organize", "options": {"excludeByName": {"Value": True}}}]
        self.assertEqual([], check.problems(dash))

class PanelDataTest(unittest.TestCase):
    def test_mode_and_model_names_its_columns(self):
        panel = next(p for p in check.panels(load(FILES[1])) if p["title"] == "Mode and model")
        self.assertEqual(1, len(panel["targets"]))
        self.assertIn("atc_model_info", panel["targets"][0]["expr"])

    def test_guard_timelines_always_have_a_series(self):
        for name, title in [(FILES[2], "Back-offs, memory, CPU and faults"), (FILES[1], "Guards"),
                            (FILES[0], "Open incidents by type")]:
            panel = next(p for p in check.panels(load(name)) if p["title"] == title)
            self.assertIn("vector(0)", panel["targets"][0]["expr"], title)


class EngineVariableTest(unittest.TestCase):
    def test_engine_variable_precedes_service_and_filters_it(self):
        for name in FILES:
            variables = load(name)["templating"]["list"]
            names = [v["name"] for v in variables]
            self.assertLess(names.index("engine"), names.index("service_name"), name)
            engine = variables[names.index("engine")]
            self.assertEqual("label_values(atc_mode, engine)", engine["definition"], name)
            self.assertTrue(engine["includeAll"], name)
            self.assertEqual({"text": "All", "value": "$__all"}, engine["current"], name)
            service = variables[names.index("service_name")]
            self.assertIn('engine=~"$engine"', service["definition"], name)


class IncidentDetailTest(unittest.TestCase):
    EVIDENCE = {"Blocking statement": "blocker", "Waiting statements": "waiter", "Top statements": "top"}

    def setUp(self):
        self.dash = load(FILES[0])
        self.panels = {p["title"]: p for p in check.panels(self.dash)}

    def test_postgresql_panel_sits_in_a_collapsed_row(self):
        row = self.panels["PostgreSQL"]
        self.assertEqual("row", row["type"])
        self.assertTrue(row["collapsed"])
        panel = next(p for p in row["panels"] if p["title"] == "Lock waiters and idle in transaction")
        expr = panel["targets"][0]["expr"]
        self.assertIn('atc_signal_value{signal=~"lock_waiters|idle_in_xact|oldest_xact_age_s"', expr)
        self.assertIn('engine="postgresql"', expr)
        self.assertIn('engine=~"$engine"', expr)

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

    def test_slow_disk_writes_has_a_suggestion(self):
        content = self.panels["Suggestions by cause"]["options"]["content"]
        row = next(line for line in content.splitlines() if line.startswith("| slow_disk_writes |"))
        self.assertIn("fsync", row)

    def test_signal_panels_name_the_disk_write_latency(self):
        decision = {p["title"]: p for p in check.panels(load(FILES[1]))}
        for panel in (self.panels["Signals at detection"], decision["Signals against rule thresholds"]):
            self.assertIn("disk_write_latency", panel["description"], panel["title"])
            self.assertIn("max by (signal)", panel["targets"][0]["expr"], panel["title"])


class TriggerAndAssistTest(unittest.TestCase):
    def test_incidents_table_has_a_trigger_column(self):
        panel = next(p for p in check.panels(load(FILES[0])) if p["title"] == "Incidents")
        self.assertIn("trigger", panel["targets"][0]["expr"])
        organize = next(t for t in panel["transformations"] if t["id"] == "organize")
        self.assertNotIn("trigger", organize["options"]["excludeByName"])

    def test_decision_plots_the_assist_policy_beside_the_others(self):
        panel = next(p for p in check.panels(load(FILES[1])) if p["title"] == "Would start a capture")
        expr = panel["targets"][0]["expr"]
        self.assertIn("atc_policy_action", expr)
        for policy in ("rules", "classifier", "assist"):
            self.assertIn(policy, expr)

    def test_decision_counts_policy_starts(self):
        panel = next(p for p in check.panels(load(FILES[1])) if p["title"] == "Capture starts by policy")
        self.assertEqual("stat", panel["type"])
        expr = panel["targets"][0]["expr"]
        self.assertIn("increase(atc_policy_starts_total", expr)
        self.assertIn("[$__range]", expr)
        self.assertIn("by (policy)", expr)

    def test_demo_draws_each_engine_cut_from_its_embedded_model(self):
        import build
        panels = {p["title"]: p for p in check.panels(load(FILES[3]))}
        for engine, name, go_file in build.DEMO_ENGINES:
            score = panels[f"{name}: perceptron score (shadow)"]
            self.assertIn(f'engine="{engine}"', score["targets"][0]["expr"])
            self.assertIn("atc_risk", score["targets"][0]["expr"])
            steps = score["fieldConfig"]["defaults"]["thresholds"]["steps"]
            self.assertEqual(build.embedded_cut(engine, go_file), steps[-1]["value"])
            self.assertEqual("line", score["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"]["mode"])
            timeline = panels[f"{name}: rules, bursts and incidents"]
            exprs = " ".join(t["expr"] for t in timeline["targets"])
            for part in ('policy="rules"', "atc_burst_active", "atc_incident_active", 'policy="classifier"'):
                self.assertIn(part, exprs)

    def test_demo_states_the_shadow_label(self):
        banner = next(p for p in check.panels(load(FILES[3])) if p["type"] == "text")
        content = banner["options"]["content"]
        for part in ("shadow mode", "does not trigger captures", "calm-firing", "round 4", "PG-2 is pending"):
            self.assertIn(part, content)


if __name__ == "__main__":
    unittest.main()
