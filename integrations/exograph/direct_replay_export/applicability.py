"""Read-only applicability check for verified South evidence."""
from dataclasses import dataclass
from typing import Dict

from experiments.direct_replay.adapter import Access, INPUTS
from experiments.proposal_intake.gap import check_export
from experiments.proposal_intake.gap_demo import PREMISE, SOUTH, SURVEY
from experiments.proposal_intake.intake import Premise, _index
from providers.contract import is_count, strict_json

from .evidence import verify


@dataclass(frozen=True)
class Decision:
    """One trusted dispatcher snapshot of the reviewed request and effective inputs."""
    premise: Premise
    access: Access
    threshold_mm: int
    inputs: Dict[str, str]


def _readable(decision, current, now):
    # The same recipient must still be able to read BOTH sets of pins. A
    # revised source can have the same ref, so keep the two views separate.
    if not isinstance(decision, Decision) or not isinstance(current, Access):
        return False
    access = decision.access
    if (not isinstance(access, Access) or not isinstance(decision.premise, Premise)
            or (access.recipient, access.attempt_id) != (current.recipient, current.attempt_id)
            or not is_count(access.observed_at) or access.observed_at != now
            or not is_count(access.expires_at) or access.observed_at >= access.expires_at
            or not isinstance(access.granted_projects, frozenset)
            or not all(isinstance(p, str) and p.strip() for p in access.granted_projects)
            or not isinstance(current.granted_projects, frozenset)):
        return False
    # Check before even reporting a malformed procedure (intake validates
    # the procedure before checking its references).
    expected = _index(decision.premise.sources)
    available = _index(access.readable)
    return (expected and available and all(
        source.project in access.granted_projects and source.project in current.granted_projects
        and available.get(ref) == source for ref, source in expected.items()))


def _reference_gaps(premise):
    """On failed pin validation name only known, authorized original refs."""
    original = strict_json(SOUTH)
    revised = strict_json(premise.proposal)
    gaps = []
    for field in ("decision_refs", "evidence_refs"):
        pins = revised[field]
        if not isinstance(pins, list) or not all(isinstance(pin, str) for pin in pins):
            gaps.append(field)
            continue
        for pin in original[field]:
            if pin not in pins:
                ref = pin.rsplit("@", 1)[0]
                suffix = ".revision" if any(p.startswith(ref + "@") for p in pins) else ""
                gaps.append(f"{field}[{ref}]" + suffix)
    return gaps or ["references"]


def _request_changes(premise, compatibility):
    """Intake already compared the procedure and both predictions to SURVEY."""
    # A cost ceiling constrains a new run. It cannot alter an observation.
    names = {"supported": "hypotheses.yes.predict", "refuted": "hypotheses.no.predict"}
    changed = [names.get(field, field) for field in compatibility.fields if field != "max_cost"]
    original = strict_json(SOUTH)
    revised = strict_json(premise.proposal)
    if original["question"].rsplit("\n", 2)[0] != revised["question"].rsplit("\n", 2)[0]:
        changed.append("question")

    before, after = _index(PREMISE.sources), _index(premise.sources)
    for field in ("decision_refs", "evidence_refs"):
        old = {pin.rsplit("@", 1)[0] for pin in original[field]}
        new = {pin.rsplit("@", 1)[0] for pin in revised[field]}
        for ref in sorted(old | new):
            name = f"{field}[{ref}]"
            if ref not in old or ref not in new:
                changed.append(name)
            else:
                if before[ref].project != after[ref].project:
                    changed.append(name + ".project")
                if before[ref].revision != after[ref].revision:
                    changed.append(name + ".revision")
    return changed


def check(directory, receipt, *, approval=None, current=None, now=None,
          thresholds=None, decision=None):
    """Reverify the original and compare it with a fresh authorized Decision.

    thresholds is an independent trusted index of original minimum depths
    in millimetres by artifact digest. v1 carries only pass/fail readings.
    """
    if not _readable(decision, current, now):
        return {"status": "withheld"}
    review = check_export(decision.premise.proposal, premise=decision.premise,
                          current=decision.access.readable,
                          granted_projects=decision.access.granted_projects,
                          executor=SURVEY, cost_unit=SURVEY["cost_unit"])
    history = verify(directory, SOUTH, receipt, approval=approval, current=current, now=now)
    if history["status"] == "withheld":
        return history

    report = dict(history=history["status"], applicability="incomplete", changed=[], missing=[])
    if history["status"] == "incomplete":
        report["missing"].append("evidence")
        return report

    changed, missing = report["changed"], report["missing"]
    if review.status in ("compatible", "unsupported"):
        changed.extend(_request_changes(decision.premise, review))
    elif review.fields == ("references",):
        missing.extend(_reference_gaps(decision.premise))
    else:
        missing.extend(review.fields or ("request",))

    original = thresholds.get(receipt["sha256"]) if isinstance(thresholds, dict) else None
    if not is_count(original, 1):
        missing.append("original.threshold_mm")
    if not is_count(decision.threshold_mm, 1):
        missing.append("threshold_mm")
    elif is_count(original, 1) and decision.threshold_mm != original:
        changed.append("threshold_mm")

    inputs = decision.inputs
    if type(inputs) is not dict:
        missing.append("inputs")
    else:
        for run, expected in INPUTS:
            value = inputs.get(run)
            if not isinstance(value, str) or not value.strip():
                missing.append(f"inputs.{run}")
            elif value != expected:
                changed.append(f"inputs.{run}")
        if inputs.keys() - dict(INPUTS).keys():
            changed.append("inputs.extra")

    if missing:
        return report
    if changed:
        report["applicability"] = "changed"
    elif history["status"] == "open":
        report["applicability"] = "open"
    else:
        report.update(applicability="applicable", outcome=history["result"]["outcome"])
    return report
