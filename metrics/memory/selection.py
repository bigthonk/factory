"""Compare two briefing selectors locally. Print only fixed labels and counts."""
import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

from dispatcher.conflicts.paths import pattern
from metrics.memory.brief_rules import compare
from metrics.memory.report import FIXTURES, InputError, is_count, unique_fields
from metrics.scorecard.scorecard import is_name

CASES = ("vague_title", "shared_filename", "renamed_code", "irrelevant_keyword", "other")
ARMS = ("title", "path")


def require(condition):
    if not condition:
        raise InputError("invalid selection input")


def fields(row, expected):
    require(isinstance(row, dict) and row.keys() == set(expected))


def index(rows, key, expected):
    require(isinstance(rows, list))
    result = {}
    for row in rows:
        fields(row, expected)
        name = row[key]
        require(is_name(name) and name not in result)
        result[name] = row
    return result


def strings(items):
    require(isinstance(items, list) and all(isinstance(x, str) and x.strip() for x in items))
    require(len(items) == len(set(items)))
    return items


def check_ids(items, references):
    require(set(strings(items)) <= references.keys())


def validate(snapshot, annotations):
    fields(snapshot, ("snapshot", "baseline", "references", "tasks"))
    fields(annotations, ("snapshot", "labels"))
    require(is_name(snapshot["snapshot"]) and snapshot["snapshot"] == annotations["snapshot"])
    require(snapshot["baseline"] in ("keywords", "captured"))
    refs = index(snapshot["references"], "id", ("id", "keywords", "paths", "bytes"))
    for ref in refs.values():
        for word in strings(ref["keywords"]):
            require(re.fullmatch(r"[^\W_]+", word.casefold()))
        for path in strings(ref["paths"]):
            pattern(path, literal=True)
        size = ref["bytes"]
        require(size is None or (is_count(size) and size > 0))

    keys = ["issue", "title", "writes", "eligible"]
    if snapshot["baseline"] == "captured":
        keys.append("title_hits")
    tasks = index(snapshot["tasks"], "issue", keys)
    labels = index(annotations["labels"], "issue", ("issue", "case", "relevant"))
    require(labels.keys() <= tasks.keys())
    for issue, task in tasks.items():
        if task["title"] is not None:
            require(isinstance(task["title"], str) and task["title"].strip())
        if task["writes"] is not None:
            for path in strings(task["writes"]):
                pattern(path)
        for key in ("eligible", "title_hits"):
            if task.get(key) is not None:
                check_ids(task[key], refs)
        if issue in labels:
            label = labels[issue]
            require(label["case"] in CASES)
            if label["relevant"] is not None:
                check_ids(label["relevant"], refs)
                if task["eligible"] is not None:
                    require(set(label["relevant"]) <= set(task["eligible"]))
    return tasks, refs, labels


def totals():
    return dict(tasks=0, relevant=0, recovered=0, lost=0, **{
        arm: dict(selected=0, missed=0, false_inclusions=0, bytes=0,
                  unknown_sizes=0, blocked=0, scope_violations=0)
        for arm in ARMS})


def record(group, selections, relevant, eligible, refs):
    group["tasks"] += 1
    group["relevant"] += len(relevant)
    title, path = (selections[arm][0] for arm in ARMS)
    group["recovered"] += len(relevant & (path - title))
    group["lost"] += len(relevant & (title - path))
    for arm, (selected, blocked) in selections.items():
        counts = group[arm]
        counts["selected"] += len(selected)
        counts["missed"] += len(relevant - selected)
        counts["false_inclusions"] += len(selected - relevant)
        counts["blocked"] += len(blocked)
        counts["scope_violations"] += len(selected - eligible)
        for key in selected:
            size = refs[key]["bytes"]
            if size is None:
                counts["unknown_sizes"] += 1
                counts["bytes"] = None
            elif counts["bytes"] is not None:
                counts["bytes"] += size


def _build(snapshot, annotations):
    tasks, refs, labels = validate(snapshot, annotations)
    overall, breakdown, missing = totals(), {}, Counter()
    for issue, task in tasks.items():
        label = labels.get(issue)
        gaps = [key for key, value in task.items() if value is None]
        if label is None or label["relevant"] is None:
            gaps.append("labels")
        if gaps:
            missing.update(gaps)
            continue
        selections = compare(task, refs, snapshot["baseline"])
        case = breakdown.setdefault(label["case"], totals())
        for group in (overall, case):
            record(group, selections, set(label["relevant"]), set(task["eligible"]), refs)
    return dict(rules="v1", baseline=snapshot["baseline"], tasks=len(tasks),
                unscored=len(tasks) - overall["tasks"], missing=dict(missing),
                overall=overall if overall["tasks"] else None, by_case=breakdown)


def audit(snapshot, labels, *, authorized=False):
    """Read two private local files only after the caller confirms audit access."""
    if authorized is not True:
        raise InputError("audit access required")
    try:
        def read(path):
            text = Path(path).read_text(encoding="utf-8")
            return json.loads(text, object_pairs_hook=unique_fields)

        return _build(read(snapshot), read(labels))
    except (OSError, ValueError, RecursionError):
        raise InputError("invalid or unreadable selection input") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--fixture", action="store_true", help="run the synthetic holdout")
    parser.add_argument("--authorized", action="store_true", help="confirm access to both files")
    parser.add_argument("--snapshot")
    parser.add_argument("--labels")
    args = parser.parse_args(argv)
    try:
        if args.fixture and args.snapshot is None and args.labels is None:
            result = audit(FIXTURES / "selection.json", FIXTURES / "selection_labels.json",
                           authorized=True)
        elif not args.fixture and args.snapshot and args.labels:
            result = audit(args.snapshot, args.labels, authorized=args.authorized)
        else:
            parser.error("choose --fixture or supply --authorized --snapshot FILE --labels FILE")
    except InputError as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
