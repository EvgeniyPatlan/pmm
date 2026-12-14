"""Burst controller against the real vmagent, a fake exporter and a fake remote-write sink."""
import base64
import http.client
import http.server
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest
import yaml

from spike import burst as burst_module
from spike.burst import Burst
from spike.scrapecfg import RELABEL

ROOT = Path(__file__).resolve().parent.parent
EXPORTER_PASSWORD = "exporter-test-password"
SINK_PASSWORD = 'sink,test"password'          # a comma and a quote must survive vmagent's list parsing


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(check, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = check()
        if found:
            return found
        time.sleep(0.05)
    return check()


class FakeServer:
    """Serves the exporter (GET) and the remote-write sink (POST); delays are set per test."""

    def __init__(self):
        self.header_delay = self.body_delay = 0.0
        self.scrapes, self.sink_auth = [], []
        self.status, self.statuses = 200, []       # statuses: one per scrape, then status
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                fake.scrapes.append(self.path)
                body = b"mysql_up 1\n"
                try:
                    time.sleep(fake.header_delay)
                    self.send_response(fake.statuses.pop(0) if fake.statuses else fake.status)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.flush()
                    time.sleep(fake.body_delay)
                    self.wfile.write(body)
                except OSError:
                    pass                      # vmagent gave up on a deliberately slow scrape

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                fake.sink_auth.append(self.headers.get("Authorization"))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def fake():
    f = FakeServer()
    yield f
    f.server.shutdown()
    f.server.server_close()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def free():
    return {"connections": 9}


def write_scrapecfg(path, port, password=EXPORTER_PASSWORD, service="lab-mysql"):
    path.write_text(yaml.safe_dump({"scrape_configs": [{
        "job_name": "mysqld_exporter_hr", "metrics_path": "/metrics",
        "basic_auth": {"username": "pmm", "password": password},
        "static_configs": [{"targets": [f"127.0.0.1:{port}"],
                            "labels": {"agent_type": "mysqld_exporter", "service_name": service}}],
    }]}))


@pytest.fixture
def scrapecfg(tmp_path, fake):
    path = tmp_path / "vmagentscrapecfg"
    write_scrapecfg(path, fake.port)
    return path


@pytest.fixture
def make(tmp_path, fake, scrapecfg, clock, free):
    made = []

    def factory(data_dir=tmp_path / "burst", remote_url=f"http://127.0.0.1:{fake.port}/write", port=None):
        b = Burst(data_dir, remote_url, "admin", SINK_PASSWORD, port or free_port(), scrapecfg,
                  lambda: free["connections"], clock=clock)
        made.append(b)
        return b

    yield factory
    for b in made:
        b.close()


@pytest.fixture
def burst(make):
    b = make()
    b.start()
    return b


def get(b, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{b.port}{path}", timeout=3) as r:
        return r.read().decode()


def jobs_on_disk(b):
    return yaml.safe_load((b.data_dir / "burst.yml").read_text())["scrape_configs"]


def assert_no_burst(b):
    assert jobs_on_disk(b) == []
    assert '"activeTargets":[]' in get(b, "/api/v1/targets")


def dir_size(b):
    return sum(f.stat().st_size for f in b.data_dir.rglob("*") if f.is_file())


def set_limit(monkeypatch, name, value):
    monkeypatch.setattr(burst_module, name, value, raising=False)


def cmdline(pid):
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace")
    except OSError:
        return ""


def vmagents_holding(data_dir):
    # A killed process that nobody has reaped yet has an empty command line, so it is not counted.
    return [p for p in os.listdir("/proc") if p.isdigit()
            and cmdline(p).startswith("/opt/vmagent") and str(data_dir) in cmdline(p)]


# --- starting a burst ---------------------------------------------------------------------------

def test_begin_refused_below_four_connections(burst, free):
    free["connections"] = 3
    with pytest.raises(RuntimeError, match="connections"):
        burst.begin("lab-mysql", "locks", 60)
    assert_no_burst(burst)


def test_begin_allowed_with_four_connections(burst, free, fake):
    free["connections"] = 4
    burst.begin("lab-mysql", "locks", 60)
    assert [j["job_name"] for j in jobs_on_disk(burst)] == ["atc_burst"]
    assert wait_until(lambda: fake.scrapes, 5)
    assert "collect%5B%5D=global_status" in fake.scrapes[0]


def test_longer_than_five_minutes_rejected(burst):
    with pytest.raises(ValueError):
        burst.begin("lab-mysql", "locks", 301)
    with pytest.raises(ValueError):
        burst.begin("lab-mysql", "locks", 0)
    assert_no_burst(burst)


def test_unknown_kind_or_service_rejected(burst):
    with pytest.raises(ValueError):
        burst.begin("lab-mysql", "nonsense", 60)
    with pytest.raises(ValueError):
        burst.begin("other-mysql", "locks", 60)
    assert_no_burst(burst)


def test_only_one_burst_at_a_time(burst):
    burst.begin("lab-mysql", "locks", 60)
    with pytest.raises(RuntimeError, match="already"):
        burst.begin("lab-mysql", "disk", 60)


def test_begin_needs_a_running_child(make):
    with pytest.raises(RuntimeError, match="not running"):
        make().begin("lab-mysql", "locks", 60)


@pytest.mark.parametrize("kind,interval", [("locks", "2s"), ("connections", "2s"), ("disk", "2s"),
                                           ("query plan", "10s"), ("replication", "2s"),
                                           ("memory", "10s"), ("unknown", "5s")])
def test_interval_per_kind_matches_spec(burst, kind, interval):
    burst.begin("lab-mysql", kind, 60)
    assert jobs_on_disk(burst)[0]["scrape_interval"] == interval


# --- stopping a burst ---------------------------------------------------------------------------

def test_tick_without_burst_is_quiet(burst, clock):
    assert burst.tick(clock.now, 0) is None


def test_expires(burst, clock):
    burst.begin("lab-mysql", "locks", 60)
    assert burst.tick(clock.now + 59, 9) is None
    assert burst.tick(clock.now + 61, 9) == "expired"
    assert_no_burst(burst)
    assert burst.tick(clock.now + 62, 9) is None


def test_stops_below_two_connections(burst, clock):
    burst.begin("lab-mysql", "locks", 60)
    assert burst.tick(clock.now, 2) is None
    assert burst.tick(clock.now, 1) == "connections"
    assert_no_burst(burst)


@pytest.mark.parametrize("delay", ["header_delay", "body_delay"])
def test_stops_on_slow_scrape(burst, fake, clock, delay):      # 1.1 s at 2 s: vmagent times out at 1 s
    setattr(fake, delay, 1.1)
    burst.begin("lab-mysql", "locks", 60)
    assert wait_until(lambda: burst.tick(clock.now, 9), 8) == "slow_scrape"
    assert_no_burst(burst)


def test_stops_on_scrape_over_half_interval_without_timeout(burst, fake, clock):   # 5 s interval, 4 s timeout
    fake.header_delay = 2.7
    burst.begin("lab-mysql", "unknown", 60)
    assert wait_until(lambda: burst.tick(clock.now, 9), 12) == "slow_scrape"
    assert "vm_promscrape_scrapes_timed_out_total 0" in get(burst, "/metrics")
    assert_no_burst(burst)


def test_a_timeout_between_ticks_is_not_missed(burst, fake, clock):
    fake.header_delay = 1.1
    burst.begin("lab-mysql", "locks", 60)
    assert wait_until(lambda: "vm_promscrape_scrapes_timed_out_total 1" in get(burst, "/metrics"), 8)
    fake.header_delay = 0.0
    seen = len(fake.scrapes)
    assert wait_until(lambda: len(fake.scrapes) > seen and '"health":"up"' in get(burst, "/api/v1/targets"), 8)
    assert burst.tick(clock.now, 9) == "slow_scrape"       # the last scrape was fast again


def test_fast_scrapes_do_not_stop_the_burst(burst, fake, clock):
    burst.begin("lab-mysql", "locks", 60)
    assert wait_until(lambda: '"health":"up"' in get(burst, "/api/v1/targets"), 6)
    assert burst.tick(clock.now, 9) is None


@pytest.mark.parametrize("change", ["port", "password", "gone", "unreadable", "half written"])
def test_target_change_stops_burst(burst, scrapecfg, fake, clock, change):
    burst.begin("lab-mysql", "locks", 60)
    assert burst.tick(clock.now, 9) is None
    if change == "port":
        write_scrapecfg(scrapecfg, free_port())
    elif change == "password":
        write_scrapecfg(scrapecfg, fake.port, password="rotated")
    elif change == "gone":
        write_scrapecfg(scrapecfg, fake.port, service="other-mysql")
    elif change == "unreadable":
        scrapecfg.unlink()
    else:
        scrapecfg.write_text("")
    assert burst.tick(clock.now, 9) == "target_changed"
    assert_no_burst(burst)


@pytest.mark.parametrize("failure", ["refused", 401, 429, 500, 503])
def test_two_failed_scrapes_stop_the_burst(burst, scrapecfg, fake, clock, failure):
    if failure == "refused":
        write_scrapecfg(scrapecfg, free_port())
    else:
        fake.status = failure
    burst.begin("lab-mysql", "locks", 60)
    assert wait_until(lambda: burst.tick(clock.now, 9), 8) == "scrape_failed"
    assert failure == "refused" or len(fake.scrapes) == 2   # not on the first, however many ticks it spans
    assert_no_burst(burst)


def test_isolated_failed_scrapes_do_not_stop_the_burst(burst, fake, clock):
    fake.statuses = [500, 200, 500, 200]
    burst.begin("lab-mysql", "locks", 60)
    until = time.monotonic() + 12
    while len(fake.scrapes) < 5 and time.monotonic() < until:
        assert burst.tick(clock.now, 9) is None
        time.sleep(0.02)
    assert len(fake.scrapes) >= 5


@pytest.mark.parametrize("statuses,expected", [([500, 500, 200], "scrape_failed"), ([500, 200, 200], None)])
def test_failed_scrapes_between_ticks_are_counted(burst, fake, clock, statuses, expected):
    fake.statuses = list(statuses)
    burst.begin("lab-mysql", "locks", 60)
    counted = re.compile(r"^vm_promscrape_scrape_duration_seconds_count 3$", re.M)
    assert wait_until(lambda: counted.search(get(burst, "/metrics")), 10)
    assert burst.tick(clock.now, 9) == expected


# --- memory -------------------------------------------------------------------------------------

@pytest.mark.parametrize("bursting", [True, False])
def test_memory_limit_restarts_the_child_empty(burst, clock, monkeypatch, bursting):
    if bursting:
        burst.begin("lab-mysql", "locks", 60)
    left = burst.data_dir / "queue" / "left"
    left.write_text("x")
    old = burst.pid
    with monkeypatch.context() as m:
        set_limit(m, "MAX_RSS_BYTES", 1024)
        assert burst.tick(clock.now, 9) == "memory"
    assert burst.pid != old and len(vmagents_holding(burst.data_dir)) == 1
    assert not left.exists()
    assert_no_burst(burst)
    assert burst.tick(clock.now, 9) is None
    burst.begin("lab-mysql", "locks", 60)


def test_memory_limit_is_128_mib():
    assert burst_module.MAX_RSS_BYTES == 128 * 1024 * 1024


def test_failed_memory_restart_is_not_silent(burst, clock, monkeypatch):
    set_limit(monkeypatch, "MAX_RSS_BYTES", 1024)
    burst.begin("lab-mysql", "locks", 60)
    monkeypatch.setattr(burst_module, "VMAGENT", "/bin/false")
    with pytest.raises(RuntimeError):
        burst.tick(clock.now, 9)
    assert vmagents_holding(burst.data_dir) == []
    assert burst.tick(clock.now, 9) == "child_gone"


# --- failing closed -----------------------------------------------------------------------------

def test_failed_reload_at_begin_kills_the_child(burst, monkeypatch):
    monkeypatch.setattr(burst_module, "burst_config", lambda *a: "not_a_vmagent_key: 1\n")
    monkeypatch.setattr(burst_module, "RELOAD_TIMEOUT_S", 0.5)
    with pytest.raises(RuntimeError, match="reload"):
        burst.begin("lab-mysql", "locks", 60)
    assert vmagents_holding(burst.data_dir) == []
    assert jobs_on_disk(burst) == []


def test_failed_reload_at_end_kills_the_child(burst, clock, monkeypatch):
    burst.begin("lab-mysql", "locks", 60)
    monkeypatch.setattr(burst_module, "HTTP_TIMEOUT_S", 0.3)
    os.kill(burst.pid, signal.SIGSTOP)                     # /-/reload gets no answer
    assert burst.tick(clock.now + 61, 9) == "expired"
    assert vmagents_holding(burst.data_dir) == []
    with pytest.raises(RuntimeError, match="not running"):
        burst.begin("lab-mysql", "locks", 60)


def test_unreadable_child_during_a_burst_fails_closed(burst, clock, monkeypatch):
    burst.begin("lab-mysql", "locks", 60)
    monkeypatch.setattr(burst_module, "HTTP_TIMEOUT_S", 0.3)
    os.kill(burst.pid, signal.SIGSTOP)
    with pytest.raises(RuntimeError):
        burst.tick(clock.now, 9)
    assert vmagents_holding(burst.data_dir) == []
    assert jobs_on_disk(burst) == []
    assert burst.tick(clock.now, 9) == "child_gone"


def test_any_error_at_end_kills_the_child(burst, monkeypatch):
    burst.begin("lab-mysql", "locks", 60)

    def broken(*args, **kwargs):
        raise http.client.IncompleteRead(b"")
    monkeypatch.setattr(burst, "_request", broken)
    burst.end()
    assert vmagents_holding(burst.data_dir) == []
    assert jobs_on_disk(burst) == []


def interrupt_once(monkeypatch, owner, name, when=lambda *a: True):
    """The named call raises KeyboardInterrupt the first time its arguments match, then works again."""
    real, done = getattr(owner, name), []

    def call(*args, **kwargs):
        if not done and when(*args):
            done.append(True)
            raise KeyboardInterrupt
        return real(*args, **kwargs)
    monkeypatch.setattr(owner, name, call)
    return done


def assert_gone_and_reported(b, clock):
    assert vmagents_holding(b.data_dir) == []
    assert jobs_on_disk(b) == []
    assert b.tick(clock.now, 9) == "child_gone"
    with pytest.raises(RuntimeError, match="not running"):
        b.begin("lab-mysql", "locks", 60)


@pytest.mark.parametrize("path", ["/-/reload", "/api/v1/targets"])
def test_interrupt_in_end_kills_the_child(burst, clock, monkeypatch, path):
    burst.begin("lab-mysql", "locks", 60)
    interrupt_once(monkeypatch, burst, "_request", lambda p, *a: p == path)
    with pytest.raises(KeyboardInterrupt):
        burst.end()
    assert_gone_and_reported(burst, clock)


def test_interrupt_in_the_end_of_a_tick_kills_the_child(burst, clock, monkeypatch):
    burst.begin("lab-mysql", "locks", 60)
    interrupt_once(monkeypatch, burst, "_request")
    with pytest.raises(KeyboardInterrupt):
        burst.tick(clock.now + 61, 9)                       # expired: the first request is the reload
    assert_gone_and_reported(burst, clock)


@pytest.mark.parametrize("path", ["/-/reload", "/api/v1/targets"])
def test_interrupt_in_begin_kills_the_child(burst, clock, monkeypatch, path):
    interrupt_once(monkeypatch, burst, "_request", lambda p, *a: p == path)
    with pytest.raises(KeyboardInterrupt):
        burst.begin("lab-mysql", "locks", 60)
    assert_gone_and_reported(burst, clock)


def test_interrupt_in_a_tick_kills_the_child(burst, clock, monkeypatch):
    burst.begin("lab-mysql", "locks", 60)
    interrupt_once(monkeypatch, burst, "_request")
    with pytest.raises(KeyboardInterrupt):
        burst.tick(clock.now, 9)
    assert_gone_and_reported(burst, clock)


def test_interrupt_in_the_memory_restart_kills_the_child(burst, clock, monkeypatch):
    burst.begin("lab-mysql", "locks", 60)
    with monkeypatch.context() as m:
        set_limit(m, "MAX_RSS_BYTES", 1024)
        interrupt_once(m, burst, "_request", lambda p, *a: p == "/health")
        with pytest.raises(KeyboardInterrupt):
            burst.tick(clock.now, 9)
    assert_gone_and_reported(burst, clock)


def test_interrupt_in_close_kills_the_child(burst, monkeypatch):
    burst.begin("lab-mysql", "locks", 60)
    interrupt_once(monkeypatch, burst, "_request")
    with pytest.raises(KeyboardInterrupt):
        burst.close()
    assert vmagents_holding(burst.data_dir) == []
    assert jobs_on_disk(burst) == []


def test_interrupted_kill_is_finished_by_the_next_tick(burst, clock, monkeypatch):
    burst.begin("lab-mysql", "locks", 60)
    interrupt_once(monkeypatch, burst, "_request")
    interrupt_once(monkeypatch, burst_module.signal, "pidfd_send_signal")
    with pytest.raises(KeyboardInterrupt) as interrupted:   # held, so no handle is freed by accident
        burst.tick(clock.now, 9)
    assert len(vmagents_holding(burst.data_dir)) == 1       # the interrupt came before the kill
    assert burst.tick(clock.now + 61, 9) == "expired"       # still known, still watched
    assert interrupted and '"activeTargets":[]' in get(burst, "/api/v1/targets")


def test_start_after_an_unticked_death_cleans_up(burst, clock):
    def pidfds():
        return sum("pidfd" in os.readlink(f"/proc/self/fd/{fd}") for fd in os.listdir("/proc/self/fd")
                   if os.path.lexists(f"/proc/self/fd/{fd}"))
    before = pidfds()
    burst.begin("lab-mysql", "locks", 60)
    os.kill(burst.pid, signal.SIGKILL)
    assert wait_until(lambda: not vmagents_holding(burst.data_dir) and not burst._running(), 2)
    burst.start()
    assert pidfds() == before
    assert_no_burst(burst)
    burst.begin("lab-mysql", "locks", 60)


def test_end_and_close_twice(burst):
    burst.begin("lab-mysql", "locks", 60)
    burst.end()
    burst.end()
    assert_no_burst(burst)
    burst.begin("lab-mysql", "locks", 60)
    burst.close()
    burst.close()
    burst.end()
    assert vmagents_holding(burst.data_dir) == []
    assert jobs_on_disk(burst) == []


def test_end_and_close_before_start(make):
    b = make()
    b.end()
    b.close()


def test_can_start_again_after_close(burst):
    burst.close()
    burst.start()
    burst.begin("lab-mysql", "locks", 60)


def test_start_refuses_a_port_in_use(make, fake):
    b = make(port=fake.port)
    with pytest.raises(RuntimeError, match="is not free"):
        b.start()
    assert vmagents_holding(b.data_dir) == []


def controller(data_dir, scrapecfg, body):
    """A separate controller process that prints ready when body is done, then hangs around."""
    code = (f"import sys, time; sys.path.insert(0, {str(ROOT)!r})\n"
            "from pathlib import Path; from spike import burst as m\n"
            f"b = m.Burst(Path({str(data_dir)!r}), 'http://127.0.0.1:9/write', 'admin', 'x', {free_port()},"
            f" Path({str(scrapecfg)!r}), lambda: 9)\n{body}\nprint('ready', flush=True); time.sleep(60)\n")
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert parent.stdout.readline().strip() == "ready"
    return parent


def test_child_dies_when_parent_is_killed(tmp_path, scrapecfg):
    data_dir = tmp_path / "orphan"
    parent = controller(data_dir, scrapecfg, "b.start(); b.begin('lab-mysql', 'locks', 60)")
    try:
        assert len(vmagents_holding(data_dir)) == 1
    finally:
        parent.send_signal(signal.SIGKILL)
        parent.wait()
    assert wait_until(lambda: not vmagents_holding(data_dir), 2)


def test_child_dies_when_controller_hangs(tmp_path, scrapecfg):     # expiry 1 s + grace 1 s
    data_dir = tmp_path / "hung"
    parent = controller(data_dir, scrapecfg, "m.GRACE_S = 1; b.start(); b.begin('lab-mysql', 'locks', 1)")
    started = time.monotonic()
    try:
        parent.send_signal(signal.SIGSTOP)
        assert len(vmagents_holding(data_dir)) == 1
        assert wait_until(lambda: not vmagents_holding(data_dir), 4)
        assert time.monotonic() - started < 3               # 2 s deadline plus slack
        assert Path(f"/proc/{parent.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "T"
    finally:
        parent.send_signal(signal.SIGKILL)
        parent.wait()


def test_child_dies_when_launcher_is_killed(burst, clock):
    burst.begin("lab-mysql", "locks", 60)
    os.kill(burst._proc.pid, signal.SIGKILL)
    assert wait_until(lambda: not vmagents_holding(burst.data_dir), 2)
    assert burst.tick(clock.now, 9) == "child_gone"


def test_child_survives_the_thread_that_started_it(make, clock):
    b = make()
    thread = threading.Thread(target=b.start)
    thread.start()
    thread.join()
    time.sleep(0.5)                                         # a parent-death signal would have come by now
    assert vmagents_holding(b.data_dir)
    assert b.tick(clock.now, 9) is None


@pytest.mark.parametrize("bursting", [True, False])
def test_watchdog_kill_is_reported(make, clock, monkeypatch, bursting):
    set_limit(monkeypatch, "HEARTBEAT_S", 1)
    b = make()
    b.start()
    if bursting:
        b.begin("lab-mysql", "locks", 60)
    assert wait_until(lambda: not vmagents_holding(b.data_dir), 4)
    assert b.tick(clock.now, 9) == "child_gone"
    assert b.tick(clock.now, 9) == "child_gone"             # until start() or close()
    assert jobs_on_disk(b) == []
    with pytest.raises(RuntimeError, match="not running"):
        b.begin("lab-mysql", "locks", 60)
    b.start()
    assert b.tick(clock.now, 9) is None
    b.close()
    assert b.tick(clock.now, 9) is None


def test_killed_vmagent_is_reported(burst, clock):
    burst.begin("lab-mysql", "locks", 60)
    os.kill(burst.pid, signal.SIGKILL)
    assert wait_until(lambda: not vmagents_holding(burst.data_dir), 2)
    assert burst.tick(clock.now, 9) == "child_gone"


def test_ticks_keep_the_child_alive(make, clock, monkeypatch):
    set_limit(monkeypatch, "HEARTBEAT_S", 1)
    b = make()
    b.start()
    b.begin("lab-mysql", "locks", 60)
    until = time.monotonic() + 2.5
    while time.monotonic() < until:
        assert b.tick(clock.now, 9) is None
        time.sleep(0.2)
    assert vmagents_holding(b.data_dir)


def test_heartbeat_never_outlives_the_burst_by_ten_seconds(burst, clock, monkeypatch):
    sent = []
    monkeypatch.setattr(burst, "_send", lambda line: sent.append(float(line) - time.monotonic()), raising=False)
    burst.begin("lab-mysql", "locks", 20)
    assert 29 < sent[-1] <= 30
    time.sleep(0.2)
    burst.tick(clock.now, 9)                                # the fake clock stands still; real time does not
    assert sent[-1] <= 29.85
    burst.end()
    assert 59 < sent[-1] <= 60
    burst.begin("lab-mysql", "locks", 300)
    assert 59 < sent[-1] <= 60


def test_garbage_on_the_heartbeat_pipe_kills_the_child(burst, clock):
    burst._send("garbage")
    assert wait_until(lambda: not vmagents_holding(burst.data_dir), 2)
    assert burst.tick(clock.now, 9) == "child_gone"


def test_leftover_config_is_cleared_on_start(make, fake, scrapecfg):
    b = make()
    b.start()
    b.begin("lab-mysql", "locks", 60)
    left = (b.data_dir / "burst.yml").read_text()
    b.close()
    (b.data_dir / "burst.yml").write_text(left)
    fake.scrapes.clear()
    again = make()
    again.start()
    assert_no_burst(again)
    assert fake.scrapes == []


# --- the child process --------------------------------------------------------------------------

def test_queue_is_bounded(make):                           # sink down
    b = make(remote_url="http://127.0.0.1:9/write")
    b.start()
    peak = 0
    for block in range(100):                               # about 260 MB in, far above the limit
        b.import_samples("".join(f'atc_x{{a="{os.urandom(60).hex()}"}} {block}\n' for _ in range(20000)))
        peak = max(peak, dir_size(b))
    assert peak < 64 * 1024 * 1024
    assert re.search(r"^vmagent_remotewrite_samples_dropped_total\{.*\} [1-9]", get(b, "/metrics"), re.M)
    assert vmagents_holding(b.data_dir)
    for _ in range(2):                                     # a graceful stop would write the queue to disk
        b.import_samples("".join(f'atc_x{{a="{os.urandom(60).hex()}"}} 1\n' for _ in range(200_000)))
        b.close()
        assert dir_size(b) < 1024 * 1024
        b.start()
        assert dir_size(b) < 1024 * 1024                   # and starts empty


def test_close_flushes_what_is_unsent_when_the_sink_is_up(burst, fake):
    burst.import_samples("atc_x 1\n")
    burst.close()                                          # sooner than the 1 s flush interval
    assert fake.sink_auth


def test_password_is_private(burst):
    burst.begin("lab-mysql", "locks", 60)
    for secret in (SINK_PASSWORD, EXPORTER_PASSWORD):
        assert secret not in cmdline(burst.pid) + cmdline(burst._proc.pid)
    assert stat.S_IMODE(burst.data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((burst.data_dir / "burst.yml").stat().st_mode) == 0o600
    assert set(child_environ(burst.pid)) == {"remoteWrite_basicAuth_username", "remoteWrite_basicAuth_password", "GOMAXPROCS"}


def child_environ(pid):
    entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    return dict(e.decode().split("=", 1) for e in entries if e)


def test_vmagent_runs_with_two_go_procs(burst):
    """Task 6b: on a 20-core host the per-CPU encoders took vmagent past the memory guard; with 2 it stayed near 40 MiB."""
    burst.begin("lab-mysql", "locks", 60)
    assert burst_module.GOMAXPROCS == 2 and child_environ(burst.pid)["GOMAXPROCS"] == "2"
    assert "GOMAXPROCS" not in cmdline(burst.pid)


def test_the_launcher_itself_gets_nothing_else(burst):
    burst.begin("lab-mysql", "locks", 60)
    assert set(child_environ(burst._proc.pid)) == {"remoteWrite_basicAuth_username", "remoteWrite_basicAuth_password", "GOMAXPROCS"}


def test_remote_write_authenticates(burst, fake):
    burst.import_samples('atc_up{service_name="lab-mysql"} 1\n')
    assert wait_until(lambda: fake.sink_auth, 6)
    expected = base64.b64encode(f"admin:{SINK_PASSWORD}".encode()).decode()
    assert fake.sink_auth[0] == f"Basic {expected}"


def test_url_with_password_rejected(make):
    with pytest.raises(ValueError):
        make(remote_url="http://admin:secret@127.0.0.1:9/write")


@pytest.mark.parametrize("password", ["a%{HOME}", "a\nb", "a\0b"])
def test_password_vmagent_would_change_is_rejected(tmp_path, scrapecfg, password):
    with pytest.raises(ValueError):
        Burst(tmp_path / "b", "http://127.0.0.1:9/write", "admin", password, 1, scrapecfg, lambda: 9)


@pytest.mark.parametrize("lines", ["mysql_up 1\n", "atc_x 1\nmysql_up 1\n", "up 1\n"])
def test_import_refuses_names_outside_atc(burst, lines):
    with pytest.raises(ValueError):
        burst.import_samples(lines)


def test_relabel_rules_are_loaded_globally(burst):
    flags = cmdline(burst.pid).split("\0")
    assert f"-remoteWrite.relabelConfig={burst.data_dir / 'relabel.yml'}" in flags
    assert yaml.safe_load(get(burst, "/remotewrite-relabel-config")) == yaml.safe_load(RELABEL)


def test_listens_on_loopback_only(burst):
    inodes = {os.readlink(f"/proc/{burst.pid}/fd/{fd}") for fd in os.listdir(f"/proc/{burst.pid}/fd")}
    rows = [line.split() for f in ("tcp", "tcp6") for line in Path(f"/proc/net/{f}").read_text().splitlines()[1:]]
    listening = [r[1] for r in rows if r[3] == "0A" and f"socket:[{r[9]}]" in inodes]
    assert listening == [f"0100007F:{burst.port:04X}"]


def test_rss_is_reported(burst):
    assert 1024 * 1024 < burst.rss_bytes() < 512 * 1024 * 1024
