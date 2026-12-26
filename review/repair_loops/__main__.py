"""Report repair attempts that repeat a failure with nearly the same patch. Changes nothing."""
import argparse
import json
from pathlib import Path

from review.repair_loops.detect import detect
from review.route import load

SAMPLE = Path(__file__).with_name("fixtures") / "events.jsonl"


def label(signal):
    if signal["kind"] == "finding":
        return f"finding {signal['id']}"
    return "/".join(filter(None, (signal["check"], signal["test"]))) + f" [{signal['id']}]"


def brief(report):
    """One line per issue, then the evidence for warnings on its current revision."""
    for issue, row in report["issues"].items():
        head = row["attempts"][-1]
        yield f"{issue}: {row['recommendation']}; attempt {len(row['attempts'])} ({head['revision']})"
        if row["recommendation"] == "none":
            continue
        for warning in row["warnings"]:
            if warning["revision"] == head["revision"]:
                shown = ", ".join(f"{a['revision']} ({' '.join(a['events'])})" for a in warning["attempts"])
                yield f"  {label(warning['repeated'])} in {shown}"
        if row["recommendation"] == "cannot tell":
            for gap in head["missing"]:
                yield f"  {gap}"
            for item in head["undecided"]:
                yield f"  {label(item)} not comparable with {', '.join(item['compared_with'])}"


def main():
    parser = argparse.ArgumentParser(prog="python3 -m review.repair_loops", description=__doc__)
    parser.add_argument("events", nargs="?", default=SAMPLE, help="JSON Lines file (default: the sample)")
    parser.add_argument("--repeats", type=int, default=2, help="near-identical failures before a warning")
    parser.add_argument("--limit", type=int, default=5, help="the review router's limit")
    parser.add_argument("--brief", action="store_true", help="short text without error messages")
    args = parser.parse_args()
    try:
        report = detect(load(args.events), args.repeats, args.limit)
    except (OSError, ValueError, RecursionError) as error:
        parser.error(str(error))
    if not args.brief:
        return print(json.dumps(report, indent=2))
    for line in brief(report):  # names come from the input and could contain control characters
        print("".join(char if char.isprintable() else "?" for char in line))


if __name__ == "__main__":
    main()
