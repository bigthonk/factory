"""Report independent ready inventory from a local JSON export."""
import argparse
import json
from pathlib import Path

from dispatcher.plan import unique
from .example import example
from .report import preview


def minutes(value):
    return f"{value:.2f}".rstrip("0").rstrip(".")


def render(report):
    for name, row in report["projects"].items():
        stock, forecast = row["inventory"], row["forecast"]
        if stock is None:
            why = ", ".join(f"{key} {value}" for key, value in sorted(row["unknown"].items()))
            yield f"{name}  UNKNOWN  refresh inventory ({why})"
            continue
        if row["deficit"]:
            action = f"REFILL NOW +{row['deficit']}"
        elif forecast["minutes"] is None:
            action = f"refill time unknown ({forecast['basis']})"
        else:
            action = (f"refill in ~{minutes(forecast['minutes'])} min "
                      f"({minutes(forecast['faster_minutes'])}–"
                      f"{minutes(forecast['slower_minutes'])} min)")
        history = forecast["sample_problem"] or f"age {forecast['sample_age']} min"
        yield (f"{name}  {stock['open']} open, {stock['ready']} ready, "
               f"{stock['independent']}/{row['target']} independent  "
               f"{action}  start sample {history}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", nargs="?", type=Path, help="omit for the synthetic replay")
    parser.add_argument("--minute", type=int, help="current minute on the export clock")
    parser.add_argument("--json", action="store_true", help="include issue-level exclusions")
    args = parser.parse_args()
    if args.snapshot and args.minute is None:
        parser.error("supply --minute for a saved snapshot")
    try:
        data = (json.loads(args.snapshot.read_text(encoding="utf-8"), object_pairs_hook=unique)
                if args.snapshot else example())
        report = preview(data, 60 if args.minute is None else args.minute)
    except (OSError, ValueError, RecursionError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else "\n".join(render(report)))


if __name__ == "__main__":
    main()
