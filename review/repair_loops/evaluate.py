"""Score the detector against hand-written labels for the synthetic sample."""
import argparse
import json
from pathlib import Path

from review.repair_loops.detect import detect
from review.route import load

FIXTURES = Path(__file__).with_name("fixtures")


def score(events, labels, threshold):
    """A label lists the revisions that repeated a failure without a new hypothesis."""
    if not isinstance(labels, dict) or not all(
            isinstance(row, dict) and isinstance(row.get("repeats"), list)
            and all(isinstance(name, str) for name in row["repeats"]) for row in labels.values()):
        raise ValueError("each label needs a list of revisions in 'repeats'")
    report = detect(events, threshold)
    if report["issues"].keys() != labels.keys():
        raise ValueError("labels and events name different issues")
    result = {"repeats": threshold, "issues": len(labels), "attempts": 0, "labelled": 0, "correct": [],
              "false_alarms": [], "missed": [], "undecided": [],
              "undecided_without_a_label": [], "potentially_avoidable": []}
    for issue, row in report["issues"].items():
        expected = set(labels[issue]["repeats"])
        revisions = [attempt["revision"] for attempt in row["attempts"]]
        if not expected <= set(revisions):
            raise ValueError(f"label for {issue!r} names an unknown revision")
        result["attempts"] += len(revisions)
        result["labelled"] += len(expected)
        for attempt in row["attempts"]:
            name, status = attempt["revision"], attempt["status"]
            if status == "repeat":
                result["correct" if name in expected else "false_alarms"].append(name)
            elif name in expected:
                result["undecided" if status == "cannot tell" else "missed"].append(name)
            elif status == "cannot tell":
                result["undecided_without_a_label"].append(name)
        # An attempt counts only if it was a repeat and the warning before it was right as well.
        informed = {w["revision"] for w in row["warnings"] if expected & set(w["warned_before"])}
        result["potentially_avoidable"] += [r for r in revisions if r in expected & informed]
    return result


def main():
    parser = argparse.ArgumentParser(prog="python3 -m review.repair_loops.evaluate", description=__doc__)
    parser.add_argument("events", nargs="?", default=FIXTURES / "events.jsonl")
    parser.add_argument("labels", nargs="?", type=Path, default=FIXTURES / "labels.json")
    args = parser.parse_args()
    try:
        events, labels = load(args.events), json.loads(args.labels.read_text(encoding="utf-8"))
        results = [score(events, labels, threshold) for threshold in (2, 3)]
    except (OSError, ValueError, RecursionError) as error:
        parser.error(str(error))
    print(f"{results[0]['issues']} synthetic issues, {results[0]['attempts']} attempts, "
          f"{results[0]['labelled']} labelled repeats")
    for result in results:
        print(f"--repeats {result['repeats']}")
        for key in ("correct", "false_alarms", "missed", "undecided",
                    "undecided_without_a_label", "potentially_avoidable"):
            names = ", ".join(result[key]) or "-"
            print(f"  {key.replace('_', ' ')}: {len(result[key])} ({names})")


if __name__ == "__main__":
    main()
