"""Preview one build decision using a fictional fleet and no dispatch."""
import argparse
import json
from dataclasses import asdict
from time import time

from scheduling.pressure.gate import Gate, Policy, Work

from .sampler import Sample, sample


def preview(reading, now):
    gate = Gate(Policy(cap=5))
    proposal = Work("orchard", "search", "blue", "build")
    snapshot = reading.snapshot(ci_wait=0, pending_reviews=1, running=(), reserved=(), claims=())
    result = gate.poll(now, snapshot, (proposal,))
    return {
        "sample": {**asdict(reading), "host_percent": reading.host_percent},
        "synthetic_fleet_preview": {
            "gate_percent": snapshot.host_percent,
            "reason": result.decisions[0].reason,
            "next_evaluation": result.next_evaluation,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local", metavar="WORKSPACE",
                        help="opt in to reading local Linux counters and workspace disk space")
    args = parser.parse_args()
    if args.local is None:
        reading = Sample(20, None, 2, 30, 55, 512 * 1024**2, 100)
        now = 20
    else:
        reading = sample(args.local)
        now = int(time() // 60)
    print(json.dumps(preview(reading, now), indent=2))


if __name__ == "__main__":
    main()
