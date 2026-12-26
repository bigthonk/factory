"""Preview idle capacity from a trusted local snapshot."""
import argparse
import json
from pathlib import Path

from dispatcher.plan import unique
from .planner import preview


def render(report):
    stats = report["forecast"]
    delay = stats["starvation_minutes"]
    eta = "unknown" if delay is None else f"{delay} min"
    depth = stats["ready_per_slot"]
    yield (f"Minute {report['minute']}  ready/eligible slot "
           f"{depth if depth is not None else 'unknown'}  starvation {eta} ({stats['basis']})")
    for name, slot in report["slots"].items():
        compute = "online" if slot["online"] else "offline"
        spend = "included" if slot["permitted"] else "denied"
        yield (f"{name} [{slot['provider']} {compute}, spend {spend}] "
               f"{slot['reason']} - {slot['action']}")
    for source, why in report["unknowns"].items():
        yield f"Unknown {source} ({why})"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, nargs="?",
                        default=Path(__file__).with_name("sample.json"))
    parser.add_argument("--json", action="store_true", help="print the versioned report")
    args = parser.parse_args()
    try:
        data = json.loads(args.snapshot.read_text(encoding="utf-8"), object_pairs_hook=unique)
        report = preview(data)
    except (ValueError, OSError, RecursionError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else "\n".join(render(report)))


if __name__ == "__main__":
    main()
