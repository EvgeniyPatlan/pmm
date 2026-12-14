"""A second vmagent that scrapes one exporter fast for a short time and always goes away.

Slow and failed scrapes are read from vmagent's own loopback listener: the last scrape from
/api/v1/targets and cumulative counters from /metrics. vmagent belongs to burst_launcher.py,
which kills it when tick() stops renewing the heartbeat or this process dies.
"""
import json
import logging
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from spike.scrapecfg import COLLECTORS, RELABEL, Target, burst_config, mysql_targets

VMAGENT = "/opt/vmagent"
MAX_SECONDS = 300
MIN_FREE_TO_START = 4
MIN_FREE_TO_CONTINUE = 2
SLOW_FRACTION = 0.5
MAX_FAILED_SCRAPES = 2
MAX_RSS_BYTES = 128 * 1024 * 1024
HEARTBEAT_S = 60                       # tick() at least this often, with or without a burst
GRACE_S = 10                           # a burst can outlive its expiry by this much, however the controller hangs
MAX_FLUSH_BYTES = 1024 * 1024
START_TIMEOUT_S = 10
RELOAD_TIMEOUT_S = 3
HTTP_TIMEOUT_S = 2
EXIT_GRACE_S = 0.5
STOP_TIMEOUT_S = 5                     # more than the launcher gives vmagent
GOMAXPROCS = 2                         # vmagent keeps encoders per CPU: 152 MiB and growing on 20 cores, about 40 MiB with 2
EMPTY = "global: {}\nscrape_configs: []\n"
# Spec 7.6
INTERVAL_S = {"locks": 2, "connections": 2, "disk": 2, "query plan": 10, "replication": 2, "memory": 10, "unknown": 5}

LAUNCHER = Path(__file__).with_name("burst_launcher.py")
_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never through a proxy
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Scrapes:
    total: int
    failed: int
    timed_out: int


@dataclass(frozen=True)
class _Active:
    target: Target
    deadline: float                    # on the controller's clock
    kill_at: float                     # real monotonic time; no tick can move it
    interval_s: int
    seen: _Scrapes
    failed_in_a_row: int = 0


def _write_private(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    os.replace(tmp, path)


class Burst:
    """Not thread-safe: one call at a time, from any thread."""

    def __init__(self, data_dir: Path, remote_url: str, user: str, password: str, port: int,
                 scrapecfg_path: Path, free_connections: Callable[[], int],
                 clock: Callable[[], float] = time.monotonic):
        if urllib.parse.urlsplit(remote_url).password:
            raise ValueError("the remote URL goes on the command line and must not carry a password")
        if any(re.search(r"%\{|[\x00-\x1f]", v) for v in (user, password)):
            raise ValueError("user or password has characters that vmagent would not take literally")
        self.data_dir, self.port = Path(data_dir), port
        self._remote_url, self._user, self._password = remote_url, user, password
        self._scrapecfg_path, self._free_connections, self._clock = Path(scrapecfg_path), free_connections, clock
        self._config, self._relabel = self.data_dir / "burst.yml", self.data_dir / "relabel.yml"
        self._proc: subprocess.Popen | None = None         # the launcher
        self._pid = 0                                      # vmagent
        self._pidfd: int | None = None                     # vmagent, safe against pid reuse
        self._wanted = False                               # between start() and close()
        self._active: _Active | None = None

    # --- lifecycle ---

    @property
    def pid(self) -> int:
        if not self._running():
            raise RuntimeError("the burst vmagent is not running")
        return self._pid

    def start(self) -> None:
        if self._running():
            raise RuntimeError("the burst vmagent is already running")
        self._kill()                                       # what is left of one that died unseen
        self._check_port_is_free()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.chmod(0o700)
        shutil.rmtree(self.data_dir / "queue", ignore_errors=True)
        _write_private(self._config, EMPTY)                # leftovers go before anything can scrape them
        _write_private(self._relabel, RELABEL)
        self._wanted = True
        try:
            self._launch()
            self._wait_ready()
        except BaseException:
            self._kill()
            raise

    def _launch(self) -> None:
        command = [sys.executable, "-I", "-S", str(LAUNCHER), str(os.getpid()),
                   str(time.monotonic() + HEARTBEAT_S), *self._flags()]
        with open(self.data_dir / "vmagent.log", "wb") as out:
            # Its own session, so a Ctrl-Z on the controller does not stop the watchdog too.
            self._proc = subprocess.Popen(command, env=self._environ(), stdin=subprocess.PIPE, bufsize=0,
                                          stdout=subprocess.PIPE, stderr=out, start_new_session=True)
        os.set_blocking(self._proc.stdin.fileno(), False)  # a stuck launcher must not block tick()
        if not select.select([self._proc.stdout], [], [], START_TIMEOUT_S)[0]:
            raise RuntimeError("the launcher did not start")
        line = self._proc.stdout.readline()
        if not line:
            raise RuntimeError(f"the launcher exited at start, see {self.data_dir / 'vmagent.log'}")
        self._pid = int(line)
        try:
            self._pidfd = os.pidfd_open(self._pid)
        except ProcessLookupError as e:
            raise RuntimeError(f"vmagent exited at start, see {self.data_dir / 'vmagent.log'}") from e

    def close(self) -> None:
        try:
            if self._running() and self._little_to_flush():
                self._send("stop")
                self._proc.wait(STOP_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired):
            pass                                           # killed below
        finally:
            self._kill()
        self._wanted = False

    def _little_to_flush(self) -> bool:
        # A graceful stop writes everything unsent to disk, 70 MB in a test with the sink down. The pending
        # metrics leave out the blocks that the send workers hold, so compare what was queued with what was sent.
        try:
            page = self._request("/metrics")
            queued = self._metric("vmagent_remotewrite_block_size_bytes_sum", page, absent=0)
            return queued - self._metric("vmagent_remotewrite_bytes_sent_total", page) <= MAX_FLUSH_BYTES
        except Exception:
            return False

    def _kill(self) -> None:
        """Stop vmagent for certain, then forget the burst. If interrupted, calling it again finishes the job."""
        if self._proc is not None:
            self._kill_processes()
        self._active = None
        if self._config.exists():
            _write_private(self._config, EMPTY)

    def _kill_processes(self) -> None:
        proc, pidfd = self._proc, self._pidfd
        if pidfd is not None:
            try:
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            except ProcessLookupError:
                pass                                       # already gone
        proc.kill()                                        # vmagent also dies with its launcher
        proc.wait()
        if pidfd is not None and not select.select([pidfd], [], [], STOP_TIMEOUT_S)[0]:
            raise RuntimeError(f"vmagent {self._pid} did not die")
        self._proc, self._pidfd = None, None               # forgotten only once both are gone
        proc.stdin.close()
        proc.stdout.close()
        if pidfd is not None:
            os.close(pidfd)

    def _running(self) -> bool:
        return (self._proc is not None and self._proc.poll() is None
                and self._pidfd is not None and not select.select([self._pidfd], [], [], 0)[0])

    def _died_within(self, seconds: float) -> bool:
        return self._pidfd is not None and bool(select.select([self._pidfd], [], [], seconds)[0])

    def _send(self, line: str) -> None:
        self._proc.stdin.write(f"{line}\n".encode())

    def _beat(self) -> None:
        deadline = time.monotonic() + HEARTBEAT_S
        if self._active is not None:
            deadline = min(deadline, self._active.kill_at)
        self._send(str(deadline))

    def _check_port_is_free(self) -> None:
        # Otherwise a stranger on the port could answer our health check.
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", self.port))
            except OSError as e:
                raise RuntimeError(f"port {self.port} is not free: {e}") from e

    def _flags(self) -> list[str]:
        return [VMAGENT, "-envflag.enable",
                f"-promscrape.config={self._config}",
                f"-remoteWrite.url={self._remote_url}",
                f"-remoteWrite.tmpDataPath={self.data_dir / 'queue'}",
                # vmagent's disk queue limit cannot go below 512 MiB, so the queue stays in memory and what does
                # not fit is dropped. The price: samples of a sink outage longer than a few minutes are lost, as
                # is anything still queued when vmagent is killed.
                "-remoteWrite.disableOnDiskQueue", "-remoteWrite.dropSamplesOnOverload",
                f"-remoteWrite.relabelConfig={self._relabel}",
                "-remoteWrite.tlsInsecureSkipVerify",      # lab certificate
                f"-httpListenAddr=127.0.0.1:{self.port}",
                "-memory.allowedBytes=64MiB",
                "-loggerLevel=ERROR"]                      # keeps vmagent.log small while the sink is down

    def _environ(self) -> dict[str, str]:
        """Only the credentials and the Go CPU limit; nothing of ours is inherited. Quoted because vmagent splits on commas."""
        return {"remoteWrite_basicAuth_username": json.dumps(self._user, ensure_ascii=False),
                "remoteWrite_basicAuth_password": json.dumps(self._password, ensure_ascii=False),
                "GOMAXPROCS": str(GOMAXPROCS)}

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            if not self._running():
                raise RuntimeError(f"vmagent exited at start, see {self.data_dir / 'vmagent.log'}")
            try:
                if self._request("/health") == "OK":
                    return
            except OSError:
                pass                                       # not listening yet
            time.sleep(0.05)
        raise RuntimeError("vmagent did not become ready")

    # --- a burst ---

    def begin(self, service: str, kind: str, seconds: int) -> None:
        if kind not in INTERVAL_S:
            raise ValueError(f"unknown burst kind {kind!r}")
        if not 1 <= seconds <= MAX_SECONDS:
            raise ValueError(f"burst length must be 1 to {MAX_SECONDS} seconds")
        if not self._running():
            raise RuntimeError("the burst vmagent is not running")
        if self._active is not None:
            raise RuntimeError("a burst is already running")
        target = self._find(service)
        if target is None:
            raise ValueError(f"no MySQL exporter for service {service!r} in the scrape config")
        free = self._free_connections()
        if free < MIN_FREE_TO_START:
            raise RuntimeError(f"{free} free connections, a burst needs {MIN_FREE_TO_START}")
        interval_s = INTERVAL_S[kind]
        config = burst_config(target, COLLECTORS[kind], interval_s)
        try:
            self._active = _Active(target, self._clock() + seconds, time.monotonic() + seconds + GRACE_S,
                                   interval_s, self._scrapes())
            self._beat()
            self._apply(config, targets=1)
        except BaseException as e:                         # an interrupt must not leave a burst behind either
            self._kill()
            if not isinstance(e, Exception):
                raise
            raise RuntimeError(f"reload for the burst failed, vmagent was stopped: {e}") from e

    def tick(self, now: float, free_connections: int) -> str | None:
        """now is on the same clock as the constructor's. Stops the burst and says why, or returns None.

        child_gone repeats until start() or close(). memory restarts vmagent, with or without a burst.
        """
        if not self._wanted:
            return None
        if not self._running():
            self._kill()
            return "child_gone"
        try:
            self._beat()
            if self.rss_bytes() > MAX_RSS_BYTES:
                self._kill()                               # not graceful: that would save the queue we want gone
                self.start()
                return "memory"
            reason = self._stop_reason(now, free_connections) if self._active else None
        except BaseException as e:
            died = False
            try:
                if isinstance(e, Exception):               # a dying process is unreadable just before it is gone
                    died = self._died_within(EXIT_GRACE_S)
            finally:
                self._kill()
            if not isinstance(e, Exception):
                raise
            if died:
                return "child_gone"
            raise RuntimeError(f"cannot watch vmagent, it was stopped: {e}") from e
        if reason:
            self.end()
        return reason

    def end(self) -> None:
        """If vmagent cannot be shown to have dropped the job it is killed; start() brings it back."""
        if self._active is None:
            return
        try:
            self._apply(EMPTY, targets=0)
            self._active = None                            # only now: the job is gone from vmagent
            self._beat()
        except BaseException as e:
            self._kill()
            if not isinstance(e, Exception):
                raise
            log.error("burst reload failed, vmagent was stopped: %s", e)

    def _stop_reason(self, now: float, free_connections: int) -> str | None:
        if now >= self._active.deadline:
            return "expired"
        if free_connections < MIN_FREE_TO_CONTINUE:
            return "connections"
        if self._target_changed(self._active.target):
            return "target_changed"
        return self._scrape_problem()

    def _find(self, service: str) -> Target | None:
        text = self._scrapecfg_path.read_text()
        return next((t for t in mysql_targets(text) if t.service_name == service), None)

    def _target_changed(self, target: Target) -> bool:
        try:
            return self._find(target.service_name) != target
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
            return True                                    # cannot confirm the address, so do not scrape it

    def _scrape_problem(self) -> str | None:
        active, now, targets = self._active, self._scrapes(), self._targets()
        # >= because a 2 s job times out at exactly half of its interval.
        slow = any(t["lastScrapeDuration"] >= SLOW_FRACTION * active.interval_s for t in targets)
        if slow or now.timed_out > active.seen.timed_out:
            return "slow_scrape"
        failed = now.failed - active.seen.failed
        # Exact when tick() sees every scrape. If it saw several at once, failures among them count as
        # consecutive, so a late tick errs towards stopping; a single failure never stops a burst.
        in_a_row = active.failed_in_a_row + failed
        if in_a_row >= MAX_FAILED_SCRAPES:
            return "scrape_failed"
        if now.total - active.seen.total > failed and any(t["health"] == "up" for t in targets):
            in_a_row = 0
        self._active = replace(active, seen=now, failed_in_a_row=in_a_row)
        return None

    # --- talking to vmagent ---

    def _request(self, path: str, data: bytes | None = None) -> str:
        with _http.open(f"http://127.0.0.1:{self.port}{path}", data=data, timeout=HTTP_TIMEOUT_S) as r:
            return r.read().decode()

    def _targets(self) -> list[dict]:
        return json.loads(self._request("/api/v1/targets"))["data"]["activeTargets"]

    def _metric(self, name: str, page: str | None = None, absent: int | None = None) -> int:
        """The sum of a metric over its labels."""
        page = self._request("/metrics") if page is None else page
        values = re.findall(rf"^{name}(?:\{{.*\}})? (\S+)$", page, re.M)
        if not values:
            if absent is None:
                raise RuntimeError(f"vmagent does not report {name}")
            return absent
        return int(sum(map(float, values)))

    def _scrapes(self) -> _Scrapes:
        page = self._request("/metrics")
        return _Scrapes(total=self._metric("vm_promscrape_scrape_duration_seconds_count", page, absent=0),   # none yet
                        failed=self._metric("vm_promscrape_scrapes_failed_total", page),
                        timed_out=self._metric("vm_promscrape_scrapes_timed_out_total", page))

    def _apply(self, config: str, targets: int) -> None:
        """Write, reload and wait for the effect: /-/reload answers 200 even when the config is bad."""
        _write_private(self._config, config)
        self._request("/-/reload", data=b"")
        deadline = time.monotonic() + RELOAD_TIMEOUT_S
        while len(self._targets()) != targets:
            if time.monotonic() > deadline:
                raise RuntimeError(f"vmagent did not reach {targets} targets after the reload")
            time.sleep(0.02)

    def import_samples(self, lines: str) -> None:
        for line in lines.splitlines():
            if line.strip() and not line.startswith(("atc_", "#")):
                raise ValueError("only atc_* series may be imported")
        self._request("/api/v1/import/prometheus?extra_label=job=atc_agent", data=lines.encode())

    def rss_bytes(self) -> int:
        m = re.search(r"^VmRSS:\s+(\d+) kB$", Path(f"/proc/{self.pid}/status").read_text(), re.M)
        if m is None:
            raise RuntimeError("vmagent has no memory size, it is exiting")
        return int(m.group(1)) * 1024
