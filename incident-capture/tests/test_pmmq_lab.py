"""Live checks of query/export against the lab server (read-only metric reads)."""
import time

import pytest

from spike.pmmq import PmmError, export, query

pytestmark = pytest.mark.lab


def test_query_instant_vector_from_live_server():
    result = query('mysql_up{service_name="lab-mysql"}')
    assert result and float(result[0]["value"][1]) == 1


def test_query_at_a_past_time_uses_seconds():
    result = query('mysql_up{service_name="lab-mysql"}', at=time.time() - 120)
    assert result and abs(result[0]["value"][0] - (time.time() - 120)) < 5


def test_query_bad_expression_raises_without_credentials():
    import os
    with pytest.raises(PmmError) as e:
        query("bad(")
    assert "400" in str(e.value) and os.environ["PMM_PASS"] not in str(e.value)


def test_export_returns_millisecond_timestamps_for_requested_seconds():
    end = time.time()
    start = end - 120
    series = export('mysql_up{service_name="lab-mysql"}', start, end)
    assert series
    metric, timestamps, values = max(series, key=lambda s: len(s[1]))   # the 5 s series, not the 60 s one
    assert metric["__name__"] == "mysql_up" and len(timestamps) == len(values) > 3
    assert all(start * 1000 - 1000 <= t <= end * 1000 + 1000 for t in timestamps)
    assert set(values) == {1.0}
