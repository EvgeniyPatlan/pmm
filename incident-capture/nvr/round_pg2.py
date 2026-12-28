"""Round PG-2 (ruling S13): round PG-1 again on the same pg-dev recordings, with a PostgreSQL cut grid that reaches
above 0.95. `python -m nvr.round_pg2 freeze --lab-commit <sha>` tunes on pg-dev and writes the pre-registration
(results/nvr/freeze-pg2.json); `python -m nvr.round_pg2 score` judges the sealed pg-test1 set once. Baseline,
pass rule, band, scale and hold grids are round PG-1's; freeze and score are round PG-1's code (imported)."""
import argparse
import json
import sys

from nvr import data, round_pg1
from nvr.freeze import CUT_GRID
from nvr.round4 import _lab_commit
from nvr.round_pg1 import BAND_HI, BAND_LO, DEV_SET, HOLD_GRID, MIN_FAULTS, PASS_RULE, SCALE_GRID, TEST_SET

FREEZE_NAME = "freeze-pg2.json"
OUT_DIR = "round_pg2"
MODEL_NAME = "classifier_postgresql_pg2.json"
# PG-1's grid stopped at 0.95, where the perceptron still fired about twice the budget on pg-dev; the dev-only
# curve (task 9c) crosses the band between 0.96 and 0.97 in shadow and needs cuts up to 0.995 in the assist.
FINE_CUTS = (0.96, 0.965, 0.97, 0.975, 0.98, 0.985, 0.99, 0.993, 0.995, 0.997, 0.998, 0.999)
PG_CUT_GRID = list(CUT_GRID) + list(FINE_CUTS)
NAMES = round_pg1.RoundNames("PG-2", FREEZE_NAME, OUT_DIR, MODEL_NAME, "pg2", "pmm")

__all__ = ["BAND_HI", "BAND_LO", "DEV_SET", "HOLD_GRID", "PASS_RULE", "SCALE_GRID", "TEST_SET", "PG_CUT_GRID",
           "freeze", "score", "main"]


def freeze(dev: list, lab_commit: str, dev_runs: list) -> dict:
    return round_pg1.freeze(dev, lab_commit, dev_runs, names=NAMES, cut_grid=PG_CUT_GRID)


def score(min_faults: int = MIN_FAULTS) -> int:
    return round_pg1.score_round(NAMES, min_faults)


def _dev() -> list:
    return data.load_set(DEV_SET)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="nvr.round_pg2")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("freeze")
    f.add_argument("--lab-commit", required=True, type=_lab_commit)
    sub.add_parser("score")
    a = ap.parse_args(argv)
    if a.cmd == "score":
        return score()
    dev = _dev()
    if not dev:
        raise SystemExit("no dev recordings")
    params = freeze(dev, a.lab_commit, sorted({s.run for s in dev}))
    print(json.dumps({"freeze": str(data.RESULTS / FREEZE_NAME), "budget": params["budget_fire_s_per_calm_h"],
                      "assist": params["assist"], "shadow_cut": params["shadow_cut"], "matched": params["matched"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
