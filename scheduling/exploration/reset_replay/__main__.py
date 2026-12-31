"""Offline examples using the exploration scheduler's synthetic route."""
import json

from scheduling.exploration.__main__ import CANDIDATE
from scheduling.exploration.scheduler import Allocation
from scheduling.runway.replay import samples

from .replay import Tick, compare


SPARE = Allocation("spare-only", "plan", 1, 5, 120)
RESERVED = Allocation("reserved", "plan", 1, 5, 120)


def tick(minute, reset=300, *, short=8, weekly=12, week_reset=10080, held=0, priority=False):
    rows = samples(minute, short, weekly, reset, week_reset)
    return Tick(minute, tuple(dict(row, units="tokens") for row in rows), held, priority)


def examples():
    early = [tick(298), tick(299), tick(300, 600), tick(301, 600)]
    late = [tick(m, 301) for m in range(298, 301)] + [tick(301, 601)]
    missing = early[:2] + [Tick(300, (), 0, False), early[-1]]
    burst = early[:2] + [tick(300, 600, weekly=4), tick(301, 600, weekly=4)]
    for name, ticks, policy, arrival in (
            ("early", early, SPARE, None),
            ("late", late, SPARE, None),
            ("unconfirmed", missing, RESERVED, None),
            ("allocated", early, RESERVED, None),
            ("mid_slice", early, SPARE, 299 * 60 + 15),
            ("weekly_burst", burst, RESERVED, 300 * 60 + 15)):
        yield name, compare(ticks, start=299, envelope=CANDIDATE,
                            allocation=policy, arrival=arrival)


if __name__ == "__main__":
    for name, result in examples():
        print(json.dumps(dict(case=name, **result)))
