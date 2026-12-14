"""Derive burst scrape jobs from pmm-agent's rendered vmagent scrape config."""
from dataclasses import dataclass, field

import yaml

MIN_INTERVAL_S = 2

# Spec 7.6, with the exporter's real collector names. global_status is always first.
COLLECTORS: dict[str, list[str]] = {
    "locks": ["global_status", "info_schema.processlist", "engine_innodb_status", "perf_schema.eventswaits"],
    "connections": ["global_status", "info_schema.processlist"],
    "disk": ["global_status", "perf_schema.file_events", "perf_schema.eventswaits", "engine_innodb_status"],
    "query plan": ["global_status", "perf_schema.eventsstatements"],
    "replication": ["global_status", "slave_status"],
    "memory": ["global_status", "perf_schema.memory_events"],
    "unknown": ["global_status", "info_schema.processlist", "engine_innodb_status"],
}
ALLOWED = frozenset(c for cs in COLLECTORS.values() for c in cs)

RELABEL = """\
- source_labels: [job, __name__]
  regex: 'atc_burst;(.+)'
  target_label: __name__
  replacement: 'atc_burst_$1'
- source_labels: [job, __name__]
  regex: 'atc_agent;(up|scrape_.+)'
  target_label: __name__
  replacement: 'atc_agent_$1'
"""


@dataclass(frozen=True)
class Target:
    service_name: str
    address: str
    scheme: str
    metrics_path: str
    username: str
    password: str = field(repr=False)
    labels: dict[str, str]


def mysql_targets(text: str) -> list[Target]:
    """One Target per MySQL exporter service; its hr, mr and lr jobs collapse."""
    found: dict[str, Target] = {}
    for job in yaml.safe_load(text).get("scrape_configs", []):
        for sc in job.get("static_configs", []):
            labels = {k: str(v) for k, v in (sc.get("labels") or {}).items()}
            if labels.get("agent_type") != "mysqld_exporter" or not sc.get("targets"):
                continue
            auth = job.get("basic_auth") or {}
            if not auth.get("password") or not labels.get("service_name"):
                raise ValueError(f"malformed mysqld job {job.get('job_name')}: needs basic_auth password and service_name")
            key = labels.get("service_id") or labels["service_name"]
            if key in found:
                continue
            found[key] = Target(
                service_name=labels["service_name"], address=sc["targets"][0],
                scheme=job.get("scheme", "http"), metrics_path=job.get("metrics_path", "/metrics"),
                username=auth.get("username", ""), password=auth.get("password", ""), labels=labels)
    return list(found.values())


def _check(collectors: list[str], interval_s: int) -> None:
    if interval_s < MIN_INTERVAL_S:
        raise ValueError(f"interval {interval_s}s is below the {MIN_INTERVAL_S}s minimum")
    if not collectors or collectors[0] != "global_status":
        raise ValueError("global_status must be the first collector")
    bad = [c for c in collectors if c not in ALLOWED]
    if bad:
        raise ValueError(f"collectors not allowed: {bad}")


def burst_config(t: Target, collectors: list[str], interval_s: int) -> str:
    """A vmagent scrape config with one atc_burst job for the target."""
    _check(collectors, interval_s)
    job = {
        "job_name": "atc_burst",
        "honor_timestamps": False,
        "no_stale_markers": True,
        "params": {"collect[]": list(collectors)},
        "scrape_interval": f"{interval_s}s",
        "scrape_timeout": f"{interval_s - 1}s",
        "metrics_path": t.metrics_path,
        "scheme": t.scheme,
        "static_configs": [{"targets": [t.address], "labels": dict(t.labels)}],
        "basic_auth": {"username": t.username, "password": t.password},
        "follow_redirects": False,
    }
    if t.scheme == "https":
        job["tls_config"] = {"insecure_skip_verify": True}  # PMM exporters use a self-signed certificate
    return yaml.safe_dump({"global": {}, "scrape_configs": [job]}, sort_keys=False)
