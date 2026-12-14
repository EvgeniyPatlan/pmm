import re
from pathlib import Path

import pytest
import yaml

from spike.scrapecfg import COLLECTORS, RELABEL, Target, burst_config, mysql_targets

DATA = Path(__file__).parent / "data" / "vmagentscrapecfg.yml"


@pytest.fixture
def text():
    return DATA.read_text()


def test_one_target_per_mysql_service(text):           # hr, mr and lr jobs collapse
    assert [t.service_name for t in mysql_targets(text)] == ["lab-mysql"]


def test_target_carries_address_auth_and_identity(text):
    t = mysql_targets(text)[0]
    assert (t.address, t.scheme, t.metrics_path, t.username) == ("127.0.0.1:42002", "http", "/metrics", "pmm")
    assert t.password and t.labels["agent_type"] == "mysqld_exporter"
    assert "service_name" in t.labels and "node_name" in t.labels


def test_fixture_holds_no_real_secret(text):
    uuid = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
    fake = re.compile(r"00000000-0000-4000-8000-0000000000[0-9a-f]{2}")
    assert not [u for u in uuid.findall(text) if not fake.fullmatch(u)]
    assert not re.search(r"\b[0-9a-f]{32}\b", text)       # undashed machine IDs
    passwords = re.findall(r"password:\s*(\S+)", text)
    assert passwords and set(passwords) == {"REDACTED-TEST-PASSWORD"}


def test_malformed_mysql_target_names_the_job():
    base = yaml.safe_load(DATA.read_text())
    job = next(j for j in base["scrape_configs"] if j["job_name"].startswith("mysqld_exporter"))
    nopw = {"scrape_configs": [{**job, "basic_auth": {"username": "pmm"}}]}
    with pytest.raises(ValueError, match=job["job_name"]):
        mysql_targets(yaml.safe_dump(nopw))
    labels = {k: v for k, v in job["static_configs"][0]["labels"].items() if k != "service_name"}
    noname = {"scrape_configs": [{**job, "static_configs": [{**job["static_configs"][0], "labels": labels}]}]}
    with pytest.raises(ValueError, match=job["job_name"]):
        mysql_targets(yaml.safe_dump(noname))


def test_burst_job_keeps_identity_and_changes_job(text):
    job = yaml.safe_load(burst_config(mysql_targets(text)[0], COLLECTORS["locks"], 2))["scrape_configs"][0]
    assert job["job_name"] == "atc_burst" and job["scrape_interval"] == "2s"
    assert job["no_stale_markers"] is True
    assert job["params"]["collect[]"][0] == "global_status"
    assert job["static_configs"][0]["labels"]["service_name"] == "lab-mysql"


def test_burst_job_carries_auth_and_target(text):
    t = mysql_targets(text)[0]
    job = yaml.safe_load(burst_config(t, COLLECTORS["locks"], 2))["scrape_configs"][0]
    assert job["basic_auth"] == {"username": t.username, "password": t.password}
    assert job["static_configs"][0]["targets"] == [t.address]
    assert job["metrics_path"] == "/metrics" and job["honor_timestamps"] is False


def test_https_target_sets_tls(text):
    t = mysql_targets(text)[0]
    https = Target(**{**t.__dict__, "scheme": "https"})
    job = yaml.safe_load(burst_config(https, COLLECTORS["locks"], 2))["scrape_configs"][0]
    assert job["scheme"] == "https" and job["tls_config"] == {"insecure_skip_verify": True}


def test_collector_table_matches_spec(text):
    assert COLLECTORS["locks"] == ["global_status", "info_schema.processlist", "engine_innodb_status",
                                   "perf_schema.eventswaits"]
    assert all(c[0] == "global_status" for c in COLLECTORS.values())
    assert not any(n.startswith("custom_query") for c in COLLECTORS.values() for n in c)
    assert set(COLLECTORS) == {"locks", "connections", "disk", "query plan", "replication", "memory", "unknown"}


def test_every_collector_is_enabled_in_the_real_config(text):
    enabled = {c for j in yaml.safe_load(text)["scrape_configs"] if j["job_name"].startswith("mysqld_exporter")
               for c in j["params"]["collect[]"]}
    assert {c for cs in COLLECTORS.values() for c in cs} <= enabled


@pytest.mark.parametrize("bad", [[], ["custom_query.hr"], ["processlist"], ["global_status", "nonsense"],
                                 ["global_status", "info_schema.tables"],
                                 ["info_schema.processlist"],            # global_status must be first
                                 ["global_status", "custom_query.hr"]])
def test_unsafe_collectors_rejected(text, bad):        # Review Focus 4
    with pytest.raises(ValueError):
        burst_config(mysql_targets(text)[0], bad, 2)


def test_interval_below_two_seconds_rejected(text):
    with pytest.raises(ValueError):
        burst_config(mysql_targets(text)[0], COLLECTORS["locks"], 1)


def test_relabel_renames_burst_and_agent_series():
    rules = yaml.safe_load(RELABEL)
    assert [r["replacement"] for r in rules] == ["atc_burst_$1", "atc_agent_$1"]
