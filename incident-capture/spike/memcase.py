"""Memory of the burst vmagent over a real 5 min burst, with PMM reachable and with a 2 min PMM Server outage."""
import math

from spike.burst import INTERVAL_S
from spike.common import (BURST_KIND, MIB, PMM_LAG_S, ScenarioTimeout, _host_ok, _short_health, load_alive, load_start, percentile, result,
                          soften, wait_healthy)

MEMORY_PASS = 64 * MIB                 # spec 11 (stage 1)
MEMORY_FAIL = 128 * MIB
BURST_S = 300
OUTAGE_AT_S, OUTAGE_S = 60, 120
MIN_OUTAGE_S = 100                     # between the first and the last confirmed "down"
START_BY_S = 235                       # the server must come back with enough of the 300 s burst left to see data again
# Share of the expected burst samples that PMM must hold. One scrape may fall off either end of the window and a few
# may be lost when PMM Server goes away; a burst that mostly did not scrape or send must not pass on low memory.
SAMPLE_SHARE = 0.95
EDGE_S = 5                             # around an outage: samples in flight when the server goes away or comes back
LINGER_S = 15                          # the idle vmagent may still send what it queued; its memory still counts


def judge_rss(max_bytes):
    if max_bytes < MEMORY_PASS:
        return "pass"
    return "inconclusive" if max_bytes <= MEMORY_FAIL else "fail"


class _Run:
    """One burst: ticks, memory readings, and the planned outage."""

    def __init__(self, env, tool, outage):
        self.env, self.tool, self.outage = env, tool, outage
        self.rss, self.anon, self.hwm, self.stops, self.unreadable = [], [], [], [], []
        self.checks, self.next_check = [], 0.0             # (wall time, answer) between the stop and the start
        self.server = {"stopped": False, "started": False, "stop_wall": None, "back_wall": None, "stop_ok": None,
                       "start_ok": None}
        self.final_hwm, self.burst_readings, self.began_wall = None, 0, None
        self.errors, self.timed_out = [], None

    def step(self):
        reason = self.tool.tick()
        if reason:
            self.stops.append([self.env.wall(), reason])
        try:
            self.rss.append(self.tool.rss())
            mem = self.tool.memory()
            self.anon.append(mem["RssAnon"])
            self.hwm.append(mem["VmHWM"])
        except Exception as exc:                           # noqa: BLE001 - a dying process; reported
            self.unreadable.append(f"{type(exc).__name__}: {exc}")

    def _host(self, *words):
        return _host_ok(self.env, *words, timeout=90, pump=self.step)

    def guard(self, what, fn, default=None):
        """An error or timeout is kept for later; it must not take back a fail that was already seen."""
        try:
            return fn()
        except (Exception, ScenarioTimeout) as exc:        # noqa: BLE001 - recorded, raised again without a fail
            self.errors.append(f"{what}: {type(exc).__name__}: {exc}")
            if isinstance(exc, ScenarioTimeout):
                self.timed_out = exc
            return default

    @property
    def downs(self):
        return [wall for wall, state in self.checks if state == "down"]

    @property
    def confirmed_outage_s(self):
        return self.downs[-1] - self.downs[0] if self.downs else 0.0

    def _outage(self, began):
        server = self.server
        if self.env.now() - began >= OUTAGE_AT_S and not server["stopped"]:
            server["stopped"], server["stop_wall"] = True, self.env.wall()
            server["stop_ok"], server["stop_reply"] = self._host("server", "stop")
        if not server["stopped"] or server["back_wall"]:
            return
        late = self.env.now() - began >= START_BY_S
        if self.env.now() >= self.next_check or late and not server["started"]:
            self.next_check = self.env.now() + 5
            self._check(late)

    def _check(self, late):
        state, server = self.env.answers(), self.server
        if server["started"]:
            server["back_wall"] = self.env.wall() if state == "up" else None
            return
        self.checks.append((self.env.wall(), state))
        if late or self.confirmed_outage_s >= OUTAGE_S:
            server["started"], server["start_wall"] = True, self.env.wall()
            server["start_ok"], server["start_reply"] = self._host("server", "start")

    def burst(self):
        self.began_wall = self.env.wall()
        self.tool.begin(BURST_KIND, BURST_S)
        began = self.env.now()
        while not self.stops and self.env.now() < began + BURST_S + 6:
            start = self.env.now()
            if self.outage:
                self._outage(began)
            if not self.stops:
                self.step()
            self.burst_readings = len(self.rss)
            self.env.sleep(max(0.0, 1.0 - (self.env.now() - start)))

    def linger(self):
        end = self.env.now() + LINGER_S
        while self.env.now() < end:
            self.step()
            self.env.sleep(1)

    def read_final(self):
        self.final_hwm = self.tool.memory()["VmHWM"]

    @property
    def reasons(self):
        return [r for _, r in self.stops]


def _count(env, start, end):
    """Successful burst scrapes that PMM holds in [start, end), against what a 2 s burst must leave there."""
    expected = int((end - start) / INTERVAL_S[BURST_KIND] + 0.5)
    stamps = {t for _, ts, vs in env.export("atc_burst_up", start, end) for t, v in zip(ts, vs)
              if v == 1.0 and start * 1000 <= t < end * 1000}
    return {"got": len(stamps), "expected": expected, "needed": math.ceil(SAMPLE_SHARE * expected)}


def _sample_counts(env, run):
    end = run.began_wall + BURST_S
    if not run.outage:
        return {"all": _count(env, run.began_wall, end)}
    server, counts = run.server, {}
    if server["stop_wall"]:
        counts["before"] = _count(env, run.began_wall, server["stop_wall"] - EDGE_S)
    if server["back_wall"] and end - server["back_wall"] > 4 * EDGE_S:
        counts["after"] = _count(env, server["back_wall"] + EDGE_S, end)
    return counts


def _wait_server(env, timeout=240):
    deadline = env.now() + timeout
    while env.now() < deadline:
        if env.answers() == "up":
            return True
        env.sleep(5)
    return False


def _recovery(env, run):
    """After an outage: is the server back, and are PMM's client scrapes complete again?"""
    ok, text = _host_ok(env, "server", "start", timeout=90)
    back = _wait_server(env)
    out = {"server_back": back, "final_start": text, "final_start_ok": ok}
    healthy, detail = None, {"error": "server not back"}
    if back:
        healthy, detail, _ = wait_healthy(env, since=env.wall(), timeout=300)
        healthy = healthy if "jobs" in detail else None    # None: PMM could not be asked
    return out, healthy, detail


def _problems(run, counts, load_ok, load_text, recovery, resumed):
    """Everything that keeps this run from proving a pass."""
    found = list(run.errors)
    if run.reasons[:1] != ["expired"] or run.burst_readings < BURST_S - 10:
        found.append(f"burst did not run its full length: {run.reasons or 'no end seen'}, {run.burst_readings} readings")
    if not load_ok:
        found.append(f"load was not running at the end: {load_text}")
    if not run.hwm or run.final_hwm is None:
        found.append("VmHWM could not be read")
    for part in (("before", "after") if run.outage else ("all",)):
        c = counts.get(part)
        if c is None or c["got"] < c["needed"]:
            found.append(f"burst samples in PMM ({part}): {c}")
    return found + (_outage_problems(run, recovery, resumed) if run.outage else [])


def _outage_problems(run, recovery, resumed):
    found, server = [], run.server
    for step in ("stop", "start"):
        if server[f"{step}_ok"] is not True:
            found.append(f"server {step} did not report ok: {server.get(step + '_reply')}")
    if not run.checks or len(run.downs) < len(run.checks):
        found.append(f"PMM Server was not down at every check: {len(run.downs)} of {len(run.checks)}")
    if run.confirmed_outage_s < MIN_OUTAGE_S:
        found.append(f"confirmed outage of {run.confirmed_outage_s:.0f} s, {MIN_OUTAGE_S} needed")
    if not recovery["server_back"]:
        found.append("PMM Server did not come back")
    if resumed is None:
        found.append("PMM client scrapes could not be checked after the outage")
    return found


def _evidence(run, load_text):
    peak, hwm = max(run.rss, default=0), max(run.hwm + [run.final_hwm or 0])
    return max(peak, hwm), dict(
        samples=len(run.rss), peak_rss_mib=round(peak / MIB, 1), vmhwm_mib=round(hwm / MIB, 1),
        p50_rss_mib=round(percentile(run.rss, 50) / MIB, 1) if run.rss else None,
        peak_rssanon_mib=round(max(run.anon) / MIB, 1) if run.anon else None, stops=run.stops,
        unreadable=run.unreadable[:5], burst_seconds=BURST_S, load=load_text, interval_s=INTERVAL_S[BURST_KIND],
        thresholds_mib=[64, 128], min_free_during_burst=run.tool.min_free, sample_share_needed=SAMPLE_SHARE,
        measured="larger of sampled VmRSS and VmHWM of the vmagent process, file-backed pages included")


def _memory_run(env, name, outage):
    ok, load_text = load_start(env, 70)
    if not ok:
        return result(name, "inconclusive", reason=f"load did not start: {load_text}", load=load_text)
    run = _Run(env, env.new_tool("/tmp/atc-memory" + ("-outage" if outage else ""), 19010 + int(outage)), outage)
    run.guard("burst", run.burst)
    if not run.errors:
        run.guard("after the burst", run.linger)
    run.guard("VmHWM", run.read_final)
    alive, alive_text = run.guard("load", lambda: load_alive(env), (False, "unknown"))
    run.guard("close", run.tool.close)
    return _judge(env, name, run, load_text, (alive, alive_text), *_afterwards(env, run))


def _afterwards(env, run):
    """Recovery and what PMM holds. After a timeout only the server is started; nothing waits without a limit."""
    none = ({"server_back": False}, None, {"error": "not checked"})
    if run.timed_out:
        if run.outage:
            run.guard("server start", lambda: _host_ok(env, "server", "start", timeout=90))
        return none, {}
    recovery = run.guard("recovery", lambda: _recovery(env, run), none) if run.outage else none
    run.guard("wait", lambda: env.sleep(PMM_LAG_S + 15))
    return recovery, run.guard("sample count", lambda: _sample_counts(env, run), {})


def _judge(env, name, run, load_text, load_end, recovery, counts):
    """An observed fail always wins over any error, timeout or missing precondition, so fails come first."""
    back, resumed, detail = recovery
    worst, evidence = _evidence(run, load_text)
    evidence.update(burst_samples_in_pmm=counts.get("all", counts), errors=run.errors)
    if run.outage:
        evidence.update(server_outage={**run.server, **back, "down_checks": [len(run.downs), len(run.checks)],
                                       "confirmed_outage_s": round(run.confirmed_outage_s, 1)},
                        pmm_scrapes_resumed=resumed, pmm_health_after_outage=_short_health(detail))
    if "memory" in run.reasons:
        return result(name, "fail", reason="the 128 MiB memory guard stopped the burst", **evidence)
    if judge_rss(worst) == "fail":
        return result(name, "fail", reason="memory above the fail line", **evidence)
    if run.outage and resumed is False:
        return result(name, "fail", reason="PMM client scrapes did not resume after the outage", **evidence)
    if run.timed_out:
        raise run.timed_out
    return soften(result(name, judge_rss(worst), **evidence), _problems(run, counts, *load_end, back, resumed), always=True)


def memory(env):
    return _memory_run(env, "memory", outage=False)


def memory_pmm_outage(env):
    return _memory_run(env, "memory_pmm_outage", outage=True)
