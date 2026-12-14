"""Everything the scenarios touch outside their own logic: PMM, MySQL, processes, the host helper.

tests/test_scenarios.py replaces Env with a fake. Docker-driven steps go through HostBroker, which only
writes request files that lab/lab.sh answers from a fixed list; no docker socket is ever in a container.
Passwords come from the environment and are never written anywhere.
"""
import glob
import hashlib
import os
import socket
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

import pymysql
import yaml

from spike import pmmq
from spike.burst import VMAGENT, Burst
from spike.sampler import Sampler

CTL_DIR = Path("/work/results/scratch/ctl")
SCRAPECFG_GLOB = "/pmm-tmp/vm_agent/*/vmagentscrapecfg"
PMM_AGENT_BIN = "pmm-agent"
EXPORTERS_DIR = "/usr/local/percona/pmm/exporters/"
SECRET_ENV = ("PMM_PASS", "MYSQL_PMM_PASS", "MYSQL_ROOT_PASS", "MYSQL_SBTEST_PASS")


def code_version(directory=None):
    """One hash over the Python code, so that runs of different code are never added up."""
    files = sorted(Path(directory or Path(__file__).parent).glob("*.py"))
    return hashlib.sha256(b"".join(f.name.encode() + b"\0" + f.read_bytes() for f in files)).hexdigest()[:16]


class HostError(RuntimeError):
    pass


class HostBroker:
    """Asks lab/lab.sh (running on the host) to do one whitelisted thing."""

    def __init__(self, directory=CTL_DIR):
        self.dir = Path(directory)
        self._n = 0

    def __call__(self, *words, timeout=60, pump=None):
        if not self.dir.is_dir():
            raise HostError("no host helper: run through 'lab/lab.sh quick'")
        self._n += 1
        req = self.dir / f"{os.getpid()}-{self._n}.req"
        res = req.with_suffix(".res")
        tmp = req.with_suffix(".tmp")
        tmp.write_text(" ".join(str(w) for w in words) + "\n")
        tmp.rename(req)
        deadline = time.monotonic() + timeout
        while not res.exists():
            if time.monotonic() > deadline:
                raise HostError(f"host helper did not answer {words[0]!r} within {timeout} s")
            if pump:
                pump()
            time.sleep(0.2)
        status, _, text = res.read_text().partition(" ")
        res.unlink()
        if status != "ok":
            raise HostError(f"host helper failed at {words[0]!r}: {text.strip()[:200]}")
        return text.strip()


class Tool:
    """The tool under test: one sampler connection plus the burst vmagent."""

    def __init__(self, env, data_dir, port, with_sampler=True):
        self.env = env
        self._conns = []
        self.sampler = None
        self.min_free, self._in_burst = None, False
        if with_sampler:
            self.sampler = Sampler(self._connect, time.monotonic)
        paths = glob.glob(SCRAPECFG_GLOB)
        if len(paths) != 1:
            raise RuntimeError(f"expected one rendered scrape config, found {len(paths)}")
        self.burst = Burst(Path(data_dir), env.remote_write_url(), os.environ["PMM_USER"], os.environ["PMM_PASS"],
                           port, Path(paths[0]), self.free)
        if self.sampler:
            self.sampler.sample(time.monotonic())
        self.burst.start()

    def _connect(self):
        conn = self.env.connect_pmm()
        self._conns.append(conn)
        return conn

    def free(self):
        """Free connections of the pmm user, as the guards see them."""
        free = self.sampler.free_connections() if self.sampler else self.env.pmm_free_root()
        if self._in_burst:                                 # unreadable counts as 0, as the guards see it
            self.min_free = free if self.min_free is None else min(self.min_free, free)
        return free

    def tick(self):
        if self.sampler:
            self.sampler.sample(time.monotonic())
        reason = self.burst.tick(time.monotonic(), self.free())
        if reason:
            self._in_burst = False
        return reason

    def begin(self, kind, seconds, service="lab-mysql"):
        self.min_free, self._in_burst = None, True
        try:
            self.burst.begin(service, kind, seconds)
        except BaseException:
            self._in_burst = False
            raise

    def end(self):
        self._in_burst = False
        self.burst.end()

    def memory(self):
        return proc_memory(self.pid)

    @property
    def pid(self):
        return self.burst.pid

    def rss(self):
        return self.burst.rss_bytes()

    def import_samples(self, lines):
        self.burst.import_samples(lines)

    def read_lock_pairs(self):
        return self.sampler.read_lock_pairs()

    def own_db_seconds(self):
        return self.sampler.own_db_seconds() if self.sampler else 0.0

    def close(self):
        self.burst.close()
        for conn in self._conns:
            try:
                conn.close()
            except Exception:                              # noqa: BLE001 - already dead is fine
                pass


class Env:
    def __init__(self):
        self.host = HostBroker()
        self._tools = 0
        self._root = None
        self._jobs = None

    def expected_jobs(self):
        """Job names of PMM's own rendered scrape config, read once (before anything is broken)."""
        if self._jobs is None:
            text = Path(glob.glob(SCRAPECFG_GLOB)[0]).read_text()
            self._jobs = {j["job_name"] for j in yaml.safe_load(text)["scrape_configs"]}
        return self._jobs

    # --- time ---
    def now(self):
        return time.monotonic()

    def wall(self):
        return time.time()

    def sleep(self, seconds):
        time.sleep(max(0.0, seconds))

    # --- PMM ---
    def query(self, expr, at=None):
        return pmmq.query(expr, at)

    def answers(self):
        """"up", "down" (the connection fails at once) or "slow" (no answer in 2 s, or an answer that is no result).

        Only a failed connection shows that PMM Server is gone. Short, because bursts must keep being ticked.
        """
        url = urllib.parse.urlsplit(os.environ["PMM_URL"])
        try:
            socket.create_connection((url.hostname, url.port or 443), timeout=2).close()
        except TimeoutError:
            return "slow"
        except OSError:                                    # refused, unreachable, or the name is gone
            return "down"
        normal, pmmq.TIMEOUT_S = pmmq.TIMEOUT_S, 2
        try:
            pmmq.query("up")
            return "up"
        except pmmq.PmmError:
            return "slow"
        finally:
            pmmq.TIMEOUT_S = normal

    def export(self, selector, start, end):
        return pmmq.export(selector, start, end)

    def remote_write_url(self):
        return os.environ["PMM_URL"].rstrip("/") + "/victoriametrics/api/v1/write"

    # --- MySQL ---
    def connect_pmm(self):
        return pymysql.connect(host="127.0.0.1", port=3306, user="pmm", password=os.environ["MYSQL_PMM_PASS"],
                               connect_timeout=2, read_timeout=2, write_timeout=2, autocommit=True)

    def root(self, sql):
        """Rows from a root connection; used only to observe, never by the tool itself."""
        for attempt in (0, 1):
            try:
                if self._root is None:
                    self._root = pymysql.connect(host="127.0.0.1", port=3306, user="root",
                                                 password=os.environ["MYSQL_ROOT_PASS"], autocommit=True,
                                                 connect_timeout=5, read_timeout=20, write_timeout=20)
                with self._root.cursor() as cur:
                    cur.execute(sql)
                    return cur.fetchall()
            except pymysql.err.MySQLError:
                try:
                    if self._root is not None:
                        self._root.close()
                except Exception:                          # noqa: BLE001 - dead connection
                    pass
                self._root = None
                if attempt:
                    raise

    def pmm_free_root(self):
        try:
            limit = int(self.root("SELECT max_user_connections FROM mysql.user WHERE user='pmm'")[0][0])
            used = int(self.root("SELECT CURRENT_CONNECTIONS FROM performance_schema.users WHERE USER='pmm'")[0][0])
            return max(0, limit - used)
        except Exception:                                  # noqa: BLE001 - unknown means none free
            return 0

    def new_tool(self, data_dir, port, with_sampler=True):
        return Tool(self, data_dir, port, with_sampler)

    # --- processes (shared pid namespace with atc-client) ---
    def processes(self):
        """{pid: (argv list, ppid, uid, cgroup)}; unreadable or vanished processes are skipped."""
        found = {}
        for path in glob.glob("/proc/[0-9]*"):
            pid = int(path.rsplit("/", 1)[1])
            try:
                argv = Path(path, "cmdline").read_bytes().split(b"\0")[:-1]
                status = Path(path, "status").read_text()
                cgroup = Path(path, "cgroup").read_text().strip().rsplit("/", 1)[-1]
            except OSError:
                continue
            if not argv:
                continue
            fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
            found[pid] = ([a.decode("utf-8", "replace") for a in argv], int(fields["PPid"]), int(fields["Uid"].split()[0]), cgroup)
        return found

    def pmm_client_process(self, name):
        """The pid of PMM client's own process, or None. Requires the same container as pmm-agent-entrypoint."""
        procs = self.processes()
        pid1 = procs.get(1)
        if pid1 is None or not pid1[0][0].endswith("pmm-agent-entrypoint"):
            return None
        for pid, (argv, ppid, uid, cgroup) in procs.items():
            if cgroup == pid1[3] and uid == os.getuid() and argv[0] == EXPORTERS_DIR + name:
                parent = procs.get(ppid)
                if parent and os.path.basename(parent[0][0]) == PMM_AGENT_BIN:
                    return pid
        return None

    def tool_vmagents(self, data_dir):
        return sorted(pid for pid, (argv, *_rest) in self.processes().items()
                      if argv[0] == VMAGENT and any(str(data_dir) in a for a in argv))

    def launchers(self, data_dir):
        return sorted(pid for pid, (argv, *_rest) in self.processes().items()
                      if any("burst_launcher.py" in a for a in argv) and any(str(data_dir) in a for a in argv))

    def kill(self, pid, sig):
        os.kill(pid, sig)

    def cpu_seconds(self, pid):
        """User plus system CPU seconds a process has used so far."""
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")

    # --- host numbers ---
    def loadavg(self):
        return list(os.getloadavg())

    def code_version(self):
        """One value for the spike code, lab.sh, the tool's Dockerfile and its image (the host knows the last three)."""
        return hashlib.sha256(f"{code_version()} {self.host('code', timeout=30)}".encode()).hexdigest()[:16]

    def unrelated_containers(self):
        return int(self.host("context", timeout=30))

    def spawn_controller(self, args):
        return subprocess.Popen([sys.executable, "-m", "spike.scenarios", "controller", *args],
                                stdin=subprocess.DEVNULL, start_new_session=True)

    def secrets(self):
        return [os.environ[k] for k in SECRET_ENV if os.environ.get(k)]


def proc_memory(pid):
    """{'VmRSS': bytes, 'RssAnon': bytes, 'RssFile': bytes} of a process."""
    fields = {}
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("VmRSS", "RssAnon", "RssFile", "VmHWM"):
            fields[key] = int(value.split()[0]) * 1024
    return fields
