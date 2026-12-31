"""Inspect reviewed repair locations in a pre-existing local merge commit."""

import argparse
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import sys

from review.base_drift.compare import compare, locate, review_scope, snapshot, span, unknown
from review.merge_candidate.freshness import freshness, validate_id
from review.repair_scope.verify import Unavailable, commit, git, repository, unique


def inventory(plan):
    if not isinstance(plan, dict) or set(plan) - {"test_inputs"} != {
            "locations", "repair_checks", "candidate_checks"}:
        raise ValueError("expected locations and check inventories")
    targeted = plan["repair_checks"]
    if not isinstance(targeted, dict):
        raise ValueError("expected checks by finding")
    for checks in [plan["candidate_checks"], *targeted.values()]:
        if (not isinstance(checks, list) or not checks
                or any(not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", name)
                       for name in checks)
                or len(set(checks)) != len(checks)):
            raise ValueError("expected unique check IDs")
    return dict(repair_checks=targeted, candidate_checks=plan["candidate_checks"],
                independent_scope_and_regression_check=True)


def metadata(repo, size, oid):
    try:
        tree = commit(repo, size, oid).removeprefix(b"tree ").decode("ascii")
        header = git(repo, "cat-file", "commit", oid).partition(b"\n\n")[0]
        parents = [line[7:].decode("ascii") for line in header.split(b"\n")
                   if line.startswith(b"parent ")]
        if len(tree) != size or not re.fullmatch("[0-9a-f]+", tree):
            return None
        return dict(tree=tree, parents=parents)
    except (Unavailable, UnicodeError):
        return None


def bindings(objects, held, current_base, repaired):
    actual, reference, merge = (objects[key] for key in ("repaired", "reviewed", "candidate"))
    checks = {
        "repaired_parent": actual["parents"] == [held] if actual and held else None,
        "reviewed_parent": reference["parents"] == [held] if reference and held else None,
        "reviewed_tree": actual["tree"] == reference["tree"] if actual and reference else None,
        "candidate_parents": None,
    }
    if merge and current_base and repaired:
        checks["candidate_parents"] = (current_base != repaired
                                       and merge["parents"] == [current_base, repaired])
    return checks


def modes(repo, oid, allowed):
    # The base mapper checks regular-file content. Keep mode changes visible too.
    raw = git(repo, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", oid, "--", *allowed)
    result = dict.fromkeys(allowed)
    for entry in raw.split(b"\0"):
        if entry:
            header, name = entry.split(b"\t", 1)
            result[name.decode("utf-8")] = header.split()[0]
    return result


def reviewed_edits(before, after, old_modes, new_modes):
    """Inventory post-image ranges, retaining deletions as empty intervals."""
    for path in before:
        matcher = SequenceMatcher(None, before[path] or [], after[path] or [], autojunk=False)
        for op, _, _, start, end in matcher.get_opcodes():
            if op != "equal":
                yield dict(path=path, kind=op, after=[start, end])
        if old_modes[path] != new_modes[path] and (
                None not in (old_modes[path], new_modes[path]) or not (before[path] or after[path])):
            yield dict(path=path, kind="mode_or_empty_file", after=None)


def covers(origin, edit):
    if not origin or origin["path"] != edit["path"] or not edit["after"]:
        return False
    start, end = edit["after"]
    return origin["start"] - 1 <= start < end <= origin["end"]


def projected(mapping):
    if mapping and mapping["state"] not in ("insufficient", "deleted"):
        return mapping["candidates"][0]
    return None


def postimage(row):
    finding = row["finding"]
    if finding["side"] == "proposed":
        return span(finding["path"], finding["start"], finding["end"])
    return projected(row["counterpart"])


def assess(row, origin, edits, files, file_modes):
    if not origin:
        return unknown("uncertain_reviewed_location")
    if not any(covers(origin, edit) for edit in edits):
        return unknown("no_complete_reviewed_edit")
    direct = locate(files["reviewed"], files["candidate"], origin)
    if direct["state"] in ("insufficient", "overlap", "deleted"):
        return direct

    # A surviving copy at the old path must not hide a different resolution
    # at the location to which the base moved the code.
    hit = projected(direct)
    for key in ("from_proposed", "from_reviewed_base"):
        mapping = row[key]
        # Uncertain flanks in an older snapshot cannot invalidate a directly
        # supplied post-image. Keep the base review step, but veto competing hits.
        if mapping and mapping["state"] == "insufficient" and mapping["candidates"]:
            return unknown("uncertain_base_location", [hit])
        current = projected(mapping)
        if current and current != origin:
            onward = locate(files["current_base"], files["candidate"], current)
            if onward["state"] == "insufficient" or projected(onward) not in (None, hit):
                return unknown("competing_base_location", [hit])
    if file_modes["reviewed"][origin["path"]] != file_modes["candidate"][hit["path"]]:
        return dict(direct, state="mode_changed")
    return direct


def inspect(repo, held, reviewed, repaired, reviewed_base, current_base, candidate, allowed, plan,
            input_paths=None):
    renew = inventory(plan)
    pins = dict(held=held, reviewed=reviewed, repaired=repaired, reviewed_base=reviewed_base,
                current_base=current_base, candidate=candidate)
    for oid in pins.values():
        validate_id(oid)

    drift = compare(repo, reviewed_base, repaired, current_base, allowed, plan["locations"])
    rows = drift["locations"]
    if {row["finding"]["id"] for row in rows} != set(plan["repair_checks"]):
        raise ValueError("expected checks for exactly the supplied findings")
    allowed = drift["paths"]
    try:
        size = repository(repo)
    except Unavailable:
        size = None
    objects = {key: metadata(repo, size, oid) for key, oid in pins.items()}
    checks = bindings(objects, held, current_base, repaired)
    files, file_modes = {}, {}
    for key, oid in pins.items():
        files[key] = snapshot(repo, size, oid, allowed) if objects[key] else None
        if files[key] is not None:
            try:
                file_modes[key] = modes(repo, oid, allowed)
            except (Unavailable, UnicodeError):
                files[key] = None
    missing = sorted({key for key in pins if files[key] is None}
                     | {"repaired" if key == "proposed" else key for key in drift["unavailable"]})
    report = dict(pins=pins, paths=allowed, bindings=checks, unavailable=missing,
                  candidate_tree=objects["candidate"]["tree"] if objects["candidate"] else None,
                  locations=[], uncovered_edits=None, differs_from_both=None,
                  renew=renew, approval=False)
    origins = [postimage(row) for row in rows]
    edits = None
    if False in checks.values():
        problem = "binding_mismatch"
    elif missing or None in checks.values():
        problem = "missing_evidence"
    else:
        problem = None
        edits = list(reviewed_edits(files["held"], files["reviewed"],
                                    file_modes["held"], file_modes["reviewed"]))
        report["differs_from_both"] = [
            path for path in allowed
            if all((files["candidate"][path], file_modes["candidate"][path]) !=
                   (files[parent][path], file_modes[parent][path])
                   for parent in ("current_base", "repaired"))
        ]

    located = []
    for row, origin in zip(rows, origins):
        result = unknown(problem) if problem else assess(row, origin, edits, files, file_modes)
        state = result["state"]
        if state == "insufficient":
            status = "unlocatable"
        elif state in ("overlap", "deleted", "mode_changed"):
            status = "altered"
        else:
            status = "preserved"
        if status != "unlocatable":
            located.append(origin)
        action = "inspect_mode_change" if state == "mode_changed" else review_scope([result])
        report["locations"].append(dict(base_comparison=row, reviewed_location=origin,
                                        candidate=result, status=status, required_review=action))
    if edits is not None:
        report["uncovered_edits"] = [edit for edit in edits
                                     if not any(covers(origin, edit) for origin in located)]
    report["freshness"] = freshness(repo, pins, renew, plan.get("test_inputs", {}),
                                    allowed, input_paths, problem)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    for name in ("held", "reviewed", "repaired", "reviewed-base", "current-base", "candidate"):
        parser.add_argument("--" + name)
    parser.add_argument("--path", action="append", required=True)
    parser.add_argument("--input-path", action="append",
                        help="authorize an additional test input outside the location search")
    parser.add_argument("plan", type=Path)
    args = parser.parse_args()
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8"), object_pairs_hook=unique)
        report = inspect(args.repo, args.held, args.reviewed, args.repaired, args.reviewed_base,
                         args.current_base, args.candidate, args.path, plan, args.input_path)
    except (OSError, ValueError, RecursionError):
        print("Invalid or unauthorized input. Independent review required.", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
