"""Loads recordings into per-service arrays. The test set is refused unless the freeze exists and every frozen
artifact still has the hash written at freeze time (design 7, 8)."""
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from nvr import engines
from nvr.features import Normals, features
from nvr.truth import labels

RESULTS = Path(os.environ.get("NVR_RESULTS", "/work/results/nvr"))
CODE_DIR = Path(__file__).resolve().parent
TEST_SETS = ("test", "test2", "test3", "test4", "pg-test1")
FREEZE_FILES = {"test4": "freeze-round4.json", "pg-test1": "freeze-pg2.json"}   # every other test set is sealed by freeze.json
# pg-test1 is round PG-2's: round PG-1 (freeze-pg1.json) failed on dev and never opens it (ruling S13)
SERVICES = (1, 2, 3)
DEFAULT_ENGINE = "mysql"
KIND_AFTER_S = 60


class Refused(RuntimeError):
    pass


@dataclass
class ServiceData:
    svc: str
    run: str
    t: np.ndarray
    X: np.ndarray
    missing: np.ndarray
    labels: list
    kinds: dict = field(default_factory=dict)
    onsets: dict = field(default_factory=dict)    # (svc, label start) -> injected fault start (design 16)
    faults: list = field(default_factory=list)    # (start, stop, kind) of every injected fault
    aux: list | None = None                       # one engine Aux per row; None when not loaded


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def code_hashes() -> dict:
    """Every .py under nvr/, vendor/ included (the networks are rebuilt with vendor/nn.py)."""
    return {str(p.relative_to(CODE_DIR)): sha256(p) for p in sorted(CODE_DIR.rglob("*.py"))
            if "__pycache__" not in p.parts}


def freeze_path(test_set: str) -> Path:
    return RESULTS / FREEZE_FILES.get(test_set, "freeze.json")


def check_freeze(path: Path | None = None) -> dict:
    """`path` is the freeze file (default freeze.json); frozen artifact paths are relative to RESULTS."""
    path = Path(path) if path is not None else RESULTS / "freeze.json"
    if not path.exists():
        raise Refused(f"no {path.name}: the test set stays sealed until everything is frozen")
    doc = json.loads(path.read_text())
    for rel, want in doc["hashes"].items():
        p = RESULTS / rel
        if not p.exists() or sha256(p) != want:
            raise Refused(f"frozen artifact changed or missing: {rel}")
    now = code_hashes()
    if now != doc.get("code"):
        raise Refused("code changed since the freeze: " + ", ".join(sorted(
            k for k in set(now) | set(doc.get("code", {})) if now.get(k) != doc.get("code", {}).get(k))))
    return doc


def _jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a line cut by a crash
    return out


def fault_windows(inject: list[dict]) -> list[tuple]:
    windows, open_ = [], {}
    for row in inject:
        if row["phase"] == "start":
            open_[row["kind"]] = row["t"]
        elif row["phase"] == "stop" and row["kind"] in open_:
            windows.append((open_.pop(row["kind"]), row["t"], row["kind"]))
    # a fault the recording ended (or was cut) inside runs to the end
    windows += [(t, float("inf"), kind) for kind, t in open_.items()]
    return sorted(windows)


def _explain(windows: list[tuple], incidents: list) -> tuple[dict, dict]:
    """Kind and fault start of the fault each incident started under (or within KIND_AFTER_S after)."""
    kinds, onsets = {}, {}
    for inc in incidents:
        hit = next(((s, k) for s, e, k in windows if s <= inc.start <= e + KIND_AFTER_S), None)
        kinds[(inc.svc, inc.start)] = hit[1] if hit else "unexplained"
        if hit:
            onsets[(inc.svc, inc.start)] = hit[0]
    return kinds, onsets


def run_engine(run_dir: Path) -> engines.Engine:
    """The engine a run was recorded with: meta.json "engine", mysql when the key (or the file) is absent."""
    try:
        meta = json.loads((Path(run_dir) / "meta.json").read_text())
    except (OSError, json.JSONDecodeError):
        meta = {}
    return engines.get(meta.get("engine", DEFAULT_ENGINE))


def load_run(run_dir: Path, frozen_normals: bool = False, engine: engines.Engine | None = None
             ) -> list[ServiceData]:
    if Path(run_dir).parent.name in TEST_SETS:
        check_freeze(freeze_path(Path(run_dir).parent.name))
    engine = engine or run_engine(run_dir)
    out = []
    for n in SERVICES:
        svc = f"{engine.svc_prefix}{n}"
        rows = _jsonl(run_dir / f"rec-{svc}.jsonl")
        truth_path = run_dir / f"truth-{svc}.log"
        if not rows or not truth_path.exists():
            continue
        t, X, missing, aux = features(rows, Normals(frozen=frozen_normals, n_signals=len(engine.signals)), engine)
        incs = labels(engine.parse_truth(truth_path), svc)
        windows = fault_windows(_jsonl(run_dir / f"inject-{svc}.jsonl"))
        kinds, onsets = _explain(windows, incs)
        out.append(ServiceData(svc, run_dir.name, t, X, missing, incs, kinds, onsets, windows, aux))
    return out


def load_set(name: str, frozen_normals: bool = False) -> list[ServiceData]:
    if name in TEST_SETS:
        check_freeze(freeze_path(name))
    base = RESULTS / name
    if not base.is_dir():
        return []
    out = []
    for run_dir in sorted(p for p in base.iterdir() if (p / "meta.json").exists()):
        out += load_run(run_dir, frozen_normals)
    return out
