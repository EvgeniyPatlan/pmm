import pytest
import yaml
from conftest import pmm_value, rendered_scrape_config, root_query

pytestmark = pytest.mark.lab


def test_mysql_exporter_is_up_in_pmm():
    assert pmm_value('mysql_up{service_name="lab-mysql"}') == 1


def test_service_is_local_and_push():
    jobs = yaml.safe_load(open(rendered_scrape_config()))["scrape_configs"]
    targets = [t for j in jobs if j["job_name"].startswith("mysqld_exporter")
               for sc in j["static_configs"] for t in sc["targets"]]
    assert targets, "no mysqld_exporter job in the rendered config"
    assert all(t.startswith("127.0.0.1:") for t in targets), targets


def test_pmm_user_limit_is_ten():
    assert root_query("SELECT max_user_connections FROM mysql.user WHERE user='pmm'") == 10
