"""Dashboard demo report: the demo log's fault windows, judged from PMM through a fake query function."""
import pytest

from spike import demo_report as D

LOG = """\
2026-12-11T10:00:00Z demo start order=lock,plan,conn load=16 warm_s=300 fault_s=180 spacing_s=1200
2026-12-11T10:00:01Z load start 16
2026-12-11T10:00:05Z | load 16 percent = 201 tps
2026-12-11T10:05:05Z fault start lock
2026-12-11T10:05:09Z | ready
2026-12-11T10:08:05Z fault stop lock
2026-12-11T10:25:05Z fault start plan
2026-12-11T10:28:05Z fault stop plan
2026-12-11T10:45:05Z fault start conn
2026-12-11T10:45:09Z fault failed conn
2026-12-11T10:48:05Z fault stop conn
2026-12-11T10:48:06Z load stop
2026-12-11T10:48:07Z demo end
"""
T = 1796983200.0                                      # 2026-12-11T10:00:00Z


def test_parse_log_finds_the_windows():
    doc = D.parse_log(LOG)
    assert doc["start"] == T and doc["end"] == T + 48 * 60 + 7
    assert [(w["kind"], w["start"] - T, w["end"] - T, w["failed"]) for w in doc["windows"]] == [
        ("lock", 305, 485, False), ("plan", 1505, 1685, False), ("conn", 2705, 2885, True)]


def test_parse_log_closes_an_interrupted_window_at_the_last_line():
    doc = D.parse_log("2026-12-11T10:00:00Z demo start\n2026-12-11T10:05:00Z fault start plan\n"
                      "2026-12-11T10:06:00Z | ready\n")
    assert [(w["kind"], w["end"] - T) for w in doc["windows"]] == [("plan", 360)]


@pytest.mark.parametrize("text", ["", "no timestamps here\n", "2026-12-11T10:00:00Z fault stop lock\n"])
def test_parse_log_rejects_a_log_without_fault_windows(text):
    with pytest.raises(ValueError, match="no fault"):
        D.parse_log(text)


def vec(value, **labels):
    return {"metric": labels, "value": [T, str(value)]}


class FakePmm:
    """Answers by the first matching metric name; records (expr, at) as PMM would see them."""

    def __init__(self, answers):
        self.answers, self.queries = answers, []

    def __call__(self, expr, at=None):
        self.queries.append((expr, at))
        for part, value in self.answers.items():
            if part in expr:
                return value(expr, at) if callable(value) else value
        return []


def by_window(per_kind):
    """A metric whose answer depends on the window the query ends in: per_kind maps a window start offset to rows."""
    def answer(expr, at):
        for offset, rows in per_kind.items():
            if T + offset <= at <= T + offset + 400:
                return rows
        return []
    return answer


def pmm():
    return FakePmm({
        "atc_incident_start_timestamp_seconds": [vec(T + 314, id="i-lock"), vec(T + 20, id="i-load"),
                                                 vec(T - 4000, id="i-old")],
        "atc_incident_end_timestamp_seconds": [vec(T + 200, id="i-load"), vec(T + 560, id="i-lock")],
        "atc_incident_info": [vec(1, id="i-lock", type="locks", cause="lock_contention", confidence="high"),
                              vec(1, id="i-load", type="load", cause="unknown", confidence="low")],
        "atc_burst_active": by_window({305: [vec(1)], 1505: [vec(0)]}),
        "atc_guard_active": by_window({305: [vec(0, guard="cooldown")], 2705: [vec(1, guard="connections"),
                                                                              vec(1, guard="cooldown")]}),
        "atc_blocked_sessions": by_window({305: [vec(37)], 1505: [vec(0)]}),
        "atc_signal_value": by_window({305: [vec(1.1, signal="qps"), vec(14.5, signal="lock_wait"),
                                             vec(3.25, signal="threads_running"), vec(2, signal="latency_p99")]}),
    })


def test_incidents_are_read_over_the_whole_demo_and_keep_their_labels():
    q = pmm()
    doc = D.parse_log(LOG)
    got = D.incidents(q, doc, now=T + 7200)
    assert [(i["id"], i["start"] - T, i["type"], i["confidence"]) for i in got] == [
        ("i-load", 20, "load", "low"), ("i-lock", 314, "locks", "high")]          # i-old began before the demo
    expr, at = q.queries[0]
    assert at == doc["end"] + D.SETTLE_S and f"[{int(at - doc['start']) + 1}s]" in expr


def test_incidents_never_query_the_future():
    q = pmm()
    doc = D.parse_log(LOG)
    D.incidents(q, doc, now=doc["end"] + 5)
    assert all(at <= doc["end"] + 5 for _e, at in q.queries)


def test_window_facts():
    q = pmm()
    lock, plan, conn = D.parse_log(LOG)["windows"]
    f = D.window_facts(q, lock, now=T + 7200)
    assert f == {"burst": 1, "guards": [], "blocked": 37.0,
                 "signals": [("lock_wait", 14.5), ("threads_running", 3.25), ("latency_p99", 2.0)]}
    assert D.window_facts(q, plan, now=T + 7200)["burst"] == 0
    f = D.window_facts(q, conn, now=T + 7200)
    assert f["burst"] is None and f["guards"] == ["connections", "cooldown"] and f["blocked"] is None


def test_judge():
    assert D.judge([{"id": "x"}], {"burst": 1}, failed=False) == "captured"
    assert D.judge([], {"burst": 1}, failed=False) == "burst, no incident"
    assert D.judge([], {"burst": 0}, failed=False) == "nothing recorded"
    assert D.judge([], {"burst": None}, failed=False) == "no agent data in PMM"
    assert D.judge([{"id": "x"}], {"burst": 1}, failed=True) == "fault did not start"


def test_report_markdown():
    text = D.report(LOG, pmm(), now=T + 7200, name="demo-x.log")
    assert text.startswith("# Demo report: demo-x.log\n")
    lock = text.split("## lock")[1].split("## plan")[0]
    assert "captured" in lock and "`i-lock` locks / lock_contention / high, start 10:05:14Z (+9 s)" in lock
    assert "burst active: yes" in lock and "guards active: none" in lock and "max blocked sessions: 37" in lock
    assert "lock_wait 14.5, threads_running 3.25, latency_p99 2" in lock
    plan = text.split("## plan")[1].split("## conn")[0]
    assert "nothing recorded" in plan and "incidents: none" in plan and "burst active: no" in plan
    conn = text.split("## conn")[1].split("## Unexpected")[0]
    assert "fault did not start" in conn and "guards active: connections, cooldown" in conn
    assert "max blocked sessions: no data" in conn and "burst active: no data" in conn
    unexpected = text.split("## Unexpected incidents")[1]
    assert "`i-load` load / unknown / low, start 10:00:20Z" in unexpected and "i-lock" not in unexpected


def test_report_with_no_unexpected_incident_says_none():
    q = pmm()
    q.answers["atc_incident_start_timestamp_seconds"] = [vec(T + 314, id="i-lock")]
    assert D.report(LOG, q, now=T + 7200, name="x").rstrip().endswith("none")


def test_an_incident_open_when_the_fault_starts_counts_for_the_window():
    q = pmm()                                      # opened as unknown 108 s before the lock fault, typed later
    q.answers["atc_incident_start_timestamp_seconds"] = [vec(T + 197, id="i-early")]
    q.answers["atc_incident_end_timestamp_seconds"] = [vec(T + 600, id="i-early")]
    q.answers["atc_incident_info"] = [vec(1, id="i-early", type="locks", cause="lock_contention", confidence="clear")]
    text = D.report(LOG, q, now=T + 7200, name="x")
    lock = text.split("## lock")[1].split("## plan")[0]
    assert "captured" in lock and "`i-early` locks / lock_contention / clear, start 10:03:17Z (open 108 s before the fault)" in lock
    assert "i-early" not in text.split("## Unexpected incidents")[1]


def test_an_incident_that_ended_before_the_fault_stays_unexpected():
    text = D.report(LOG, pmm(), now=T + 7200, name="x")
    assert "i-load" not in text.split("## lock")[1].split("## plan")[0]


def test_main_writes_the_markdown_next_to_the_log(tmp_path, monkeypatch, capsys):
    log = tmp_path / "demo-1.log"
    log.write_text(LOG)
    monkeypatch.setattr(D.pmmq, "query", pmm())
    assert D.main([str(log)]) == 0
    md = (tmp_path / "demo-1.md").read_text()
    assert md.startswith("# Demo report: demo-1.log") and md == capsys.readouterr().out


def test_main_reports_an_unreachable_pmm_without_a_traceback(tmp_path, monkeypatch):
    log = tmp_path / "demo-1.log"
    log.write_text(LOG)

    def down(expr, at=None):
        raise D.pmmq.PmmError("cannot reach PMM for /prometheus/api/v1/query: TimeoutError")
    monkeypatch.setattr(D.pmmq, "query", down)
    with pytest.raises(SystemExit, match="cannot reach PMM"):
        D.main([str(log)])
    assert not (tmp_path / "demo-1.md").exists()


PG_LOG = """\
2026-12-11T10:00:00Z demo start order=lock,pg:lock load=16 warm_s=0 fault_s=60 spacing_s=120 tail_s=0 pg_load=10
2026-12-11T10:00:01Z load start 16
2026-12-11T10:00:02Z pg load start 10
2026-12-11T10:00:05Z fault start lock
2026-12-11T10:01:05Z fault stop lock
2026-12-11T10:02:05Z fault start pg:lock
2026-12-11T10:02:09Z | fault lock: one holder, 20 waiters, 60 s
2026-12-11T10:03:05Z fault stop pg:lock
2026-12-11T10:03:06Z load stop
2026-12-11T10:03:07Z pg load stop
2026-12-11T10:03:08Z demo end
"""


def test_parse_log_keeps_the_pg_prefix():
    doc = D.parse_log(PG_LOG)
    assert [(w["kind"], w["start"] - T, w["end"] - T) for w in doc["windows"]] == [("lock", 5, 65), ("pg:lock", 125, 185)]
    assert [D.engine_of(w["kind"]) for w in doc["windows"]] == ["mysql", "postgresql"]


def test_window_facts_read_only_the_fault_engine():
    q = FakePmm({})
    mysql, pg = D.parse_log(PG_LOG)["windows"]
    D.window_facts(q, mysql, now=T + 7200)
    D.window_facts(q, pg, now=T + 7200)
    exprs = [e for e, _at in q.queries]
    assert len(exprs) == 8
    assert all('{engine="mysql"}[' in e for e in exprs[:4])
    assert all('{engine="postgresql"}[' in e for e in exprs[4:])


def test_an_incident_counts_only_for_a_window_of_its_engine():
    mysql, pg = D.parse_log(PG_LOG)["windows"]
    i = {"id": "lab-pg-1-1", "start": T + 130, "end": T + 200, "engine": "postgresql"}
    assert D.in_window(i, pg) and not D.in_window({**i, "start": T + 10}, mysql)
    assert D.in_window({**i, "start": T + 10, "engine": None}, mysql)


def test_report_names_the_pg_window():
    q = FakePmm({"atc_incident_start_timestamp_seconds": [vec(T + 128, id="lab-pg-1-1")],
                 "atc_incident_info": [vec(1, id="lab-pg-1-1", type="locks", cause="lock_contention",
                                           confidence="likely", engine="postgresql")]})
    text = D.report(PG_LOG, q, now=T + 7200, name="demo-pg.log")
    assert "faults: lock, pg:lock." in text
    pg_part = text.split("## pg:lock")[1].split("##")[0]
    assert "`lab-pg-1-1` locks" in pg_part
    assert "`lab-pg-1-1`" not in text.split("## lock")[1].split("## pg:lock")[0]
