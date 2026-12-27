"""Map held findings across three local Git snapshots for independent review."""

import argparse
import json
from pathlib import Path
import re
import sys

from review.repair_scope.verify import Unavailable, commit, git, repository, unique
from review.route import paths


def read_file(repo, oid, path):
    """None means a proven absent entry. Never follow a link or open the checkout."""
    entry = git(repo, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", oid, "--", path)
    if not entry:
        return None
    header, _, name = entry.partition(b"\t")
    if name != path.encode("utf-8") + b"\0":
        raise Unavailable("unexpected tree entry")
    mode, kind, blob = header.split()
    if mode not in (b"100644", b"100755") or kind != b"blob":
        raise Unavailable("non-regular file")
    data = git(repo, "cat-file", "blob", blob)
    if b"\0" in data:
        raise Unavailable("binary file")
    data.decode("utf-8")
    # Count only LF as Git does, retaining terminators (including a missing final LF).
    parts = data.split(b"\n")
    return [part + b"\n" for part in parts[:-1]] + (parts[-1:] if parts[-1] else [])


def snapshot(repo, size, oid, allowed):
    try:
        commit(repo, size, oid)
        return {path: read_file(repo, oid, path) for path in allowed}
    except (Unavailable, UnicodeError):
        return None


def span(path, start, end):
    return dict(path=path, start=start, end=end)


def matches(files, block):
    """Include overlapping occurrences, even in the same file."""
    for path, lines in files.items():
        if lines is None:
            continue
        for i, line in enumerate(lines):
            if line == block[0] and lines[i:i + len(block)] == block:
                yield span(path, i + 1, i + len(block))


def unknown(reason, candidates=None):
    return dict(state="insufficient", reason=reason, candidates=candidates)


def boundary(source, target, index):
    """Map a flanking line only if it uniquely identifies both ends."""
    line = source[index]
    if source.count(line) == target.count(line) == 1:
        return target.index(line)
    return None


def original_region(path, source, target, start, end):
    """Bound a possible replacement by unique neighbours or file edges."""
    if not target:
        return []
    left = boundary(source, target, start - 1) if start else -1
    right = boundary(source, target, end) if end < len(source) else len(target)
    if left is None or right is None or left >= right:
        return None
    return [] if left + 1 == right else [span(path, left + 2, right)]


def locate(before, after, location):
    if location is None:
        return unknown("no_unique_origin")
    if before is None or after is None:
        return unknown("snapshot_unavailable")
    path = location["path"]
    start, end = location["start"] - 1, location["end"]
    source = before[path]
    if source is None or end > len(source):
        return unknown("invalid_origin")

    block = source[start:end]
    hits = list(matches(after, block))
    if len(hits) > 1:
        return unknown("multiple_matches", hits)
    if any(hit != location for hit in matches(before, block)):
        return unknown("repeated_origin", hits)

    region = original_region(path, source, after[path], start, end)
    if hits:
        hit = hits[0]
        # A copy elsewhere can coexist with an edit at the old location.
        if hit != location and region is None:
            return unknown("uncertain_boundaries", hits)
        if region and (hit["path"] != path or hit["start"] < region[0]["start"]
                       or hit["end"] > region[0]["end"]):
            return unknown("competing_edit", hits + region)
        target = after[hit["path"]]
        left, right = hit["start"] - 1, hit["end"]
        adjacent = (source[max(0, start - 1):start] != target[max(0, left - 1):left]
                    or source[end:end + 1] != target[right:right + 1])
        if hit != location:
            state = "moved"
        elif adjacent:
            state = "adjacent"
        else:
            state = "untouched"
        return dict(state=state, candidates=hits, adjacent_changed=adjacent)

    if region is None:
        return unknown("uncertain_boundaries")
    return dict(state="overlap" if region else "deleted", candidates=region)


def review_scope(results):
    states = {result["state"] for result in results}
    if "insufficient" in states:
        return "reconstruct_location"
    if "deleted" in states:
        return "inspect_removal_and_intent"
    if "overlap" in states:
        return "compare_both_edits"
    if "moved" in states or "adjacent" in states:
        return "inspect_surrounding_code"
    return "recheck_finding"


def reconcile(snapshots, finding):
    side = finding["side"]
    other = "proposed" if side == "reviewed_base" else "reviewed_base"
    origin = span(finding["path"], finding["start"], finding["end"])
    counterpart = locate(snapshots[side], snapshots[other], origin)
    # A repeated origin can leave just one candidate. Never chain through it.
    mapped = None
    if counterpart["state"] not in ("insufficient", "deleted"):
        mapped = counterpart["candidates"][0]
    current = snapshots["current_base"]
    comparisons = {"counterpart": counterpart,
                   "from_" + side: locate(snapshots[side], current, origin)}
    if counterpart["state"] == "deleted":
        comparisons["from_" + other] = None  # No counterpart to project.
    else:
        comparisons["from_" + other] = locate(snapshots[other], current, mapped)
    return dict(finding=finding, **comparisons,
                required_review=review_scope(r for r in comparisons.values() if r is not None))


def compare(repo, reviewed_base, proposed, current_base, allowed, findings):
    if not (Path(repo) / ".git").exists():
        raise ValueError("expected a local worktree root")
    allowed = paths({"paths": allowed})
    if not isinstance(findings, list) or not findings:
        raise ValueError("expected a nonempty finding list")
    for row in findings:
        if (not isinstance(row, dict) or set(row) != {"id", "side", "path", "start", "end"}
                or not isinstance(row["id"], str) or not re.fullmatch(r"[\w-]{1,80}", row["id"], re.ASCII)
                or row["side"] not in ("reviewed_base", "proposed") or row["path"] not in allowed
                or type(row["start"]) is not int or type(row["end"]) is not int
                or not 1 <= row["start"] <= row["end"]):
            raise ValueError("invalid or unauthorized finding location")

    pins = dict(reviewed_base=reviewed_base, proposed=proposed, current_base=current_base)
    if any(oid is not None and (not isinstance(oid, str) or
           not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid)) for oid in pins.values()):
        raise ValueError("expected full lowercase object IDs")
    try:
        size = repository(repo)
    except Unavailable:
        size = None
    snapshots = {key: snapshot(repo, size, oid, allowed) if size else None
                 for key, oid in pins.items()}
    return dict(pins=pins, paths=allowed,
                unavailable=[key for key, files in snapshots.items() if files is None],
                locations=[reconcile(snapshots, row) for row in findings])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--reviewed-base")
    parser.add_argument("--proposed")
    parser.add_argument("--current-base")
    parser.add_argument("--path", action="append", required=True)
    parser.add_argument("findings", type=Path)
    args = parser.parse_args()
    try:
        rows = json.loads(args.findings.read_text(encoding="utf-8"), object_pairs_hook=unique)
        report = compare(args.repo, args.reviewed_base, args.proposed, args.current_base,
                         args.path, rows)
    except (OSError, ValueError, RecursionError):
        print("Invalid or unauthorized input. Independent review required.", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
