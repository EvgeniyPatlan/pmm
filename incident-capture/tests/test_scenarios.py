"""Scenario logic against fake PMM, MySQL and tool. Every scenario must be able to fail."""
import json
import math
from pathlib import Path

import pytest

from spike import scenarios as S
from spike.labenv import HostError
from spike.pmmq import PmmError

MIB = 1024 * 1024
T0 = 1_700_000_000.0
JOB = "mysqld_exporter_x_hr"


class State(str):
    """What answers() says: up, down or slow."""

    def __bool__(self):
        return self == "up"


class FakeTool:
    def __init__(self, env, with_sampler=True):
        self.env, self.with_sampler = env, with_sampler
        self.active_until = None
        self.ended = self.closed = False
        self.pid = 4242
        self.min_free = None
        self.window = None

    def free(self):
        return self.env.free_value

    def tick(self):
        self.env.ticks += 1
        if self.env.tick_error_after is not None and self.env.now() >= self.env.tick_error_after:
            raise RuntimeError("cannot watch vmagent")
        if self.active_until is not None:
            self.min_free = min(self.env.free_value, self.min_free if self.min_free is not None else 99)
        if self.active_until is not None and self.env.now() >= self.active_until:
            self.end()
            return "expired"
        if self.active_until is not None and self.env.stop_at is not None and self.env.now() >= self.env.stop_at:
            self.end()
            return self.env.stop_reason
        return None

    def begin(self, kind, seconds, service="lab-mysql"):
        self.env.begins += 1
        if self.env.begin_error:
            raise self.env.begin_error
        self.active_until = self.env.now() + seconds
        self.env.burst_active = True
        self.min_free = self.env.free_value
        self.window = [self.env.wall(), self.env.wall() + seconds]
        self.env.burst_windows.append(self.window)

    def end(self):
        if self.active_until is not None:
            self.window[1] = min(self.window[1], self.env.wall())
        self.active_until = None
        self.env.burst_active = False

    def rss(self):
        return self.env.rss_value

    def memory(self):
        if self.env.hwm_error:
            raise OSError("no such process")
        hwm = self.env.hwm_value or self.env.rss_value
        return {"VmHWM": hwm, "RssAnon": 1}

    def own_db_seconds(self):
        return 0.0

    def import_samples(self, text):
        if self.env.import_error:
            raise self.env.import_error
        self.env.imported.append(text)

    def read_lock_pairs(self):
        self.env.clock += self.env.lock_query_s
        if self.env.lock_error:
            raise self.env.lock_error
        return [{}] * self.env.lock_rows

    def close(self):
        self.closed = True
        self.env.burst_active = False


class FakeEnv:
    def __init__(self):
        self.clock = 0.0
        self.ticks = self.begins = 0
        self.burst_windows = []
        self.tools = []
        self.imported = []
        self.host_calls = []
        self.kills = []
        self.burst_active = False
        self.begin_error = self.import_error = self.lock_error = None
        self.free_value = 7
        self.rss_value = 50 * MIB
        self.stop_at = self.stop_reason = None
        self.lock_query_s = 0.02
        self.lock_waiting = 110
        self.lock_rows = 100
        self.server_down = self.stop_ignored = False
        self.jobs_now = [{'grafana'}]
        self.window_empty = False
        self.hwm_value = None
        self.hwm_error = False
        self.load_error = self.load_dead = False
        self.lose = lambda t: False       # burst samples (wall time) that never reach PMM
        self.failed_scrapes = False
        self.outages = []
        self.server_stuck = False
        self.slow_reply = False
        self.stop_fails = self.start_fails = False
        self.stop_takes = 0
        self.tick_error_after = None      # seconds into the run
        self.waiting_calls = 0
        self.waiting_drops_after = None
        self.host_error = None
        # db time simulation: rate of the pmm user's statement time per second
        self.base_rate = 0.02
        self.burst_rate = 0.03            # cost with PMM's own scrapes running
        self.burst_rate_alone = 0.03      # cost with PMM's vmagent stopped
        self.pmm_total = 10.0
        self.vmagent_stopped = False
        self.vmagent_pid = 184
        # PMM data
        self.up_counts = [{"node_name": {"lab-client": 7}, "service_name": {"lab-mysql": 3}}]
        self.names = ["atc_burst_up", "atc_burst_mysql_global_status_threads_running"]
        self.atc_jobs = {"atc_burst"}
        self.up_samples = 60
        self.leak = []
        self.test_samples = None          # override of atc_test export
        self.up_down = 0
        self.secret_values = ["hunter2"]
        self.loads = [1.0, 1.0, 1.0]

    # time
    def now(self):
        return self.clock

    def wall(self):
        return T0 + self.clock

    def sleep(self, s):
        if s <= 0:
            return
        # integrate pmm statement time in the fake database
        step = s
        rate = 0.0 if self.vmagent_stopped else self.base_rate
        rate += (self.burst_rate if not self.vmagent_stopped else self.burst_rate_alone) if self.burst_active else 0.0
        self.pmm_total += rate * step
        self.clock += step

    # pmm
    def query(self, expr, at=None):
        if self.server_down:
            raise PmmError("cannot reach PMM")
        if "count by (job)" in expr:
            jobs = self.jobs_now[min(len(self.jobs_now) - 1, 1 if self.burst_windows else 0)]
            return [{"metric": {"job": j}, "value": [0, "1"]} for j in jobs]
        if "last_over_time" in expr and not self.window_empty:
            case = expr.split('case="')[1].split('"')[0]
            return [{"metric": {}, "value": [0, {"t10": "1", "t60": "2", "t300": "3"}[case]]}]
        if "count by (node_name)" in expr:
            return [{"metric": {"node_name": k}, "value": [0, str(v)]} for k, v in self.counts()["node_name"].items()]
        if "count by (service_name)" in expr:
            return [{"metric": {"service_name": k}, "value": [0, str(v)]} for k, v in self.counts()["service_name"].items()]
        if 'mysql_global_status_threads_running{job="atc_burst"}' in expr:
            return self.leak
        if "atc_test" in expr and "last_over_time" not in expr:
            return []
        if "mysql_up" in expr:
            return [{"metric": {}, "value": [0, "1"]}]
        return []

    def counts(self):
        return self.up_counts[min(len(self.up_counts) - 1, 1 if self.burst_windows else 0)]

    def export(self, selector, start, end):
        if selector == "up" or selector.startswith("up"):
            return self._up_series(start, end)
        if "atc_burst_up" in selector:
            stamps = [w0 + 2 * i for w0, w1 in self.burst_windows for i in range(int((w1 - w0) / 2 + 0.5))]
            down = [(a, b or self.wall()) for a, b in self.outages]
            stamps = [t for t in stamps if start <= t <= end and not self.lose(t) and not any(a <= t < b for a, b in down)]
            if not self.up_samples:
                stamps = []
            value = 0.0 if self.failed_scrapes else 1.0
            return [({"__name__": "atc_burst_up", "job": "atc_burst"}, [int(t * 1000) for t in stamps], [value] * len(stamps))]
        if "atc_test" in selector:
            return self.test_samples if self.test_samples is not None else self._test_series()
        if "atc_" in selector:
            return [({"__name__": n, "job": j}, [1], [1.0]) for n in self.names for j in self.atc_jobs]
        return []

    def _test_series(self):
        out = []
        for text in self.imported:
            for line in text.strip().splitlines():
                name, value, ts = line.split()
                label = name[name.index("{") + 1:-1]
                case, run = [p.split("=")[1].strip('"') for p in label.split(",")]
                out.append(({"__name__": "atc_test", "case": case, "run": run}, [int(ts)], [float(value)]))
        return out

    def _up_series(self, start, end):
        """One lab-client job scraped every 5 s, one pmm-server job every 60 s."""
        hr = [int((start + i * 5) * 1000) for i in range(int((end - start) / 5) + 1)]
        vals = [1.0] * len(hr)
        for i in range(self.up_down):
            vals[i] = 0.0
        series = [({"job": JOB, "node_name": "lab-client", "__name__": "up"}, hr, vals)]
        series.append(({"job": "grafana", "node_name": None, "instance": "pmm-server"}, [int(start * 1000)], [1.0]))
        return series

    # mysql
    def root(self, sql):
        if "events_statements_summary_by_user" in sql:
            return [(self.pmm_total * 1e12,)]
        if "LOCK WAIT" in sql:
            self.waiting_calls += 1
            gone = self.waiting_drops_after is not None and self.waiting_calls > self.waiting_drops_after
            return [(0 if gone else self.lock_waiting,)]
        if "max_connections" in sql:
            return [(151,)]
        return [(0,)]

    def pmm_free_root(self):
        return 7

    def new_tool(self, data_dir, port, with_sampler=True):
        t = FakeTool(self, with_sampler)
        self.tools.append(t)
        return t

    def pmm_client_process(self, name):
        return self.vmagent_pid

    def kill(self, pid, sig):
        import signal
        self.kills.append((pid, sig))
        if sig == signal.SIGSTOP:
            self.vmagent_stopped = True
        if sig == signal.SIGCONT:
            self.vmagent_stopped = False

    def host(self, *words, timeout=60, pump=None):
        self.host_calls.append(words)
        if self.host_error:
            raise self.host_error
        if words[0] == "load" and self.load_error or words[0] == "load_running" and self.load_dead:
            raise HostError("host helper failed at " + words[0])
        if words[:2] == ("server", "stop"):
            for _ in range(self.stop_takes):
                self.clock += 1
                if pump:
                    pump()
        if words[:2] == ("server", "start") and self.start_fails and self.server_down:
            self.server_down, self.outages[-1][1] = False, self.wall()
            raise HostError("host helper failed at 'server'")
        if words[:2] == ("server", "stop") and not self.stop_ignored:
            self.server_down = True
            self.outages.append([self.wall(), None])
            if self.stop_fails:
                raise HostError("host helper failed at 'server'")
        if words[:2] == ("server", "start") and self.server_down and not self.server_stuck:
            self.server_down = False
            self.outages[-1][1] = self.wall()
        if words[0] == "context":
            return "3"
        return "ok"

    def loadavg(self):
        return self.loads

    def unrelated_containers(self):
        return 3

    def answers(self):
        if self.slow_reply and self.outages:
            return State("slow")
        return State("down" if self.server_down else "up")

    code = "v1"

    def code_version(self):
        return self.code

    def secrets(self):
        return self.secret_values

    def expected_jobs(self):
        return {JOB}


@pytest.fixture
def env():
    return FakeEnv()


def shape(r):
    assert set(r) == {"name", "result", "evidence"}
    assert r["result"] in {"pass", "fail", "inconclusive"}
    json.dumps(r["evidence"])
    return r


# --- every scenario returns the three keys, and can fail ---

@pytest.mark.parametrize("fn", [S.renamed_series, S.late_timestamps, S.headroom, S.db_time_estimate,
                                S.lock_query_cost, S.memory, S.memory_pmm_outage])
def test_returns_three_keys(env, fn):
    r = shape(fn(env))
    assert r["name"] == fn.__name__
    assert r["evidence"], "evidence must not be empty"


# --- renamed_series ---

def test_renamed_passes_when_names_and_up_counts_hold(env):
    assert S.renamed_series(env)["result"] == "pass"


def test_renamed_fails_on_a_name_without_prefix(env):
    env.names = ["atc_burst_up", "mysql_up"]
    r = shape(S.renamed_series(env))
    assert r["result"] == "fail" and "mysql_up" in json.dumps(r["evidence"])


def test_renamed_fails_on_up_count_change(env):
    env.up_counts.append({"node_name": {"lab-client": 8}, "service_name": {"lab-mysql": 3}})
    assert S.renamed_series(env)["result"] == "fail"


def test_renamed_fails_when_stock_series_carry_our_job(env):
    env.leak = [{"metric": {"__name__": "x"}, "value": [0, "1"]}]
    assert S.renamed_series(env)["result"] == "fail"


def test_renamed_fails_when_unexpected_job_appears_on_atc_names(env):
    env.atc_jobs = {"atc_burst", "mysqld_exporter_x_hr"}
    assert S.renamed_series(env)["result"] == "fail"


def test_renamed_inconclusive_without_any_burst_samples(env):
    env.up_samples = 0
    assert S.renamed_series(env)["result"] == "inconclusive"


# --- late_timestamps ---

def test_late_passes_when_samples_are_at_their_original_times(env):
    r = shape(S.late_timestamps(env))
    assert r["result"] == "pass", r["evidence"]
    assert len(env.imported) == 1 or sum(len(x.splitlines()) for x in env.imported) == 3


def test_late_fails_when_a_sample_moved(env):
    class Moved(FakeEnv):
        def export(self, selector, start, end):
            out = super().export(selector, start, end)
            return [(m, [t + 5000 for t in ts], v) for m, ts, v in out] if "atc_test" in selector else out
    env = Moved()
    assert S.late_timestamps(env)["result"] == "fail"


def test_late_fails_when_a_sample_is_lost(env):
    env.test_samples = []
    assert S.late_timestamps(env)["result"] == "fail"


def test_late_inconclusive_when_import_fails(env):
    env.import_error = RuntimeError("import refused")
    r = shape(S.late_timestamps(env))
    assert r["result"] == "inconclusive" and "import refused" in json.dumps(r["evidence"])


# --- headroom ---

def test_headroom_passes_with_enough_free_connections(env):
    r = shape(S.headroom(env))
    assert r["result"] == "pass"
    assert r["evidence"]["attempts"] == 100 and r["evidence"]["allowed"] == 100
    assert r["evidence"]["free_distribution"]


def test_headroom_fails_when_blocked_by_connections(env):
    env.begin_error = RuntimeError("1 free connections, a burst needs 4")
    r = shape(S.headroom(env))
    assert r["result"] == "fail" and r["evidence"]["allowed"] == 0 and r["evidence"]["blocked"] == 100


def test_headroom_other_errors_are_not_allowed(env):
    env.begin_error = RuntimeError("reload for the burst failed")
    r = shape(S.headroom(env))
    assert r["result"] == "fail" and r["evidence"]["errors"] == 100


# --- db_time_estimate ---

def test_db_time_passes_when_estimate_matches_isolated_truth(env):
    r = shape(S.db_time_estimate(env))
    assert r["result"] == "pass", r["evidence"]
    assert len(r["evidence"]["pairs"]) == 5


def test_db_time_fails_when_estimate_is_off(env):
    env.burst_rate = 0.06                 # twice the isolated truth
    r = shape(S.db_time_estimate(env))
    assert r["result"] == "fail" and r["evidence"]["within_25pct"] == 0


def test_db_time_inconclusive_when_truth_cannot_be_isolated(env):
    env.vmagent_pid = None
    r = shape(S.db_time_estimate(env))
    assert r["result"] == "inconclusive"


def test_db_time_always_resumes_vmagent(env):
    import signal
    S.db_time_estimate(env)
    assert not env.vmagent_stopped
    assert (184, signal.SIGCONT) in env.kills


def test_db_time_resumes_vmagent_when_burst_fails(env):
    env.begin_error = RuntimeError("boom")
    r = shape(S.db_time_estimate(env))
    assert r["result"] == "inconclusive" and not env.vmagent_stopped


# --- lock_query_cost ---

def test_lock_query_passes_under_limit(env):
    r = shape(S.lock_query_cost(env))
    assert r["result"] == "pass" and r["evidence"]["samples"] == 60


def test_lock_query_fails_over_limit(env):
    env.lock_query_s = 0.5
    r = shape(S.lock_query_cost(env))
    assert r["result"] == "fail" and r["evidence"]["p95_ms"] >= 200


def test_lock_query_failed_queries_count_as_slow(env):
    env.lock_error = RuntimeError("timeout")
    r = shape(S.lock_query_cost(env))
    assert r["result"] == "fail"


def test_lock_query_inconclusive_when_sessions_never_wait(env):
    env.lock_waiting = 0
    assert S.lock_query_cost(env)["result"] == "inconclusive"


def test_lock_query_inconclusive_without_host_helper(env):
    env.host_error = HostError("no host helper")
    assert S.lock_query_cost(env)["result"] == "inconclusive"


def test_lock_query_says_how_many_sessions_it_got(env):
    env.lock_waiting = 110
    r = S.lock_query_cost(env)
    assert r["evidence"]["requested_sessions"] == 200 and r["evidence"]["waiting_sessions"] == 110


# --- kill_tests ---

GOOD_END = {"tool": "processes gone", "vmagent": "child_gone", "exporter": "scrape_failed", "mysql": "connections",
            "server": "expired"}


def good_case(name):
    return {"case": name, "burst_seconds": 60, "overrun_s": 0.5, "end_reason": GOOD_END[name], "leftover_processes": [],
            "client_vmagent_same_pid": True, "scrapes_resumed": True, "error": None, "fault_confirmed": True,
            "fault_wall": 100.0, "end_wall": 130.0, "server_start_wall": 160.0, "server_stopped_wall": 105.0,
            "existed_before_kill": {"vmagents": 1, "launchers": 1},
            "last_sample_overrun_s": -1.0, "server_case": name == "server"}


def all_cases(**override):
    def run(env, name):
        case = good_case(name)
        case.update(override.get(name, {}))
        return case
    return run


def test_kill_tests_pass(env):
    r = shape(S.kill_tests(env, run_case=all_cases()))
    assert r["result"] == "pass" and {c["case"] for c in r["evidence"]["cases"]} == set(S.KILL_CASES)


def test_kill_tests_pmm_server_is_not_required_to_keep_vmagent_pid(env):
    r = S.kill_tests(env, run_case=all_cases(server={"client_vmagent_same_pid": False}))
    assert r["result"] == "pass"


@pytest.mark.parametrize("override", [
    {"tool": {"overrun_s": 20.0}}, {"vmagent": {"leftover_processes": [99]}},
    {"exporter": {"scrapes_resumed": False}}, {"mysql": {"client_vmagent_same_pid": False}},
])
def test_kill_tests_fail(env, override):
    assert S.kill_tests(env, run_case=all_cases(**override))["result"] == "fail"


def test_kill_tests_errored_case_is_inconclusive(env):
    r = shape(S.kill_tests(env, run_case=all_cases(mysql={"error": "could not start"})))
    assert r["result"] == "inconclusive"


def test_kill_tests_case_exception_is_inconclusive_not_hidden(env):
    def run(env, name):
        raise RuntimeError("kaboom")
    r = shape(S.kill_tests(env, run_case=run))
    assert r["result"] == "inconclusive" and "kaboom" in json.dumps(r["evidence"])


# --- memory ---

def test_memory_thresholds(env):
    env.rss_value = 60 * MIB
    assert S.memory(env)["result"] == "pass"
    env.rss_value = 100 * MIB
    assert S.memory(env)["result"] == "inconclusive"
    env.rss_value = 150 * MIB
    assert S.memory(env)["result"] == "fail"


def test_memory_boundaries():
    assert S.judge_rss(64 * MIB - 1) == "pass"
    assert S.judge_rss(64 * MIB) == "inconclusive"
    assert S.judge_rss(128 * MIB) == "inconclusive"
    assert S.judge_rss(128 * MIB + 1) == "fail"


def test_memory_samples_every_second(env):
    r = S.memory(env)
    assert r["evidence"]["samples"] >= 290


def test_memory_burst_stopping_early_is_inconclusive_unless_memory_guard(env):
    env.stop_at, env.stop_reason = 60, "scrape_failed"
    r = shape(S.memory(env))
    assert r["result"] == "inconclusive"


def test_memory_stop_for_memory_is_a_fail(env):
    env.stop_at, env.stop_reason = 60, "memory"
    r = shape(S.memory(env))
    assert r["result"] == "fail"


def test_memory_outage_stops_and_starts_server(env):
    r = shape(S.memory_pmm_outage(env))
    assert r["name"] == "memory_pmm_outage"
    verbs = [w[:2] for w in env.host_calls]
    assert ("server", "stop") in verbs and ("server", "start") in verbs


# --- health, run_one, scrub ---

def test_health_counts_missed_scrapes(env):
    h = S.health(env, T0, T0 + 60)
    assert h["ok"] and h["jobs"][JOB]["samples"] == 13


def test_health_detects_missed(env):
    class Gappy(FakeEnv):
        def _up_series(self, start, end):
            s = super()._up_series(start, end)
            m, ts, v = s[0]
            return [(m, ts[:3] + ts[6:], v[:3] + v[6:])] + s[1:]
    h = S.health(Gappy(), T0, T0 + 60)
    assert not h["ok"] and h["jobs"][JOB]["missed"] > 0


def test_health_not_ok_when_down(env):
    env.up_down = 1
    assert not S.health(env, T0, T0 + 60)["ok"]


def test_run_one_wraps_exceptions_as_inconclusive(env):
    def boom(e):
        raise ValueError("secret detail")
    entry = S.run_one(env, boom)
    assert entry["result"] == "inconclusive" and "ValueError" in json.dumps(entry["evidence"])
    assert entry["started"] and entry["finished"] and entry["unrelated_containers"] == 3


def test_run_one_downgrades_pass_when_pmm_scrapes_were_missed(env):
    class Bad(FakeEnv):
        def _up_series(self, start, end):
            s = super()._up_series(start, end)
            m, ts, v = s[0]
            return [(m, ts[:3] + ts[6:], v[:3] + v[6:])] + s[1:]

    def ok(e):
        return {"name": "x", "result": "pass", "evidence": {}}
    entry = S.run_one(Bad(), ok)
    assert entry["result"] == "inconclusive"


def test_run_one_keeps_fail(env):
    def bad(e):
        return {"name": "x", "result": "fail", "evidence": {}}
    assert S.run_one(FakeEnv(), bad)["result"] == "fail"


def test_run_one_always_cleans_up(env):
    def boom(e):
        raise RuntimeError("x")
    S.run_one(env, boom)
    verbs = [w[0] for w in env.host_calls]
    assert "fault" in verbs and "load_stop" in verbs


def test_scrub_refuses_to_write_secrets():
    with pytest.raises(ValueError):
        S.scrub('{"a": "hunter2 inside"}', ["hunter2"])
    assert S.scrub("clean", ["hunter2"]) == "clean"


def test_quick_writes_all_entries(tmp_path, env):
    def ok(e):
        return {"name": "ok_one", "result": "pass", "evidence": {"n": 1}}
    out = tmp_path / "quick.json"
    S.quick(env, [ok], out)
    doc = json.loads(out.read_text())
    assert doc["scenarios"][0]["name"] == "ok_one"
    assert doc["scenarios"][0]["host_load_at_start"] == [1.0, 1.0, 1.0]


def test_quick_subset_keeps_other_entries(tmp_path, env):
    out = tmp_path / "quick.json"
    out.write_text(json.dumps({"scenarios": [{"name": "old", "result": "fail"}, {"name": "ok_one", "result": "fail"}]}))

    def ok(e):
        return {"name": "ok_one", "result": "pass", "evidence": {}}
    S.quick(env, [ok], out)
    doc = json.loads(out.read_text())
    by = {s["name"]: s for s in doc["scenarios"]}
    assert by["old"]["result"] == "fail" and by["ok_one"]["result"] == "pass"


def test_p95():
    assert S.percentile([1, 2, 3, 4, 100], 95) == 100
    assert math.isclose(S.percentile(list(range(1, 101)), 95), 95)


# --- wait_healthy must not be satisfied by data from before the fault ---

def test_wait_healthy_never_judges_a_window_that_started_before_since():
    starts = []

    class Env2(FakeEnv):
        def export(self, selector, start, end):
            if selector == "up":
                starts.append(start)
            return super().export(selector, start, end)
    env = Env2()
    since = env.wall() + 40
    ok, detail, took = S.wait_healthy(env, since=since)
    assert ok and starts and all(s >= since for s in starts)
    assert took >= 40 + S.HEALTH_WINDOW_S


def test_wait_healthy_gives_up_when_scrapes_never_recover():
    class Env2(FakeEnv):
        def _up_series(self, start, end):
            m, ts, v = super()._up_series(start, end)[0]
            return [(m, ts[:3] + ts[6:], v[:3] + v[6:])]
    ok, detail, took = S.wait_healthy(Env2(), since=T0, timeout=100)
    assert not ok and not detail["ok"]


# --- run_case: the kill machinery itself, with a fake process table ---

class FakePopen:
    def __init__(self, env, on_end):
        self.env, self.pid, self.terminated = env, 777, False
        self._alive = True
        self.on_end = on_end

    def poll(self):
        return None if self._alive else -9

    def terminate(self):
        self.terminated = True
        self._alive = False
        self.on_end()

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self._alive = False


class KillEnv(FakeEnv):
    """Controller process, vmagent and launcher are entries in a table; killing one updates the table."""

    def __init__(self, tmp_path, stubborn=False):
        super().__init__()
        self.tmp = tmp_path
        self.burst_vmagent = [4000]
        self.burst_launcher = [4001]
        self.stubborn = stubborn          # vmagent ignores the launcher and stays alive
        self.client_pid = 184
        self.popen = None

    def processes(self):
        if not self.burst_vmagent:
            return {}
        return {4000: ([ "/opt/vmagent", f"-promscrape.config=/tmp/atc-kill-vmagent/burst.yml"], 1, 1002, "x")}

    expire_s = None

    def sleep(self, s):
        super().sleep(s)
        if self.expire_s is not None and self.popen and self.wall() >= self.began + self.expire_s:
            self.expire_s = None
            self.clock_end = self.wall()
            self._end_event("expired")

    def tool_vmagents(self, data_dir):
        return list(self.burst_vmagent)

    def launchers(self, data_dir):
        return list(self.burst_launcher)

    def export(self, selector, start, end):
        if selector == "atc_burst_up":
            return [({"job": "atc_burst"}, [int((start + 3) * 1000)], [1.0])]
        return super().export(selector, start, end)

    def pmm_client_process(self, name):
        return {"vmagent": self.client_pid, "mysqld_exporter": 173}[name]

    def spawn_controller(self, args):
        state = args[args.index("--state") + 1]
        Path(state).write_text(json.dumps({"event": "begin", "wall": self.wall(), "vmagent_pid": 4000}) + "\n")
        with open(state, "a") as f:
            f.write(json.dumps({"event": "free", "min": 7}) + "\n" + json.dumps({"event": "free", "min": 5}) + "\n")
        self.state, self.began = state, self.wall()
        self.popen = FakePopen(self, self.all_gone)
        return self.popen

    def all_gone(self):
        if not self.stubborn:
            self.burst_vmagent, self.burst_launcher = [], []

    def kill(self, pid, sig):
        super().kill(pid, sig)
        if pid == 777:                    # controller SIGKILL: launcher + vmagent die (unless stubborn)
            self.popen._alive = False
            self.all_gone()
            self._end_event("ignored")
        if pid == 4000:
            self.all_gone()
            self._end_event("child_gone")

    def _end_event(self, reason):
        with open(self.state, "a") as f:
            f.write(json.dumps({"event": "end", "reason": reason, "wall": self.wall()}) + "\n")


def test_run_case_tool_kill_passes(tmp_path):
    from spike.killcase import run_case
    env = KillEnv(tmp_path)
    case = run_case(env, "tool")
    assert case["error"] is None and case["leftover_processes"] == [] and case["scrapes_resumed"]
    assert S.judge_case(case) == "pass" and case["overrun_s"] < 0


def test_run_case_burst_that_outlives_its_controller_fails(tmp_path):
    from spike.killcase import run_case
    env = KillEnv(tmp_path, stubborn=True)
    case = run_case(env, "tool")
    assert case["leftover_processes"] and case["overrun_s"] > S.GRACE_S
    assert S.judge_case(case) == "fail"


def test_run_case_detects_a_changed_client_vmagent(tmp_path):
    from spike.killcase import run_case
    env = KillEnv(tmp_path)
    real_kill = env.kill

    def kill(pid, sig):
        real_kill(pid, sig)
        env.client_pid = 999              # PMM's vmagent was restarted
    env.kill = kill
    case = run_case(env, "vmagent")
    assert not case["client_vmagent_same_pid"] and S.judge_case(case) == "fail"


def test_run_case_vmagent_kill_refuses_an_unidentified_process(tmp_path):
    from spike.killcase import run_case
    env = KillEnv(tmp_path)
    env.expire_s = 60
    env.processes = lambda: {4000: (["/usr/bin/other"], 1, 1002, "x")}
    case = run_case(env, "vmagent")
    assert "not identified" in case["error"] and (4000, 9) not in env.kills and S.judge_case(case) != "pass"


def test_run_case_reports_a_controller_that_never_starts(tmp_path):
    from spike.killcase import run_case
    env = KillEnv(tmp_path)

    env.burst_vmagent, env.burst_launcher = [], []         # nothing was ever started

    def spawn(args):
        env.popen = FakePopen(env, lambda: None)
        return env.popen
    env.spawn_controller = spawn
    case = run_case(env, "tool")
    assert case["error"] and S.judge_case(case) == "inconclusive"


# --- no vacuous passes ---

def test_kill_case_without_a_confirmed_fault_is_inconclusive(env):
    r = S.kill_tests(env, run_case=all_cases(mysql={"fault_confirmed": False}))
    assert r["result"] == "inconclusive"


def test_kill_case_fails_when_pmm_holds_samples_past_the_limit(env):
    assert S.kill_tests(env, run_case=all_cases(mysql={"last_sample_overrun_s": 30.0}))["result"] == "fail"


def test_run_case_confirms_the_fault_itself(tmp_path):
    from spike.killcase import run_case
    assert run_case(KillEnv(tmp_path), "tool")["fault_confirmed"] is True


def test_run_case_exporter_that_survived_is_not_confirmed(tmp_path):
    from spike.killcase import run_case
    env = KillEnv(tmp_path)
    case = run_case(env, "exporter")           # the fake exporter keeps its pid
    assert case["fault_confirmed"] is False and S.judge_case(case) != "pass"


def test_health_not_ok_when_an_expected_job_is_absent(env):
    env.expected_jobs = lambda: {JOB, "mysqld_exporter_x_mr"}
    h = S.health(env, T0, T0 + 60)
    assert not h["ok"] and h["jobs"]["mysqld_exporter_x_mr"]["samples"] == 0


def test_run_one_survives_unreadable_health_after():
    class Dead(FakeEnv):
        def export(self, *a):
            raise PmmError("gone")

    def ok(e):
        return {"name": "x", "result": "pass", "evidence": {}}
    entry = S.run_one(Dead(), ok)
    assert entry["result"] == "inconclusive" and "gone" in json.dumps(entry)


def test_timeout_is_not_swallowed_by_a_scenario(env):
    def run(e, name):
        raise S.ScenarioTimeout("limit")
    with pytest.raises(S.ScenarioTimeout):
        S.kill_tests(env, run_case=run)


def test_renamed_inconclusive_when_the_burst_stopped_early(env):
    env.stop_at, env.stop_reason = 20, "slow_scrape"
    assert S.renamed_series(env)["result"] == "inconclusive"


def test_renamed_fails_when_a_new_unprefixed_job_appears(env):
    env.jobs_now = [{"grafana"}, {"grafana", "atc_burst", "stray"}]
    assert S.renamed_series(env)["result"] == "fail"


def test_renamed_lists_every_name(env):
    env.names = [f"atc_burst_{i}" for i in range(40)]
    assert len(S.renamed_series(env)["evidence"]["names"]) == 40


def test_late_not_pass_when_pmm_queries_do_not_show_the_samples(env):
    env.window_empty = True
    assert S.late_timestamps(env)["result"] == "inconclusive"


def test_db_time_inconclusive_when_a_burst_stopped_early(env):
    env.stop_at, env.stop_reason = 80, "slow_scrape"
    r = S.db_time_estimate(env)
    assert r["result"] == "inconclusive" and "slow_scrape" in json.dumps(r["evidence"])


def test_db_time_truth_is_a_raw_total_without_subtraction(env):
    real = env.sleep

    def sleep(s):                                  # something else uses the pmm user all the time
        real(s)
        env.pmm_total += 0.005 * max(0, s) if env.vmagent_stopped else 0
    env.sleep = sleep
    truth = S._truth_arm(env, 0)
    assert truth["truth_s_per_s"] > 0.033          # 0.030 burst + 0.005 other, nothing taken off


def test_lock_query_inconclusive_when_it_returned_no_pairs(env):
    env.lock_rows = 0
    assert S.lock_query_cost(env)["result"] == "inconclusive"


def test_memory_outage_inconclusive_when_the_server_never_went_down(env):
    env.stop_ignored = True
    assert S.memory_pmm_outage(env)["result"] == "inconclusive"


def test_memory_reports_a_failed_load(env):
    env.host_error = HostError("no host helper")
    assert "no host helper" in S.memory(env)["evidence"]["load"]


def test_run_one_reports_cleanup_problems():
    class Bad(FakeEnv):
        def kill(self, pid, sig):
            raise PermissionError("cannot resume")

    def ok(e):
        return {"name": "x", "result": "pass", "evidence": {}}
    assert "cannot resume" in json.dumps(S.run_one(Bad(), ok)["evidence"])


# --- agent IDs are exporter passwords: no UUID may reach a file ---

U1, U2 = "11111111-aaaa-4bbb-8ccc-000000000001", "2222222A-bbbb-4ccc-8ddd-000000000002"


def test_mask_hides_every_uuid_consistently():
    text = S.mask_uuids(f"a_{U1}_hr b_{U2}_mr c_{U1}_lr d_{U1.replace('-', '')}")
    a, b, c, d = [w.split("_")[1] for w in text.split()]
    assert a == c == d != b and U1 not in text and U1.replace("-", "") not in text and U2 not in text
    assert text.split()[0].endswith("_hr")


def test_mask_is_idempotent_and_leaves_numbers_alone():
    once = S.mask_uuids(f'{{"j_{U1}_hr": 1796080161.1768136, "n": 5995}}')
    assert S.mask_uuids(once) == once and "1796080161.1768136" in once and "5995" in once


def test_quick_writes_no_uuid(tmp_path, env):
    def leaky(e):
        return {"name": "leaky", "result": "fail", "evidence": {f"mysqld_exporter_{U1}_hr": {"samples": 12}}}
    S.quick(env, [leaky], tmp_path / "q.json")
    text = (tmp_path / "q.json").read_text()
    assert U1 not in text and '"samples": 12' in text and '"result": "fail"' in text


def test_rerun_keeps_the_earlier_outcome(tmp_path, env):
    out = tmp_path / "q.json"
    out.write_text(json.dumps({"scenarios": [{"name": "x", "result": "fail", "evidence": {"n": 1}}]}))

    def again(e):
        return {"name": "x", "result": "pass", "evidence": {}}
    S.quick(env, [again], out)
    S.quick(env, [again], out)
    [entry] = json.loads(out.read_text())["scenarios"]
    assert [p["result"] for p in entry["previous_runs"]] == ["fail", "pass"] and entry["result"] == "pass"


def test_run_one_downgrades_pass_when_only_the_window_after_has_misses():
    class LaterBad(FakeEnv):
        ran = False

        def _up_series(self, start, end):
            m, ts, v = super()._up_series(start, end)[0]
            return [(m, ts[:3] + ts[6:], v[:3] + v[6:])] if self.ran else [(m, ts, v)]
    env = LaterBad()

    def ok(e):
        e.ran = True
        return {"name": "x", "result": "pass", "evidence": {}}
    entry = S.run_one(env, ok)
    assert entry["evidence"]["pmm_health_before"]["ok"] and entry["result"] == "inconclusive"


# ---- fix round 1 -----------------------------------------------------------------

LOADED = [S.headroom, S.memory, S.memory_pmm_outage, S.db_time_estimate]
REASONS = ["expired", "connections", "target_changed", "slow_scrape", "scrape_failed", "memory", "child_gone",
           "processes gone", None]
EXPECTED_ENDS = {"tool": {"processes gone"}, "vmagent": {"child_gone"},
                 "exporter": {"expired", "scrape_failed", "target_changed"},
                 "mysql": {"connections", "scrape_failed"}, "server": {"expired"}}


# 1. preconditions

@pytest.mark.parametrize("fn", LOADED)
def test_no_verdict_when_the_load_did_not_start(env, fn):
    env.load_error = True
    r = shape(fn(env))
    assert r["result"] == "inconclusive" and "load" in r["evidence"]["reason"] and env.begins == 0


@pytest.mark.parametrize("fn", LOADED)
def test_no_pass_when_the_load_died_before_the_end(env, fn):
    assert fn(env)["result"] == "pass"
    env2 = FakeEnv()
    env2.load_dead = True
    r = shape(fn(env2))
    assert r["result"] == "inconclusive" and "load" in r["evidence"]["reason"]


def test_a_dead_load_does_not_hide_a_fail(env):
    env.load_dead, env.rss_value = True, 150 * MIB
    assert S.memory(env)["result"] == "fail"


def test_lock_query_inconclusive_when_the_sessions_went_away(env):
    env.waiting_drops_after = 6
    assert S.lock_query_cost(env)["result"] == "inconclusive"


def run_with_broken_cleanup(word):
    class Bad(FakeEnv):
        def kill(self, pid, sig):
            raise PermissionError("cannot resume")

    def fn(e):
        return {"name": "x", "result": word, "evidence": {}}
    return S.run_one(Bad(), fn)["result"]


def test_cleanup_problems_turn_pass_into_inconclusive():
    assert run_with_broken_cleanup("pass") == "inconclusive"


def test_cleanup_problems_do_not_hide_a_fail():
    assert run_with_broken_cleanup("fail") == "fail"


def test_restore_that_failed_is_an_error_of_the_case(env):
    from spike import killcase
    env.host_error = HostError("cannot start")
    case = {"error": None}
    killcase._restore_lab(env, "mysql", case)
    assert "cannot start" in (case["error"] or "")


# 2. accepted end reasons

def test_the_table_of_accepted_ends_is_exactly_this():
    from spike import killcase
    assert {k: set(v) for k, v in killcase.ACCEPTED_ENDS.items()} == EXPECTED_ENDS


@pytest.mark.parametrize("name,reason", [(n, r) for n in EXPECTED_ENDS for r in sorted(EXPECTED_ENDS[n])])
def test_an_accepted_end_passes(name, reason):
    assert S.judge_case({**good_case(name), "end_reason": reason}) == "pass"


@pytest.mark.parametrize("name,reason", [(n, r) for n in EXPECTED_ENDS for r in REASONS if r not in EXPECTED_ENDS[n]])
def test_any_other_end_is_inconclusive(name, reason):
    assert S.judge_case({**good_case(name), "end_reason": reason}) == "inconclusive"


@pytest.mark.parametrize("name", list(EXPECTED_ENDS))
def test_a_burst_that_ended_before_the_fault_is_inconclusive(name):
    assert S.judge_case({**good_case(name), "end_wall": 90.0}) == "inconclusive"


def test_server_case_must_expire_while_the_server_is_down():
    assert S.judge_case({**good_case("server"), "end_wall": 161.0}) == "inconclusive"
    assert S.judge_case({**good_case("server"), "server_start_wall": None}) == "inconclusive"
    assert S.judge_case({**good_case("server"), "end_wall": 104.0}) == "inconclusive"


@pytest.mark.parametrize("bad", [{"leftover_processes": [1]}, {"overrun_s": 30.0}, {"last_sample_overrun_s": 30.0}])
def test_a_definite_violation_is_a_fail_even_with_an_error(bad):
    assert S.judge_case({**good_case("exporter"), "error": "x", **bad}) == "fail"


def test_run_case_server_burst_expires_inside_the_outage(tmp_path):
    from spike.killcase import run_case
    env = KillEnv(tmp_path)
    env.expire_s = 150
    case = run_case(env, "server")
    assert case["server_stopped_wall"] <= case["end_wall"] <= case["server_start_wall"]
    assert case["server_start_wall"] - case["server_stopped_wall"] >= 120 and S.judge_case(case) == "pass"


# 3. memory: data reached PMM, high-water mark

def test_memory_counts_the_burst_samples_in_pmm(env):
    r = S.memory(env)
    assert r["result"] == "pass" and r["evidence"]["burst_samples_in_pmm"] == {"got": 150, "expected": 150, "needed": 143}


def test_memory_inconclusive_below_the_sample_tolerance(env):
    env.lose = lambda t: int(t) % 20 in (0, 1)             # 10 percent
    assert S.memory(env)["result"] == "inconclusive"


def test_memory_tolerates_a_few_lost_samples(env):
    env.lose = lambda t: t - T0 < 10
    assert S.memory(env)["result"] == "pass"


def test_memory_does_not_count_failed_scrapes(env):
    env.failed_scrapes = True
    assert S.memory(env)["result"] == "inconclusive"


def test_memory_judges_the_high_water_mark(env):
    env.hwm_value = 150 * MIB
    r = S.memory(env)
    assert r["result"] == "fail" and r["evidence"]["vmhwm_mib"] == 150.0
    env2 = FakeEnv()
    env2.hwm_value = 100 * MIB
    assert S.memory(env2)["result"] == "inconclusive"


def test_memory_judges_the_larger_of_both(env):
    env.hwm_value, env.rss_value = 10 * MIB, 150 * MIB
    assert S.memory(env)["result"] == "fail"


def test_memory_inconclusive_without_a_high_water_mark(env):
    env.hwm_error = True
    assert S.memory(env)["result"] == "inconclusive"


def test_outage_needs_no_samples_from_the_outage(env):
    r = S.memory_pmm_outage(env)
    assert r["result"] == "pass", r["evidence"]
    assert set(r["evidence"]["burst_samples_in_pmm"]) == {"before", "after"}


@pytest.mark.parametrize("lose", [lambda t: t < T0 + 40, lambda t: t > T0 + 250])
def test_outage_inconclusive_when_samples_outside_it_are_missing(env, lose):
    env.lose = lose
    assert S.memory_pmm_outage(env)["result"] == "inconclusive"


# 4. quick never discards

def test_quick_without_names_keeps_existing_results(tmp_path, env, monkeypatch):
    out = tmp_path / "q.json"
    out.write_text(json.dumps({"scenarios": [{"name": "old", "result": "fail"},
                                             {"name": "ok", "result": "fail", "previous_runs": [{"result": "inconclusive"}]}]}))

    def ok(e):
        return {"name": "ok", "result": "pass", "evidence": {}}
    monkeypatch.setattr(S, "Env", lambda: env)
    monkeypatch.setattr(S, "QUICK_JSON", out)
    monkeypatch.setattr(S, "SCENARIOS", {"ok": ok})
    S.main(["quick"])
    by = {e["name"]: e for e in json.loads(out.read_text())["scenarios"]}
    assert by["old"]["result"] == "fail" and by["ok"]["result"] == "pass"
    assert [p["result"] for p in by["ok"]["previous_runs"]] == ["inconclusive", "fail"]


def test_quick_does_not_overwrite_a_file_it_cannot_read(tmp_path, env):
    out = tmp_path / "q.json"
    out.write_text("{broken")
    with pytest.raises(ValueError):
        S.quick(env, [lambda e: None], out)
    assert out.read_text() == "{broken" and env.host_calls == []


# 5. evidence that the verdicts need

def test_min_free_connections_is_recorded_for_every_burst(env):
    env.free_value = 6
    assert S.renamed_series(env)["evidence"]["min_free_during_burst"] == 6
    assert S.headroom(env)["evidence"]["min_free_during_burst"] == 6
    assert S.memory(env)["evidence"]["min_free_during_burst"] == 6
    pair = S.db_time_estimate(env)["evidence"]["pairs"][0]
    assert pair["estimate_min_free"] == 6 and pair["truth_min_free"] == 6


def test_run_case_records_min_free(tmp_path):
    from spike.killcase import run_case
    assert run_case(KillEnv(tmp_path), "tool")["min_free_during_burst"] == 5


def test_real_tool_tracks_min_free_only_during_a_burst():
    from spike.labenv import Tool

    class FakeBurst:
        def begin(self, *a):
            tool.free()

        def tick(self, now, free):
            return reasons.pop(0)

        def end(self):
            pass
    values, reasons = [9, 5, 7, 2], [None, "expired"]
    tool = object.__new__(Tool)
    tool.sampler, tool.burst, tool.min_free, tool._in_burst = None, FakeBurst(), None, False
    tool.env = type("E", (), {"pmm_free_root": lambda self: values.pop(0)})()
    tool.free()                                            # 9, before any burst
    tool.begin("locks", 5)                                 # 5
    tool.tick()                                            # 7
    tool.tick()                                            # 2, expired in this tick
    assert tool.min_free == 2 and tool._in_burst is False
    values.append(1)
    tool.free()
    assert tool.min_free == 2


def test_outage_inconclusive_when_the_server_never_came_back(env):
    env.server_stuck = True
    r = shape(S.memory_pmm_outage(env))
    assert r["result"] == "inconclusive" and r["evidence"]["server_outage"]["server_back"] is False
    assert "did not come back" in r["evidence"]["reason"]


def test_outage_fails_when_pmm_scrapes_do_not_resume():
    class Stuck(FakeEnv):
        def _up_series(self, start, end):
            m, ts, v = super()._up_series(start, end)[0]
            return [(m, ts[:3] + ts[6:], v[:3] + v[6:])] if self.outages else [(m, ts, v)]
    r = S.memory_pmm_outage(Stuck())
    assert r["result"] == "fail" and r["evidence"]["pmm_scrapes_resumed"] is False


@pytest.mark.parametrize("seen", [{"vmagents": 0, "launchers": 1}, {"vmagents": 1, "launchers": 0}, None])
def test_tool_case_needs_its_positive_control(seen):
    assert S.judge_case({**good_case("tool"), "existed_before_kill": seen}) == "inconclusive"


def test_run_case_tool_records_the_positive_control(tmp_path):
    from spike.killcase import run_case
    assert run_case(KillEnv(tmp_path), "tool")["existed_before_kill"] == {"vmagents": 1, "launchers": 1}


def test_code_version_changes_with_the_code(tmp_path):
    (tmp_path / "a.py").write_text("x = 1")
    before = S.code_version(tmp_path)
    (tmp_path / "a.py").write_text("x = 2")
    assert S.code_version(tmp_path) != before


# ---- fix round 2 -----------------------------------------------------------------

# 1. the outage is judged

def test_probe_outage_with_a_stop_that_reported_an_error_is_no_pass(env):
    env.stop_fails = True
    assert S.memory_pmm_outage(env)["result"] == "inconclusive"


def test_probe_outage_with_a_start_that_reported_an_error_is_no_pass(env):
    env.start_fails = True
    assert S.memory_pmm_outage(env)["result"] == "inconclusive"


@pytest.mark.parametrize("seconds", [80, 88])
def test_probe_a_slow_stop_that_shortens_the_outage_is_no_pass(env, seconds):
    env.stop_takes = seconds
    r = S.memory_pmm_outage(env)
    assert r["result"] == "inconclusive" and r["evidence"]["server_outage"]["confirmed_outage_s"] < 100


def test_a_stop_that_takes_a_little_longer_still_gives_the_whole_outage(env):
    env.stop_takes = 25
    r = S.memory_pmm_outage(env)
    assert r["result"] == "pass", r["evidence"]["reason"]
    assert 115 <= r["evidence"]["server_outage"]["confirmed_outage_s"] <= 125


def test_probe_a_slow_server_is_not_a_server_that_is_down(env):
    env.slow_reply = True
    r = S.memory_pmm_outage(env)
    assert r["result"] == "inconclusive" and r["evidence"]["server_outage"]["down_checks"][0] == 0


def test_every_check_in_the_outage_must_say_down():
    class Flicker(FakeEnv):
        n = 0

        def answers(self):
            self.n += 1
            return State("slow") if self.n == 9 else super().answers()
    assert S.memory_pmm_outage(Flicker())["result"] == "inconclusive"


def test_kill_case_server_slow_is_not_a_confirmed_fault(tmp_path):
    from spike.killcase import run_case

    class Slow(KillEnv):
        def answers(self):
            return State("slow")

        def query(self, expr, at=None):
            if self.outages and self.outages[-1][1] is None:
                raise PmmError("cannot reach PMM for query: TimeoutError")
            return super().query(expr, at)
    env = Slow(tmp_path)
    env.expire_s = 150
    assert run_case(env, "server")["fault_confirmed"] is False


# 2. an observed fail wins

@pytest.mark.parametrize("error", [None, "server could not be started again", "controller cleanup: x"])
def test_probe_a_burst_that_never_ended_is_a_fail_whatever_else_went_wrong(error):
    case = {**good_case("server"), "overrun_s": None, "end_wall": None, "end_reason": "did not end in time",
            "last_sample_overrun_s": None, "error": error, "fault_confirmed": False}
    assert S.judge_case(case) == "fail"


@pytest.mark.parametrize("bad", [{"scrapes_resumed": False}, {"client_vmagent_same_pid": False}])
def test_an_observed_scrape_or_pid_fail_wins_over_an_error(bad):
    assert S.judge_case({**good_case("exporter"), "error": "x", **bad}) == "fail"


@pytest.mark.parametrize("unknown", [{"scrapes_resumed": None}, {"client_vmagent_same_pid": None}])
def test_what_could_not_be_observed_is_inconclusive(unknown):
    assert S.judge_case({**good_case("exporter"), **unknown}) == "inconclusive"


def test_run_case_keeps_what_it_saw_when_a_later_step_raises(tmp_path):
    from spike.killcase import run_case
    env = KillEnv(tmp_path, stubborn=True)
    env.pmm_client_process = lambda name: 184 if not env.kills else (_ for _ in ()).throw(OSError("proc"))
    r = S.kill_tests(env, run_case=lambda e, n: run_case(e, n) if n == "tool" else good_case(n))
    assert r["result"] == "fail" and r["evidence"]["cases"][0]["leftover_processes"]


def test_a_timeout_does_not_hide_the_fail_of_an_earlier_case(env):
    def run(e, name):
        if name == "mysql":
            raise S.ScenarioTimeout("limit")
        return {**good_case(name), **({"overrun_s": 30.0} if name == "tool" else {})}
    r = S.kill_tests(env, run_case=run)
    assert r["result"] == "fail" and "limit" in json.dumps(r["evidence"])


def test_renamed_keeps_an_observed_fail_when_a_later_query_raises(env):
    env.names = ["mysql_up"]
    real = env.query

    def query(expr, at=None):
        if "threads_running" in expr:
            raise PmmError("gone")
        return real(expr, at)
    env.query = query
    r = shape(S.renamed_series(env))
    assert r["result"] == "fail" and "gone" in json.dumps(r["evidence"])


def test_late_keeps_an_observed_fail_when_a_later_query_raises(env):
    env.test_samples = []
    env.query = lambda *a, **k: (_ for _ in ()).throw(PmmError("gone"))
    assert S.late_timestamps(env)["result"] == "fail"


def test_headroom_keeps_a_fail_that_can_no_longer_become_a_pass(env):
    env.begin_error = RuntimeError("1 free connections, a burst needs 4")
    env.tick_error_after = S.HEADROOM_SECONDS + 0.8 * S.HEADROOM_SPAN_S
    assert S.headroom(env)["result"] == "fail"


def test_headroom_error_before_that_point_is_no_verdict(env):
    env.begin_error = RuntimeError("1 free connections, a burst needs 4")
    env.tick_error_after = S.HEADROOM_SECONDS + 0.2 * S.HEADROOM_SPAN_S
    with pytest.raises(RuntimeError):
        S.headroom(env)


def test_lock_keeps_an_observed_fail_when_the_tool_dies(env):
    env.lock_error = RuntimeError("timeout")
    env.tick_error_after = 30
    assert S.lock_query_cost(env)["result"] == "fail"


def test_lock_query_errors_win_over_missing_pairs(env, monkeypatch):
    calls = []

    def read(self):
        calls.append(1)
        if len(calls) % 2:
            raise RuntimeError("timeout")
        return []
    monkeypatch.setattr(FakeTool, "read_lock_pairs", read)
    assert S.lock_query_cost(env)["result"] == "fail"


def test_db_time_two_bad_clean_pairs_stay_a_fail_when_a_later_pair_breaks(env, monkeypatch):
    env.burst_rate = 0.06
    real, calls = S._truth_arm, []

    def arm(e, i):
        calls.append(i)
        if i == 3:
            raise RuntimeError("broke")
        return real(e, i)
    monkeypatch.setattr(S, "_truth_arm", arm)
    assert S.db_time_estimate(env)["result"] == "fail"


# 3. the memory linger

def test_probe_a_tick_that_raises_after_a_guard_stop_does_not_hide_the_fail(env):
    env.stop_at, env.stop_reason, env.tick_error_after = 60, "memory", 62
    r = S.memory(env)
    assert r["result"] == "fail" and "cannot watch" in json.dumps(r["evidence"])


def test_probe_a_tick_that_raises_after_an_over_limit_vmhwm_does_not_hide_the_fail(env):
    env.hwm_value, env.tick_error_after = 150 * MIB, 303
    assert S.memory(env)["result"] == "fail"


def test_a_tick_that_raises_without_a_fail_is_inconclusive(env):
    env.tick_error_after = 303
    r = S.memory(env)
    assert r["result"] == "inconclusive" and "cannot watch" in r["evidence"]["reason"]


def test_a_failing_close_or_timeout_does_not_hide_a_memory_fail(env, monkeypatch):
    env.rss_value = 150 * MIB

    def close(self):
        raise S.ScenarioTimeout("limit")
    monkeypatch.setattr(FakeTool, "close", close)
    assert S.memory(env)["result"] == "fail"


def test_a_timeout_without_a_fail_is_still_a_timeout(env, monkeypatch):
    def close(self):
        raise S.ScenarioTimeout("limit")
    monkeypatch.setattr(FakeTool, "close", close)
    with pytest.raises(S.ScenarioTimeout):
        S.memory(env)


def test_quick_keeps_a_fail_when_the_evidence_cannot_be_written(tmp_path, env):
    def leaky(e):
        return {"name": "x", "result": "fail", "evidence": {"x": "hunter2"}}
    out = tmp_path / "q.json"
    S.quick(env, [leaky], out)
    [entry] = json.loads(out.read_text())["scenarios"]
    assert entry["result"] == "fail" and "hunter2" not in out.read_text()


def test_documents_are_synced_before_they_are_renamed(tmp_path, env, monkeypatch):
    order = []
    monkeypatch.setattr(S.os, "fsync", lambda fd: order.append("fsync"))
    real = S.os.replace
    monkeypatch.setattr(S.os, "replace", lambda a, b: (order.append("rename"), real(a, b)))
    S.write_doc(env, tmp_path / "d.json", {})
    assert order[:2] == ["fsync", "rename"]


# 6. one malformed case

def test_probe_a_malformed_case_does_not_discard_the_fails_of_others(env):
    def run(e, name):
        return {"case": name, "overrun_s": "soon"} if name == "server" else {
            **good_case(name), **({"overrun_s": 30.0} if name == "tool" else {})}
    r = S.kill_tests(env, run_case=run)
    assert r["result"] == "fail" and len(r["evidence"]["cases"]) == 5
    assert r["evidence"]["cases"][-1]["verdict"] == "inconclusive"


# ---- fix round 3 -----------------------------------------------------------------

# A. one uninterrupted attempt, one append-only log

PLAN = ["memory"] * 3 + ["memory_pmm_outage"] * 3 + ["kill_tests"] * 3


@pytest.fixture
def retest_env(monkeypatch, tmp_path, env):
    """words: {(scenario, nth run in this process): verdict, "interrupt" or "change"}"""
    env.ran, env.words, env.dir, env.evidence = [], {}, tmp_path, {}
    (tmp_path / "quick.json").write_text("untouched")

    def scenario(name):
        def fn(e):
            e.ran.append(name)
            word = e.words.get((name, e.ran.count(name)), "pass")
            if word == "interrupt":
                raise KeyboardInterrupt
            if word.startswith("change"):
                e.code, word = "v2", word.partition(" ")[2] or "pass"
            return {"name": name, "result": word, "evidence": dict(e.evidence)}
        fn.__name__ = name
        return fn
    monkeypatch.setattr(S, "SCENARIOS", {n: scenario(n) for n in set(PLAN)})
    return env


def logs(env):
    return sorted(env.dir.glob("retest-*.jsonl"))


def events(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def worst(env):
    """As stored, and as recomputed from the logs alone."""
    stored = json.loads((env.dir / "retest.json").read_text())["worst"]
    assert stored == S.summarise_retest(env.dir)["worst"]
    return stored


def attempt(env, *expected):
    try:
        S.retest(env, env.dir)
    except expected:
        pass


def test_attempt_logs_start_verdict_evidence_in_order_and_ends(retest_env):
    S.retest(retest_env, retest_env.dir)
    [log] = logs(retest_env)
    kinds = [e["event"] for e in events(log)]
    assert kinds == ["start", "verdict", "evidence"] * 9 + ["end"] and retest_env.ran == PLAN
    runs = [(e["name"], e["run"]) for e in events(log) if e["event"] == "verdict"]
    assert runs == list(zip(PLAN, [1, 2, 3] * 3))
    assert {e["code"] for e in events(log) if e["event"] == "verdict"} == {"v1"}
    assert all(e["entry"]["host_load_at_start"] and e["entry"]["host_load_at_end"] for e in events(log) if e["event"] == "evidence")
    assert set(worst(retest_env).values()) == {"pass"} and (retest_env.dir / "quick.json").read_text() == "untouched"
    assert not list(retest_env.dir.glob("*verdicts*"))


def test_every_event_is_synced(tmp_path, env, monkeypatch):
    synced = []
    monkeypatch.setattr(S.os, "fsync", lambda fd: synced.append(fd))
    S.append_event(env, tmp_path / "x.jsonl", {"event": "start"})
    S.append_event(env, tmp_path / "x.jsonl", {"event": "end"})
    assert len(synced) == 2


def test_probe_a_print_that_fails_does_not_lose_the_fail(retest_env, monkeypatch):
    retest_env.words = {("memory", 1): "fail"}

    def broken(*a, **k):
        raise BrokenPipeError
    monkeypatch.setattr("builtins.print", broken)
    attempt(retest_env, BrokenPipeError)
    monkeypatch.undo()
    assert S.summarise_retest(retest_env.dir)["worst"]["memory"] == "fail"


def test_probe_a_fail_is_logged_before_anything_after_the_scenario_can_break(retest_env):
    retest_env.words = {("memory", 1): "fail"}
    calls = []

    def loadavg():
        calls.append(1)
        if len(calls) == 3:                                # after the scenario, before its entry exists
            raise KeyboardInterrupt
        return [1.0]
    retest_env.loadavg = loadavg
    attempt(retest_env, KeyboardInterrupt)
    assert worst(retest_env)["memory"] == "fail"


def test_probe_an_interrupted_attempt_stays_and_the_next_starts_from_zero(retest_env):
    retest_env.words = {("memory_pmm_outage", 2): "interrupt"}
    attempt(retest_env, KeyboardInterrupt)
    [first] = logs(retest_env)
    before = first.read_text()
    assert worst(retest_env) == {"memory": "incomplete", "memory_pmm_outage": "incomplete", "kill_tests": "incomplete"}
    retest_env.ran.clear()
    retest_env.words = {}
    S.retest(retest_env, retest_env.dir)
    assert retest_env.ran == PLAN and len(logs(retest_env)) == 2 and first.read_text() == before
    assert set(worst(retest_env).values()) == {"pass"}


def test_probe_a_fail_in_an_interrupted_attempt_is_not_hidden_by_a_later_pass(retest_env):
    retest_env.words = {("memory", 1): "fail", ("memory", 2): "interrupt"}
    attempt(retest_env, KeyboardInterrupt)
    retest_env.ran.clear()
    retest_env.words = {}
    S.retest(retest_env, retest_env.dir)
    assert worst(retest_env)["memory"] == "fail" and worst(retest_env)["kill_tests"] == "pass"


def test_probe_stale_summary_is_never_an_input(retest_env):
    (retest_env.dir / "retest.json").write_text(json.dumps({"worst": {n: "pass" for n in set(PLAN)}, "runs": []}))
    retest_env.words = {("memory", 1): "fail"}
    S.retest(retest_env, retest_env.dir)
    assert worst(retest_env)["memory"] == "fail"
    (retest_env.dir / "retest.json").write_text("{broken")
    assert S.summarise_retest(retest_env.dir)["worst"]["memory"] == "fail"


def test_probe_the_summary_is_current_as_soon_as_a_verdict_is_known(retest_env, monkeypatch):
    S.retest(retest_env, retest_env.dir)                   # says pass
    retest_env.ran.clear()
    retest_env.words = {("memory", 1): "fail"}
    real = S.append_event

    def append(env, path, event):
        if event["event"] == "evidence":                   # a kill -9 here leaves the summary as it is now
            seen.append(json.loads((retest_env.dir / "retest.json").read_text())["worst"]["memory"])
        return real(env, path, event)
    seen = []
    monkeypatch.setattr(S, "append_event", append)
    S.retest(retest_env, retest_env.dir)
    assert seen[0] == "fail"


@pytest.mark.parametrize("words,expected", [(["pass"] * 3, "pass"), (["pass", "inconclusive", "pass"], "inconclusive"),
                                            (["inconclusive", "fail", "pass"], "fail")])
def test_worst_of_one_attempt(retest_env, words, expected):
    retest_env.words = {("memory", i + 1): w for i, w in enumerate(words)}
    S.retest(retest_env, retest_env.dir)
    assert worst(retest_env)["memory"] == expected and worst(retest_env)["kill_tests"] == "pass"


def test_passes_of_two_incomplete_attempts_do_not_add_up(retest_env):
    for _ in range(2):
        retest_env.ran.clear()
        retest_env.words = {("kill_tests", 1): "interrupt"}
        attempt(retest_env, KeyboardInterrupt)
    assert worst(retest_env)["memory"] == "incomplete"     # three passes each, but no attempt reached its end


def test_probe_code_changed_during_a_run_is_voided_and_stops_the_attempt(retest_env):
    retest_env.words = {("memory", 2): "change pass"}
    attempt(retest_env, SystemExit)
    [log] = logs(retest_env)
    voided = [e for e in events(log) if e["event"] == "voided"]
    assert [(v["name"], v["run"], v["code_after"]) for v in voided] == [("memory", 2, "v2")]
    assert retest_env.ran == ["memory"] * 2 and worst(retest_env)["memory"] == "incomplete"


def test_probe_a_voided_fail_still_counts(retest_env):
    retest_env.words = {("memory", 2): "change fail"}
    attempt(retest_env, SystemExit)
    assert worst(retest_env)["memory"] == "fail"


def test_code_changed_between_runs_stops_the_attempt(retest_env, monkeypatch):
    real = S.append_event

    def append(env, path, event):
        real(env, path, event)
        if event["event"] == "evidence":
            env.code = "v2"
    monkeypatch.setattr(S, "append_event", append)
    attempt(retest_env, SystemExit)
    assert retest_env.ran == ["memory"] and worst(retest_env)["memory"] == "incomplete"


def unknown_code(env, times, after=0):
    calls = []

    def version():
        calls.append(1)
        if after < len(calls) <= after + times:
            raise HostError("host helper did not answer")
        return "v1"
    env.code_version = version
    return calls


def test_an_unknown_code_version_is_asked_three_times_and_stops_before_any_run(retest_env):
    calls = unknown_code(retest_env, 99)
    attempt(retest_env, SystemExit)
    assert len(calls) == 3 and retest_env.ran == []


def test_an_unknown_code_version_that_comes_back_does_not_stop_the_attempt(retest_env):
    unknown_code(retest_env, 2, after=2)                   # after the first run
    S.retest(retest_env, retest_env.dir)
    assert retest_env.ran == PLAN and set(worst(retest_env).values()) == {"pass"}


def test_an_unknown_code_version_after_a_run_stops_but_does_not_void(retest_env):
    retest_env.words = {("memory", 1): "fail"}
    unknown_code(retest_env, 99, after=2)
    attempt(retest_env, SystemExit)
    [log] = logs(retest_env)
    assert not [e for e in events(log) if e["event"] == "voided"] and retest_env.ran == ["memory"]
    assert worst(retest_env)["memory"] == "fail"


def test_a_start_without_a_verdict_is_an_unrecorded_run(retest_env):      # was "incomplete" before fix round 4
    S.retest(retest_env, retest_env.dir)
    [log] = logs(retest_env)
    lines = [e for e in events(log) if not (e["event"] == "verdict" and e["name"] == "memory" and e["run"] == 2)]
    log.write_text("".join(json.dumps(e) + "\n" for e in lines))
    assert S.summarise_retest(retest_env.dir)["worst"]["memory"] == "unrecorded"


@pytest.mark.parametrize("torn", ['{"event": "verd', '{"event": "verdict", "name": "memory", "run": 1, "result": "pa', "[1", "[1]", "\x00"])
def test_a_torn_last_line_does_not_break_reading(retest_env, torn):
    retest_env.words = {("memory", 1): "fail"}
    S.retest(retest_env, retest_env.dir)
    [log] = logs(retest_env)
    log.write_text(log.read_text() + torn)
    assert S.summarise_retest(retest_env.dir)["worst"]["memory"] == "fail"


def test_an_event_after_a_torn_line_is_still_readable(retest_env):
    log = retest_env.dir / "retest-x.jsonl"
    log.write_text('{"event": "verd')
    S.append_event(retest_env, log, {"event": "verdict", "name": "memory", "run": 1, "result": "fail", "code": "v1"})
    assert S.summarise_retest(retest_env.dir)["worst"]["memory"] == "fail"


@pytest.mark.parametrize("word", ["fail", "pass"])
def test_probe_a_secret_in_the_evidence_never_reaches_a_file(retest_env, word):
    retest_env.evidence, retest_env.words = {"x": "hunter2"}, {("memory", 1): word}
    S.retest(retest_env, retest_env.dir)
    assert not any("hunter2" in f.read_text() for f in retest_env.dir.iterdir())
    assert worst(retest_env)["memory"] == ("fail" if word == "fail" else "incomplete")


@pytest.mark.parametrize("word", ["fail", "pass"])
def test_probe_a_full_disk_at_the_evidence_keeps_a_fail_and_gives_no_pass(retest_env, monkeypatch, word):
    retest_env.words = {("memory", 1): word}
    real = S.append_event

    def append(env, path, event):
        if event["event"] == "evidence":
            raise OSError(28, "No space left on device")
        return real(env, path, event)
    monkeypatch.setattr(S, "append_event", append)
    attempt(retest_env, OSError)
    assert S.summarise_retest(retest_env.dir)["worst"]["memory"] == ("fail" if word == "fail" else "incomplete")


def test_a_summary_that_cannot_be_written_does_not_stop_the_attempt(retest_env, monkeypatch):
    monkeypatch.setattr(S, "write_doc", lambda *a: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    S.retest(retest_env, retest_env.dir)
    assert retest_env.ran == PLAN and set(S.summarise_retest(retest_env.dir)["worst"].values()) == {"pass"}


def test_the_log_holds_no_uuid(retest_env):
    retest_env.evidence = {f"job_{U1}": 1}
    S.retest(retest_env, retest_env.dir)
    assert not any(U1 in f.read_text() for f in retest_env.dir.iterdir())


@pytest.mark.parametrize("word", [None, "passed", ""])
def test_an_unknown_word_is_no_pass(retest_env, word):
    S.retest(retest_env, retest_env.dir)
    [log] = logs(retest_env)
    log.write_text("".join(json.dumps({**e, "result": word} if e["event"] == "verdict" else e) + "\n" for e in events(log)))
    assert S.summarise_retest(retest_env.dir)["worst"]["memory"] == "incomplete"


def test_quick_remembers_the_word_before_printing(tmp_path, env, monkeypatch):
    def bad(e):
        return {"name": "x", "result": "fail", "evidence": {}}

    def broken(*a, **k):
        raise BrokenPipeError
    monkeypatch.setattr("builtins.print", broken)
    with pytest.raises(BrokenPipeError):
        S.quick(env, [bad], tmp_path / "q.json")
    monkeypatch.undo()
    assert json.loads(S.verdicts_path(tmp_path / "q.json").read_text())[0]["result"] == "fail"


# B. errors after the fault still look at the burst

@pytest.mark.parametrize("ends,verdict", [(True, "inconclusive"), (False, "fail")])
def test_probe_server_start_failure_still_judges_the_end_of_the_burst(tmp_path, ends, verdict):
    from spike.killcase import run_case
    env = KillEnv(tmp_path)
    env.start_fails = True
    env.expire_s = 150 if ends else None
    case = run_case(env, "server")
    assert case["error"] and case["end_reason"] == ("expired" if ends else "did not end in time")
    assert case["last_sample_overrun_s"] is not None and S.judge_case(case) == verdict


@pytest.mark.parametrize("ends,verdict", [(True, "inconclusive"), (False, "fail")])
def test_probe_mysql_not_back_still_judges_the_end_of_the_burst(tmp_path, ends, verdict):
    from spike.killcase import run_case

    class Gone(KillEnv):
        def root(self, sql):
            if any(w[:2] == ("mysql", "kill") for w in self.host_calls):
                raise OSError("connection refused")
            return [("Uptime", "500")]
    env = Gone(tmp_path)
    env.expire_s = 60 if ends else None
    case = run_case(env, "mysql")
    assert "did not come back" in case["error"] and S.judge_case(case) == verdict
    assert case["last_sample_overrun_s"] is not None


def test_probe_a_fault_that_was_refused_still_judges_the_end_of_the_burst(tmp_path):
    from spike.killcase import run_case

    class Refused(KillEnv):
        def host(self, *words, **k):
            if words[:2] == ("mysql", "kill"):
                raise HostError("refused")
            return super().host(*words, **k)

        def root(self, sql):
            return [("Uptime", "500")]
    case = run_case(Refused(tmp_path), "mysql")
    assert "refused" in case["error"] and S.judge_case(case) == "fail"   # never ended


def test_an_exporter_that_was_not_found_is_not_a_confirmed_fault(tmp_path):
    from spike.killcase import run_case
    env = KillEnv(tmp_path)
    env.expire_s = 60
    asked = []

    def pid(name):
        if name == "vmagent":
            return 184
        asked.append(1)
        return None if len(asked) == 1 else 173
    env.pmm_client_process = pid
    case = run_case(env, "exporter")
    assert case["fault_confirmed"] is False and "not identified" in case["error"]


# C. an observed fail wins over the preconditions

def test_probe_renamed_fail_wins_over_a_burst_without_samples(env):
    env.names, env.up_samples = ["mysql_up"], 0
    assert S.renamed_series(env)["result"] == "fail"


def test_probe_headroom_fail_wins_over_missing_attempts(env, monkeypatch):
    env.begin_error = RuntimeError("1 free connections, a burst needs 4")
    monkeypatch.setattr(S, "sorted", lambda v: sorted(v)[:60], raising=False)
    assert S.headroom(env)["result"] == "fail"


def test_probe_db_time_timeout_does_not_hide_measured_bad_pairs(env, monkeypatch):
    env.burst_rate = 0.06
    real, calls = S._truth_arm, []

    def arm(e, i):
        calls.append(i)
        if len(calls) == 4:
            raise S.ScenarioTimeout("limit")
        return real(e, i)
    monkeypatch.setattr(S, "_truth_arm", arm)
    r = S.db_time_estimate(env)
    assert r["result"] == "fail" and "limit" in json.dumps(r["evidence"])


def test_db_time_timeout_without_a_determined_fail_is_a_timeout(env, monkeypatch):
    def arm(e, i):
        raise S.ScenarioTimeout("limit")
    monkeypatch.setattr(S, "_truth_arm", arm)
    with pytest.raises(S.ScenarioTimeout):
        S.db_time_estimate(env)


# D. minors

@pytest.mark.parametrize("seen", [{"leftover_processes": [7]}, {"end_reason": "did not end in time"}, {"scrapes_resumed": False}])
def test_a_malformed_case_with_an_observed_fail_stays_a_fail(env, seen):
    def run(e, name):
        return {"case": name, "overrun_s": "soon", **seen} if name == "server" else good_case(name)
    assert S.kill_tests(env, run_case=run)["result"] == "fail"


def test_a_malformed_number_never_passes():
    assert S.judge_case({**good_case("exporter"), "overrun_s": "soon"}) == "inconclusive"


class ErrorEnv(KillEnv):
    """The controller writes "error" some seconds into the burst; with or without closing the burst first."""
    clean, error_after = True, 20

    def sleep(self, s):
        super().sleep(s)
        if self.popen and self.error_after is not None and self.wall() >= self.began + self.error_after:
            self.error_after = None
            if self.clean:
                self.all_gone()
            with open(self.state, "a") as f:
                f.write(json.dumps({"event": "error", "error": "RuntimeError: x", "wall": self.wall()}) + "\n")


def test_a_controller_error_after_a_clean_close_is_inconclusive(tmp_path):
    from spike.killcase import run_case
    case = run_case(ErrorEnv(tmp_path), "exporter")
    assert "RuntimeError: x" in case["error"] and S.judge_case(case) == "inconclusive"


@pytest.mark.parametrize("change", [{"clean": False}, {"error_after": 80}])
def test_a_controller_error_with_a_burst_past_its_limit_is_a_fail(tmp_path, change):
    from spike.killcase import run_case
    env = ErrorEnv(tmp_path)
    for k, v in change.items():
        setattr(env, k, v)
    assert S.judge_case(run_case(env, "exporter")) == "fail"


def test_quick_pass_without_its_evidence_is_no_pass(tmp_path, env):
    def leaky(e):
        return {"name": "x", "result": "pass", "evidence": {"x": "hunter2"}}
    out = tmp_path / "q.json"
    S.quick(env, [leaky], out)
    [entry] = json.loads(out.read_text())["scenarios"]
    assert entry["result"] == "inconclusive" and "hunter2" not in out.read_text()


def test_probe_a_case_that_cannot_be_judged_at_all_does_not_discard_the_fails_of_others(env):
    def run(e, name):
        return None if name == "server" else {**good_case(name), **({"overrun_s": 30.0} if name == "tool" else {})}
    r = S.kill_tests(env, run_case=run)
    assert r["result"] == "fail" and r["evidence"]["cases"][-1]["verdict"] == "inconclusive"


# --- fix round 4: a verdict that cannot be stored is never replaced by another word ---

ENOSPC = OSError(28, "No space left on device")


def failing_append(monkeypatch, exc, kind="verdict", always=False):
    """The first append of `kind` raises before anything is written; with always, every append after it too."""
    real, state = S.append_event, {"broken": False}

    def append(env, path, event):
        if state["broken"] and always or event["event"] == kind and not state.get("done"):
            state["broken"] = state["done"] = True
            raise exc
        return real(env, path, event)
    monkeypatch.setattr(S, "append_event", append)


@pytest.fixture
def keep_fakes(retest_env, monkeypatch):
    """monkeypatch.undo() in a test would also undo retest_env's scenarios; this puts them back."""
    fakes = dict(S.SCENARIOS)

    def again():
        monkeypatch.undo()
        monkeypatch.setattr(S, "SCENARIOS", fakes)
        retest_env.ran.clear()
        retest_env.words = {}
        S.retest(retest_env, retest_env.dir)
        assert retest_env.ran == PLAN
    return again


@pytest.mark.parametrize("exc", [ENOSPC, ValueError("evidence contains a lab password; refusing to write it")],
                         ids=["oserror_once", "valueerror_from_scrub"])
def test_probe_a_fail_whose_verdict_cannot_be_written_once_is_never_rewritten(retest_env, monkeypatch, capsys, keep_fakes, exc):
    retest_env.words = {("memory", 1): "fail"}
    failing_append(monkeypatch, exc)
    with pytest.raises(S.VerdictLost):
        S.retest(retest_env, retest_env.dir)
    [log] = logs(retest_env)
    assert retest_env.ran == ["memory"]                    # the attempt ended there
    assert [e["event"] for e in events(log)] == ["start", "verdict_lost"]
    assert events(log)[1]["lost"] == "fail" and "inconclusive" not in log.read_text()
    assert "memory: fail" in capsys.readouterr().err
    assert "load_stop" in [w[0] for w in retest_env.host_calls]          # cleaned up all the same
    assert worst(retest_env)["memory"] == "unrecorded"
    keep_fakes()                                           # a later clean attempt
    assert worst(retest_env) == {"memory": "unrecorded", "memory_pmm_outage": "pass", "kill_tests": "pass"}
    assert S.summarise_retest(retest_env.dir)["unrecorded"] == [{"log": log.name, "name": "memory", "run": 1}]


def test_probe_a_fail_that_can_never_be_written_leaves_a_start_that_blocks_a_pass(retest_env, monkeypatch, capsys, keep_fakes):
    retest_env.words = {("memory", 1): "fail"}
    failing_append(monkeypatch, ENOSPC, always=True)
    with pytest.raises(S.VerdictLost):
        S.retest(retest_env, retest_env.dir)
    [log] = logs(retest_env)
    assert [e["event"] for e in events(log)] == ["start"] and "memory: fail" in capsys.readouterr().err
    keep_fakes()
    assert worst(retest_env)["memory"] == "unrecorded" and worst(retest_env)["kill_tests"] == "pass"


def test_probe_a_fail_that_reached_the_file_before_the_error_counts_as_fail(retest_env, monkeypatch, keep_fakes):
    retest_env.words = {("memory", 1): "fail"}
    real, calls = S.os.fsync, []

    def fsync(fd):
        calls.append(fd)
        if len(calls) == 2:                                # start, then the verdict
            raise OSError(5, "Input/output error")
        return real(fd)
    monkeypatch.setattr(S.os, "fsync", fsync)
    with pytest.raises(S.VerdictLost):
        S.retest(retest_env, retest_env.dir)
    keep_fakes()
    assert worst(retest_env)["memory"] == "fail"


@pytest.mark.parametrize("word", ["pass", "inconclusive"])
def test_any_other_word_that_cannot_be_written_ends_the_attempt_and_blocks_a_pass(retest_env, monkeypatch, capsys, keep_fakes, word):
    retest_env.words = {("memory", 1): word}
    failing_append(monkeypatch, ENOSPC)
    with pytest.raises(S.VerdictLost):
        S.retest(retest_env, retest_env.dir)
    assert f"memory: {word}" in capsys.readouterr().err and retest_env.ran == ["memory"]
    keep_fakes()
    assert worst(retest_env)["memory"] == "unrecorded"


def test_probe_ctrl_c_while_the_fail_is_being_written_is_a_lost_verdict_not_an_interruption(retest_env, monkeypatch, keep_fakes):
    retest_env.words = {("memory", 1): "fail"}
    failing_append(monkeypatch, KeyboardInterrupt())
    with pytest.raises(S.VerdictLost):
        S.retest(retest_env, retest_env.dir)
    assert "interrupted" not in [e["event"] for e in events(logs(retest_env)[0])]
    keep_fakes()
    assert worst(retest_env)["memory"] == "unrecorded"


def test_an_interrupted_run_is_marked_and_does_not_block_a_later_complete_attempt(retest_env, keep_fakes):
    retest_env.words = {("memory", 2): "interrupt"}
    attempt(retest_env, KeyboardInterrupt)
    [log] = logs(retest_env)
    last = events(log)[-1]
    assert (last["event"], last["name"], last["run"], last["error"]) == ("interrupted", "memory", 2, "KeyboardInterrupt")
    assert worst(retest_env)["memory"] == "incomplete"
    keep_fakes()
    assert set(worst(retest_env).values()) == {"pass"} and S.summarise_retest(retest_env.dir)["unrecorded"] == []


def test_a_terminated_run_is_marked_as_interrupted(retest_env, keep_fakes):
    def terminated(e):
        S.os.kill(S.os.getpid(), S.signal.SIGTERM)
        raise AssertionError("SIGTERM did not end the scenario")
    terminated.__name__ = "memory"
    before = S.signal.getsignal(S.signal.SIGTERM)
    S.SCENARIOS["memory"] = terminated
    with pytest.raises(SystemExit):
        S.retest(retest_env, retest_env.dir)
    assert events(logs(retest_env)[0])[-1]["event"] == "interrupted" and S.signal.getsignal(S.signal.SIGTERM) == before
    assert "load_stop" in [w[0] for w in retest_env.host_calls]


def test_an_interruption_that_cannot_be_marked_blocks_a_pass(retest_env, monkeypatch, keep_fakes):
    retest_env.words = {("memory", 1): "interrupt"}
    failing_append(monkeypatch, ENOSPC, kind="interrupted")
    attempt(retest_env, KeyboardInterrupt)
    keep_fakes()
    assert worst(retest_env)["memory"] == "unrecorded"     # same log as a kill -9 or a lost verdict: read as the worse


def test_an_interruption_mark_of_another_run_excuses_nothing(retest_env):
    log = retest_env.dir / "retest-x.jsonl"
    for event in ({"event": "start", "name": "memory", "run": 1}, {"event": "interrupted", "name": "memory", "run": 2},
                  {"event": "interrupted", "name": "kill_tests", "run": 1}):
        S.append_event(retest_env, log, event)
    assert S.summarise_retest(retest_env.dir)["worst"]["memory"] == "unrecorded"


def test_a_fail_outranks_an_unrecorded_run(retest_env):
    log = retest_env.dir / "retest-x.jsonl"
    for event in ({"event": "start", "name": "memory", "run": 1},
                  {"event": "verdict", "name": "memory", "run": 1, "result": "fail"}, {"event": "start", "name": "memory", "run": 2}):
        S.append_event(retest_env, log, event)
    assert S.summarise_retest(retest_env.dir)["worst"]["memory"] == "fail"


def test_run_one_tells_a_fail_once_and_no_other_word_when_telling_fails(env, capsys):
    told = []

    def known(word):
        told.append(word)
        raise ENOSPC

    def bad(e):
        return {"name": "x", "result": "fail", "evidence": {}}
    with pytest.raises(S.VerdictLost) as caught:
        S.run_one(env, bad, known)
    assert told == ["fail"] and caught.value.__cause__ is ENOSPC and "bad: fail" in capsys.readouterr().err
    assert "load_stop" in [w[0] for w in env.host_calls]


def test_a_stderr_that_is_gone_does_not_replace_the_lost_verdict(env, monkeypatch):
    def known(word):
        raise ENOSPC

    def bad(e):
        return {"name": "x", "result": "fail", "evidence": {}}

    def broken(*a, **k):
        raise BrokenPipeError
    monkeypatch.setattr("builtins.print", broken)
    with pytest.raises(S.VerdictLost):
        S.run_one(env, bad, known)


def test_a_lost_verdict_is_not_an_exception_a_scenario_wrapper_can_swallow():
    assert not issubclass(S.VerdictLost, Exception)


@pytest.mark.parametrize("word", ["fail", "pass"])
def test_quick_shows_a_word_it_cannot_remember_and_still_tries_the_document(tmp_path, env, monkeypatch, capsys, word):
    def scenario(e):
        return {"name": "x", "result": word, "evidence": {}}
    monkeypatch.setattr(S, "remember", lambda *a: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    out = tmp_path / "q.json"
    with pytest.raises(S.VerdictLost):
        S.quick(env, [scenario, scenario], out)
    assert f"x: {word}" in capsys.readouterr().err
    [entry] = json.loads(out.read_text())["scenarios"]     # one: quick stopped after the first
    assert entry["result"] == word and "previous_runs" not in entry


def test_quick_that_can_write_nothing_shows_the_fail_and_stops(tmp_path, env, monkeypatch, capsys):
    def bad(e):
        return {"name": "x", "result": "fail", "evidence": {}}
    monkeypatch.setattr(S, "write_doc", lambda *a: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    with pytest.raises(S.VerdictLost):
        S.quick(env, [bad], tmp_path / "q.json")
    assert "x: fail" in capsys.readouterr().err and not (tmp_path / "q.json").exists()


# ---- task 6c: kill tests start from a restarted pmm-client ---------------------------

class Recorder:
    """A run_case that notes what ran, with a lab that turns unhealthy after the case named in `break_after`."""

    def __init__(self, env, break_after=None, **override):
        self.env, self.ran, self.override, self.bad = env, [], override, False
        env.expected_jobs = lambda: {JOB, "missing_hr"} if self.bad else {JOB}
        self.break_after = break_after

    def __call__(self, env, name):
        self.ran.append(name)
        if name == self.break_after:
            self.bad = True
        return {**good_case(name), **self.override.get(name, {})}


def test_kill_tests_restart_the_client_once_before_the_first_case(env):
    run = Recorder(env)
    r = S.kill_tests(env, run_case=run)
    assert env.host_calls[:1] == [("agent", "restart")] and env.host_calls.count(("agent", "restart")) == 1
    assert r["result"] == "pass" and run.ran == S.KILL_CASES
    ev = r["evidence"]
    assert ev["agent_restarted_wall"] >= T0 and ev["agent_restart_wait_s"] >= 0


def test_kill_tests_run_no_case_when_the_restart_fails(env):
    env.host_error = HostError("docker said no")
    run = Recorder(env)
    r = S.kill_tests(env, run_case=run)
    assert r["result"] == "inconclusive" and run.ran == [] and "docker said no" in r["evidence"]["reason"]


def test_kill_tests_run_no_case_when_the_lab_is_unhealthy_after_the_restart(env):
    run = Recorder(env)
    run.bad = True
    r = S.kill_tests(env, run_case=run)
    assert r["result"] == "inconclusive" and run.ran == []
    assert "missing_hr" in json.dumps(r["evidence"]["health_after_restart"]) and "not healthy" in r["evidence"]["reason"]


def test_kill_tests_run_no_case_when_the_exporter_is_missing_after_the_restart(env):
    env.pmm_client_process = lambda name: None if name == "mysqld_exporter" else 184
    run = Recorder(env)
    r = S.kill_tests(env, run_case=run)
    assert r["result"] == "inconclusive" and run.ran == [] and "mysqld_exporter" in r["evidence"]["reason"]


def test_kill_tests_wait_for_a_window_that_began_after_the_restart(env):
    seen = []
    real = S.wait_healthy
    S.wait_healthy, restore = (lambda e, **k: (seen.append(k), real(e, **k))[1]), real
    try:
        S.kill_tests(env, run_case=Recorder(env))
    finally:
        S.wait_healthy = restore
    assert seen[0]["since"] >= T0 and seen[0]["timeout"] == 300


def test_a_case_whose_lab_is_unhealthy_is_not_run(env):
    run = Recorder(env, break_after="tool")
    r = S.kill_tests(env, run_case=run)
    cases = r["evidence"]["cases"]
    assert run.ran == ["tool"] and r["result"] == "inconclusive"
    assert cases[1]["verdict"] == "inconclusive" and cases[1]["reason"] == "lab unhealthy before the case"
    assert "missing_hr" in json.dumps(cases[1]["detail"])


def test_a_case_without_an_exporter_process_is_not_run(env):
    run = Recorder(env)
    calls = []

    def pid(name):
        calls.append(name)
        return None if name == "mysqld_exporter" and len(run.ran) == 1 else 184
    env.pmm_client_process = pid
    r = S.kill_tests(env, run_case=run)
    assert run.ran == ["tool"] and r["evidence"]["cases"][1]["reason"] == "lab unhealthy before the case"


def test_a_fail_of_an_earlier_case_stays_when_a_later_precondition_fails(env):
    run = Recorder(env, break_after="tool", tool={"overrun_s": 20.0})
    r = S.kill_tests(env, run_case=run)
    assert r["result"] == "fail" and run.ran == ["tool"]


def test_exporter_fault_is_not_confirmed_when_no_exporter_is_found_afterwards(tmp_path):
    from spike.killcase import run_case
    env = KillEnv(tmp_path)
    env.expire_s = 60
    asked = []

    def pid(name):
        if name == "vmagent":
            return 184
        asked.append(1)
        return 173 if len(asked) == 1 else None
    env.pmm_client_process = pid
    case = run_case(env, "exporter")
    assert case["exporter_pid_killed"] == 173 and case["exporter_pid_after"] is None
    assert case["fault_confirmed"] is False and S.judge_case(case) == "inconclusive"


# retest names

def test_retest_with_names_runs_only_those(retest_env):
    S.retest(retest_env, retest_env.dir, names=["kill_tests"])
    assert retest_env.ran == ["kill_tests"] * 3
    [log] = logs(retest_env)
    assert {e["name"] for e in events(log) if "name" in e} == {"kill_tests"} and events(log)[-1]["event"] == "end"


def test_retest_names_keep_the_fixed_order(retest_env):
    S.retest(retest_env, retest_env.dir, names=["kill_tests", "memory"])
    assert retest_env.ran == ["memory"] * 3 + ["kill_tests"] * 3


def test_retest_with_an_unknown_name_writes_nothing(retest_env):
    with pytest.raises(SystemExit, match="bogus"):
        S.retest(retest_env, retest_env.dir, names=["kill_tests", "bogus"])
    assert logs(retest_env) == [] and retest_env.ran == []


def test_main_retest_passes_names_and_refuses_unknown_ones_before_anything_exists(monkeypatch, tmp_path):
    def no_env():
        raise AssertionError("an Env was made")
    monkeypatch.setattr(S, "Env", no_env)
    with pytest.raises(SystemExit, match="nope"):
        S.main(["retest", "nope"])
    got = []
    monkeypatch.setattr(S, "Env", lambda: "env")
    monkeypatch.setattr(S, "retest", lambda env, d, names=None: got.append(names))
    S.main(["retest", "kill_tests"])
    S.main(["retest"])
    assert got == [["kill_tests"], []]


# by_code

def write_log(directory, stamp, code, words, end=True):
    """words: {name: [verdict of run 1..3]}; one complete attempt of `code` over those names."""
    lines = []
    for name in S.RETEST_ORDER:
        for run, word in enumerate(words.get(name, []), 1):
            lines += [{"event": "start", "name": name, "run": run, "code": code},
                      {"event": "verdict", "name": name, "run": run, "result": word, "code": code},
                      {"event": "evidence", "name": name, "run": run}]
    if end:
        lines.append({"event": "end"})
    (directory / f"retest-{stamp}.jsonl").write_text("".join(f"\n{json.dumps(e)}\n" for e in lines))


ALL3 = {n: ["pass"] * 3 for n in S.RETEST_ORDER}


def test_an_old_fail_stays_in_worst_while_the_new_code_has_its_own_group(tmp_path):
    write_log(tmp_path, "1", "old", {**ALL3, "kill_tests": ["pass", "fail", "pass"]})
    write_log(tmp_path, "2", "new", ALL3)
    s = S.summarise_retest(tmp_path)
    assert s["worst"]["kill_tests"] == "fail"
    assert s["by_code"]["new"] == {"memory": "pass", "memory_pmm_outage": "pass", "kill_tests": "pass"}
    assert s["by_code"]["old"]["kill_tests"] == "fail" and s["by_code"]["old"]["memory"] == "pass"


def test_a_scenario_left_out_of_an_attempt_has_no_entry_in_its_group(tmp_path):
    write_log(tmp_path, "1", "old", ALL3)
    write_log(tmp_path, "2", "new", {"kill_tests": ["pass"] * 3})
    s = S.summarise_retest(tmp_path)
    assert s["by_code"]["new"] == {"kill_tests": "pass"}
    assert s["worst"]["memory"] == "pass"                      # the old attempt still proves it, unchanged


@pytest.mark.parametrize("words,expected", [(["pass", "pass"], "incomplete"), (["pass", "inconclusive", "pass"], "inconclusive"),
                                            (["pass", "pass", "fail"], "fail")])
def test_by_code_follows_the_rules_of_worst_inside_a_group(tmp_path, words, expected):
    write_log(tmp_path, "1", "c1", {"kill_tests": words}, end=len(words) == 3)
    assert S.summarise_retest(tmp_path)["by_code"]["c1"] == {"kill_tests": expected}


def test_by_code_marks_a_run_without_an_outcome_as_unrecorded(tmp_path):
    (tmp_path / "retest-1.jsonl").write_text("\n" + json.dumps({"event": "start", "name": "memory", "run": 1, "code": "c1"}) + "\n")
    assert S.summarise_retest(tmp_path)["by_code"]["c1"] == {"memory": "unrecorded"}


def test_the_passes_of_one_code_do_not_complete_another_codes_attempt(tmp_path):
    write_log(tmp_path, "1", "c1", {"kill_tests": ["pass", "pass"]}, end=False)
    write_log(tmp_path, "2", "c2", {"kill_tests": ["pass"]}, end=False)
    s = S.summarise_retest(tmp_path)
    assert s["by_code"]["c1"]["kill_tests"] == "incomplete" and s["by_code"]["c2"]["kill_tests"] == "incomplete"


def test_run_one_takes_an_explicit_time_limit(env, monkeypatch):
    used = {}

    class Limit:
        def __init__(self, s):
            used["s"] = s

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(S, "time_limit", Limit)

    def ok(e):
        return S.result("ok", "pass")
    S.run_one(env, ok, limit=4321)
    assert used["s"] == 4321
