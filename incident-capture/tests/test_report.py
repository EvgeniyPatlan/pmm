"""The spike report: one row per stage 1 criterion (spec section 11), honest about what was not run."""
import json

import pytest

from spike import report as R

CRITERIA = ["C1", "C2", "C3", "C4", "C5"]


def log(path, name, results, code="c1", end=True, base="2026-12-02T10:00:00Z"):
    events = []
    for run, word in enumerate(results, 1):
        events += [{"event": "start", "name": name, "run": run, "code": code, "at": base},
                   {"event": "verdict", "name": name, "run": run, "result": word, "code": code, "at": base},
                   {"event": "evidence", "name": name, "run": run, "at": base}]
    if end:
        events.append({"event": "end", "at": base})
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n")


def quick(tmp, **words):
    doc = {"scenarios": [{"name": n, "result": w, "evidence": {"allowed": 100, "blocked": 0, "attempts": 100, "errors": 0}}
                         for n, w in words.items()]}
    (tmp / "quick.json").write_text(json.dumps(doc))


def overhead(tmp, pairs, change=0.0, extra_missed=0, stops=("expired",), extra_down=0, name="overhead.json", edit=None):
    runs = []
    for i in range(pairs):
        for arm in ("off", "on"):
            p99 = 100.0 + i
            runs.append({"pair": i, "arm": arm, "p99_median_ms": p99 * (1 + change if arm == "on" else 1),
                         "missed": {"job_hr": extra_missed if arm == "on" and i == 0 else 0}, "healthy_before": True,
                         "down": {"job_hr": extra_down if arm == "on" and i == 0 else 0},
                         "burst_stops": list(stops) if arm == "on" else [], "own_db_s": 1.0, "estimated_db_s": 2.0,
                         "tool_cpu_s": 3.0, "pmm_vmagent_cpu_s": 4.0})
    if edit:
        edit(runs)
    (tmp / name).write_text(json.dumps({"conditions": {c: {"runs": runs} for c in ("30", "70", "lock")}}))


@pytest.fixture
def tmp_results(tmp_path):
    return tmp_path


def row(text, cid):
    return next(line for line in text.splitlines() if line.startswith(f"| {cid} "))


def good(tmp):
    quick(tmp, headroom="pass", renamed_series="pass")
    log(tmp / "retest-a.jsonl", "memory", ["pass"] * 3)
    log(tmp / "retest-b.jsonl", "memory_pmm_outage", ["pass"] * 3)
    log(tmp / "retest-c.jsonl", "kill_tests", ["pass"] * 3)
    overhead(tmp, 10)


def test_report_lists_every_criterion(tmp_results):
    good(tmp_results)
    text = R.report(tmp_results)
    for cid in CRITERIA:
        assert row(text, cid)
    assert sum(1 for line in text.splitlines() if line[:5] in {f"| {c} " for c in CRITERIA}) == 5
    for words in ("scrape", "on time", "p99", "64 MB", "half of attempts"):
        assert words in text
    assert "GO" in text and "STOP" not in text.split("Overall")[1]


def test_missing_result_is_shown_as_not_run(tmp_results):
    text = R.report(tmp_results)
    for cid in CRITERIA:
        assert "not run" in row(text, cid)
    assert "ASK THE USER" in text and "GO" not in text.split("Overall")[1]


def test_any_fail_makes_overall_stop(tmp_results):
    good(tmp_results)
    quick(tmp_results, headroom="fail", renamed_series="pass")
    text = R.report(tmp_results)
    assert "fail" in row(text, "C5") and "STOP" in text.split("Overall")[1]


def test_an_extra_missed_scrape_stops(tmp_results):
    good(tmp_results)
    overhead(tmp_results, 10, extra_missed=1)
    assert "STOP" in R.report(tmp_results).split("Overall")[1]


def test_a_scrape_that_failed_only_with_the_tool_stops_and_is_shown(tmp_results):
    good(tmp_results)
    overhead(tmp_results, 10, extra_down=1)
    text = R.report(tmp_results)
    assert "fail" in row(text, "C1") and "STOP" in text.split("Overall")[1] and "failed scrapes" in row(text, "C1")


def test_inconclusive_is_never_reported_as_pass(tmp_results):
    good(tmp_results)
    quick(tmp_results, headroom="inconclusive", renamed_series="pass")
    text = R.report(tmp_results)
    assert "inconclusive" in row(text, "C5") and "pass" not in row(text, "C5").replace("passes", "")
    assert "GO" not in text.split("Overall")[1]


def test_five_pairs_are_shown_and_cannot_pass(tmp_results):
    good(tmp_results)
    overhead(tmp_results, 5)
    text = R.report(tmp_results)
    assert "inconclusive" in row(text, "C3") and "5 pairs" in row(text, "C3")
    assert "GO" not in text.split("Overall")[1]


def test_unfinished_overhead_run_is_not_a_pass(tmp_results):
    good(tmp_results)
    overhead(tmp_results, 0)
    assert "not run" in row(R.report(tmp_results), "C3")


def test_a_burst_that_did_not_expire_is_not_a_pass(tmp_results):
    good(tmp_results)
    overhead(tmp_results, 10, stops=("memory guard",))
    assert "pass" not in row(R.report(tmp_results), "C2").split("|")[3]


def test_kill_tests_pass_by_gate_rule_with_earlier_fail_and_void_shown(tmp_results):
    good(tmp_results)
    log(tmp_results / "retest-20261201T090202.jsonl", "kill_tests", ["pass", "fail", "fail"], code="old")
    log(tmp_results / "retest-20261202T080440.jsonl", "kill_tests", ["inconclusive", "fail", "pass"], code="new")
    log(tmp_results / "retest-20261202T153309.jsonl", "kill_tests", ["pass"] * 3, code="new")
    (tmp_results / "retest.json").write_text(json.dumps({"worst": {"kill_tests": "fail"}}))
    (tmp_results / "void-host-suspend").mkdir()
    (tmp_results / "void-host-suspend" / "retest-20261202T080440-run2.md").write_text("# Void\n")
    text = R.report(tmp_results)
    assert "pass" in row(text, "C2") and "STOP" not in text.split("Overall")[1]
    assert "retest-20261201T090202.jsonl" in text and "fail" in text
    assert "voided" in text and "retest-20261202T080440-run2.md" in text
    assert "retest.json" in text                            # its stale worst is mentioned, not hidden


def test_a_voided_fail_is_not_a_fail_but_an_unvoided_one_without_a_pass_is(tmp_results):
    good(tmp_results)
    (tmp_results / "retest-c.jsonl").unlink()
    log(tmp_results / "retest-20261202T080440.jsonl", "kill_tests", ["pass", "fail", "pass"])
    text = R.report(tmp_results)
    assert "fail" in row(text, "C2") and "STOP" in text.split("Overall")[1]
    (tmp_results / "void-host-suspend").mkdir()
    (tmp_results / "void-host-suspend" / "retest-20261202T080440-run2.md").write_text("# Void\n")
    text = R.report(tmp_results)
    assert "STOP" not in text.split("Overall")[1]           # the void run no longer counts; the attempt has no complete pass
    assert "inconclusive" in row(text, "C2")


def test_an_incomplete_attempt_is_not_a_pass(tmp_results):
    good(tmp_results)
    (tmp_results / "retest-c.jsonl").unlink()
    log(tmp_results / "retest-d.jsonl", "kill_tests", ["pass", "pass", "pass"], end=False)
    assert "pass" not in row(R.report(tmp_results), "C2").split("|")[3]


def test_other_results_and_decisions_are_listed(tmp_results):
    good(tmp_results)
    quick(tmp_results, headroom="pass", renamed_series="pass", db_time_estimate="fail")
    text = R.report(tmp_results)
    assert "db_time_estimate" in text and "section 7.7" in text


def test_the_report_never_carries_a_uuid(tmp_results):
    good(tmp_results)
    (tmp_results / "void-host-suspend").mkdir()
    (tmp_results / "void-host-suspend" / "retest-20261202T080440-run2.md").write_text("# 123e4567-e89b-12d3-a456-426614174000\n")
    assert "123e4567-e89b-12d3-a456-426614174000" not in R.report(tmp_results)


def test_main_writes_report_md(tmp_results):
    good(tmp_results)
    assert R.main(["--results", str(tmp_results)]) == 0
    assert (tmp_results / "REPORT.md").read_text().startswith("# ")


# --- C3 v2 (spec section 17) and the user's decision on it ---

def v2(tmp, pairs, **kw):
    overhead(tmp, pairs, name="overhead-c3v2.json", **kw)


def test_c3v2_results_replace_round_one_and_say_so(tmp_results):
    good(tmp_results)
    overhead(tmp_results, 10, change=0.5)
    v2(tmp_results, 10)
    text = R.report(tmp_results)
    assert "pass" in row(text, "C3").split("|")[3]
    assert "overhead.json" in text and "void for C3" in text


def test_the_c3_decision_applies_to_inconclusive_v2_results(tmp_results):
    good(tmp_results)
    v2(tmp_results, 5)
    text = R.report(tmp_results)
    assert "inconclusive" in row(text, "C3")
    assert "## Decided by the user" in text and "stage 3" in text.split("## Decided by the user")[1]
    assert "GO, with the user's decisions above" in text.split("Overall")[1]


def test_the_c3_decision_never_covers_a_fail(tmp_results):
    good(tmp_results)
    v2(tmp_results, 10, extra_missed=1)
    text = R.report(tmp_results)
    assert "STOP" in text.split("Overall")[1] and "## Decided by the user" not in text


def test_void_and_interrupted_pairs_are_named_for_what_they_are(tmp_results):
    def edit(runs):
        for r in runs:
            r["stable"], r["run_s"], r["window_s"] = True, 600, 600.0
        runs[0]["stable"] = False
        runs[3]["window_s"] = 55060.0
    good(tmp_results)
    v2(tmp_results, 10, edit=edit)
    text = R.report(tmp_results)
    assert "pairs [0] void" in text and "pairs [1] interrupted" in text
    assert "PMM was not healthy" not in text
