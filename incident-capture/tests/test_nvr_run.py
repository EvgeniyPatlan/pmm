import json

from nvr.run import record, trial_events
from nvr.schedule import HARMFUL, HARMLESS


class Broker:
    def __init__(self):
        self.calls = []

    def __call__(self, *words, **kw):
        self.calls.append(words)
        return "clean" if words[0] == "clean" else "ok"


class Actions:
    intensity = 1.0

    def __init__(self):
        self.calls = []

    def level(self, kind, frac):
        self.calls.append(kind)

    def stop(self, kind):
        pass


def fake_recorder_conn():
    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, args=None):
            pass

        def fetchall(self):
            return []

    class Conn:
        def cursor(self):
            return Cur()

        def close(self):
            pass
    return Conn()


def test_run_writes_all_files_and_stops_cleanly(tmp_path, monkeypatch):
    monkeypatch.setattr("nvr.faults.host_load", lambda *a: 0.0)  # the real host may be busy
    broker = Broker()
    events = {n: trial_events(("spike",), start_s=0.5, gap_s=0.2, ramp_s=0.3, hold_s=0.2) for n in (1, 2, 3)}
    record("dev", hours=3 / 3600, out=tmp_path, seed=5, broker=broker,
           recorder_conn=lambda host: fake_recorder_conn, actions_for=lambda n: Actions(),
           events_for=lambda n, rng: events[n], period=0.2)
    for n in (1, 2, 3):
        assert (tmp_path / f"rec-db{n}.jsonl").read_text().strip()
        phases = [json.loads(x)["phase"] for x in (tmp_path / f"inject-db{n}.jsonl").read_text().splitlines()]
        assert phases[:2] == ["start", "ramped"] and "clean" in phases
    meta = json.loads((tmp_path / "meta.json").read_text())
    assert meta["set"] == "dev" and meta["seed"] == 5 and len(meta["loads"]) >= 3
    assert meta["finished"] is True
    assert [c[0] for c in broker.calls].count("load") >= 3
    assert all(c[0] != "load" or 20 <= c[2] <= 70 for c in broker.calls)


def test_trial_events_cover_each_kind_once():
    ev = trial_events(HARMFUL + HARMLESS)
    assert [e.kind for e in ev] == list(HARMFUL + HARMLESS)
    assert all(b.start_s > a.end_s for a, b in zip(ev, ev[1:]))


def test_trial_events_take_an_intensity():
    assert {e.intensity for e in trial_events(HARMFUL, intensity=0.5)} == {0.5}
