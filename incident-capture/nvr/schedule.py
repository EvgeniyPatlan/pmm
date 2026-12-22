"""Fault schedule (design section 0): faults 30-90 s with 15-60 s ramps, 60-180 s gaps, 4:1 harmful:harmless."""
import random
from dataclasses import dataclass

HARMFUL = ("lock", "conn", "cpu", "query")
HARMLESS = ("spike",)
WARMUP_S = 600          # normals need 10 min before the first fault
HARMLESS_SHARE = 0.2


@dataclass(frozen=True)
class Event:
    kind: str
    start_s: float
    ramp_s: float
    hold_s: float
    intensity: float

    @property
    def end_s(self) -> float:
        return self.start_s + self.ramp_s + self.hold_s


def draw_events(rng: random.Random, hours: float, kinds: tuple[str, ...] | None = None,
                harmful: tuple[str, ...] = HARMFUL, harmless: tuple[str, ...] = HARMLESS) -> list[Event]:
    if kinds is None:
        kinds = harmful + harmless
    bad = [k for k in kinds if k in harmful]
    ok = [k for k in kinds if k in harmless]
    limit = hours * 3600.0
    events: list[Event] = []
    t = WARMUP_S + rng.uniform(60, 180)
    while True:
        total = rng.uniform(30, 90)
        ramp = rng.uniform(15, min(60.0, total))
        kind = rng.choice(ok) if ok and (not bad or rng.random() < HARMLESS_SHARE) else rng.choice(bad)
        ev = Event(kind, round(t, 1), round(ramp, 1), round(total - ramp, 1), round(rng.uniform(0.5, 1.0), 2))
        if ev.end_s > limit:
            return events
        events.append(ev)
        t = ev.end_s + rng.uniform(60, 180)
