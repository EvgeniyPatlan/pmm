"""Policy start counts over a window, from PMM's VictoriaMetrics (the 24 h shadow run of round 4, ruling R6).

`python -m spike.starts <from> <to>` (Unix seconds or ISO-8601 UTC) prints the increase of
atc_policy_starts_total for the rules and assist policies and whether assist <= 1.05 * rules.
"""
import math
import sys
from datetime import datetime, timezone

from spike import pmmq

SLACK = 1.05
EXPR = 'increase(atc_policy_starts_total{{policy="{policy}"}}[{window}s])'


def parse_time(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def _total(result: list, policy: str) -> float:
    """Sum over the returned series. The agent exports the counter for every policy it runs, zero included, so
    no series is a fault (for example a refused model running rules), never zero starts."""
    if not result:
        raise ValueError(f'no atc_policy_starts_total{{policy="{policy}"}} series in the window')
    total = 0.0
    for series in result:
        v = float(series["value"][1])
        if not math.isfinite(v):
            raise ValueError(f"the query returned {series['value'][1]!r}, not a number")
        total += v
    return total


def compare(start: float, end: float, query=None) -> dict:
    query = query or pmmq.query
    if end <= start:
        raise ValueError("the window must end after it starts")
    window = int(round(end - start))
    got = {p: _total(query(EXPR.format(policy=p, window=window), at=end), p) for p in ("rules", "assist")}
    return {**got, "limit": SLACK * got["rules"], "ok": got["assist"] <= SLACK * got["rules"] + 1e-9}


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: python -m spike.starts <from> <to>", file=sys.stderr)
        return 2
    try:
        out = compare(parse_time(args[0]), parse_time(args[1]))
    except (ValueError, pmmq.PmmError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"rules starts:  {out['rules']:.2f}\nassist starts: {out['assist']:.2f}\n"
          f"assist <= 1.05 * rules: {'yes' if out['ok'] else 'no'} (limit {out['limit']:.2f})")
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
