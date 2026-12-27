"""Compare bounded briefing selectors on one frozen snapshot, offline."""
import json
from collections import Counter
from pathlib import Path

from metrics.memory.hybrid.rules import DEFAULT_BYTES, DEFAULT_ITEMS, _select
from metrics.memory.report import FIXTURES, InputError, is_count, unique_fields
from metrics.memory.selection import validate

HOLDOUT = Path(__file__).with_name("fixtures")
ARMS = ("title", "path", "hybrid")
PAIRS = (("path", "title"), ("hybrid", "title"), ("hybrid", "path"))


def _totals():
    return dict(tasks=0, relevant=0, **{
        arm: dict(selected=0, missed=0, false_inclusions=0, bytes=0,
                  blocked=0, over_budget=0, scope_violations=0)
        for arm in ARMS
    }, **{
        f"{arm}_vs_{base}": dict(recovered=0, displaced=0)
        for arm, base in PAIRS
    })


def _record(group, selections, relevant, eligible, refs):
    group["tasks"] += 1
    group["relevant"] += len(relevant)
    for arm, (selected, blocked, candidates) in selections.items():
        counts = group[arm]
        counts["selected"] += len(selected)
        counts["missed"] += len(relevant - selected)
        counts["false_inclusions"] += len(selected - relevant)
        counts["bytes"] += sum(refs[key]["bytes"] for key in selected)
        counts["blocked"] += len(blocked)
        counts["over_budget"] += candidates - len(selected)
        counts["scope_violations"] += len(selected - eligible)
    for arm, base in PAIRS:
        delta = group[f"{arm}_vs_{base}"]
        current, previous = selections[arm][0], selections[base][0]
        delta["recovered"] += len(relevant & (current - previous))
        delta["displaced"] += len(relevant & (previous - current))


def _build(snapshot, annotations, byte_limit, item_limit):
    tasks, refs, labels = validate(snapshot, annotations)
    overall, by_case, missing = _totals(), {}, Counter()
    for issue, task in tasks.items():
        gaps = [key for key, value in task.items() if value is None]
        selections = None
        if not gaps:
            selections = _select(task, refs, snapshot["baseline"], byte_limit, item_limit)
            if selections is None:
                gaps.append("bytes")
        label = labels.get(issue)
        if label is None or label["relevant"] is None:
            gaps.append("labels")
        if gaps:
            missing.update(gaps)
            continue

        case = by_case.setdefault(label["case"], _totals())
        for group in (overall, case):
            _record(group, selections, set(label["relevant"]), set(task["eligible"]), refs)
    return dict(baseline=snapshot["baseline"], byte_limit=byte_limit, item_limit=item_limit,
                tasks=len(tasks), unscored=len(tasks) - overall["tasks"], missing=dict(missing),
                overall=overall if overall["tasks"] else None, by_case=by_case)


def _read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_fields)


def audit(snapshot, labels, *, authorized=False, byte_limit=DEFAULT_BYTES, item_limit=DEFAULT_ITEMS):
    """Require explicit audit access before opening either local file."""
    if authorized is not True:
        raise InputError("audit access required")
    if not is_count(byte_limit) or not is_count(item_limit):
        raise InputError("invalid budget")
    try:
        return _build(_read(snapshot), _read(labels), byte_limit, item_limit)
    except (OSError, ValueError, RecursionError):
        raise InputError("invalid or unreadable selection input") from None
