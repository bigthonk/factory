"""Compare two release coverage reports for one approved capability."""
import json

from metrics.handoff_audit.inputs import require
from metrics.release_coverage import capability


_TRANSITIONS = {
    True: {True: "preserved", False: "confirmed_broken", None: "newly_missing"},
    False: {True: "recovered", False: "still_broken", None: "now_unknown"},
    None: {True: "newly_verified", False: "newly_failed", None: "still_unknown"},
}


def _change(before, after):
    regression = None
    if before is True and after is not None:
        regression = not after
    return dict(change=_TRANSITIONS[before][after], regression=regression)


def _checks(finding):
    withdrawn = finding["withdrawn"]
    return dict(included_in_tag=finding["included_in_tag"],
                artifact_verified=finding["artifact_verified"],
                installed_working=finding["installed_working"],
                available=None if withdrawn is None else not withdrawn)


def _snapshot(root, spec, releases, receipts, tag, saved):
    """Replay the exact single-tag query. A redacted report alone cannot bind a package."""
    report = capability.report(root, dict(spec, tags=[tag]),
                               [r for r in releases if r["tag"] == tag],
                               [r for r in receipts if r["tag"] == tag])
    if saved is not None:
        # Python equality alone would accept 1 for true and 0 for false.
        require(json.dumps(saved, sort_keys=True) == json.dumps(report, sort_keys=True))
        report = saved
    release, = report["releases"]
    summary = dict(tag=tag, verified=release["verified"], release_ref=None, asset_ref=None)
    for i, export in enumerate(releases):
        if export["tag"] == tag:
            summary["release_ref"] = f"releases#/{i}"
            for j, asset in enumerate(export["assets"]):
                if asset["platform"] == spec["platform"]:
                    summary["asset_ref"] = f"releases#/{i}/assets/{j}"
    return summary, release["rows"]


def _evidence(row, finding, references):
    key = (finding["tag"], row["acceptance"]["id"], row["revision"], row["probe"])
    ref = references.get(key)
    # Mismatched or unbound receipts explain an unknown, never a probe verdict.
    matched = finding["installed_working"] is not None
    return dict(finding, receipt_ref=ref if matched else None,
                unused_receipt_ref=None if matched else ref)


def compare(root, spec, releases, receipts, *, reports=()):
    """Compare exactly two ordered tags, optionally checking two saved coverage outputs."""
    # Validate the entire pair before splitting so nothing outside scope gets filtered away.
    queries = capability._queries(spec)
    require(len(spec["tags"]) == 2)
    capability._exports(queries, releases)
    capability._receipts(queries, receipts)
    require(len(reports) in (0, 2) and all(isinstance(r, dict) for r in reports))
    references = {
        (r["tag"], r["acceptance_id"], r["revision"], r["probe"]): f"receipts#/{i}"
        for i, r in enumerate(receipts)
    }
    (before, old), (after, new) = (
        _snapshot(root, spec, releases, receipts, tag, saved)
        for tag, saved in zip(spec["tags"], reports or (None, None))
    )
    rows = []
    for row, left, right in zip(spec["rows"], old, new):
        previous, current = _checks(left), _checks(right)
        stages = {k: _TRANSITIONS[previous[k]][current[k]] for k in previous}
        rows.append(dict(name=row["name"], required=row["required"], stages=stages,
                         before=_evidence(row, left, references),
                         after=_evidence(row, right, references),
                         **_change(left["verified"], right["verified"])))
    return dict(capability=spec["capability"], platform=spec["platform"],
                before=before, after=after, rows=rows,
                **_change(before["verified"], after["verified"]))
