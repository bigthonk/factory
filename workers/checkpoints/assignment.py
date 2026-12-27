"""Build one child assignment inside the checkpoint resume checks."""

from dataclasses import dataclass

from integrations.exograph.brief_candidates import Result
from integrations.exograph.brief_candidates.ranking import Report
from providers.contract import Request
from workers.assignment_evidence.briefing import Assignment, render

from .brief import _resuming


@dataclass(frozen=True, repr=False)
class Reference:
    """Private dispatcher binding. Only an approved report line can travel."""

    check: str
    evidence: str
    report: Report


def render_resumed(root, request: Request, *, current, required, candidates, review,
                   byte_limit, base="main", recipient=None, destination=None,
                   grants=None) -> Assignment:
    """Recheck the original request's lease, then reprice one full decision.

    Keep required outcomes independent of the currently readable inventory.
    For each admitted binding, review(reference) returns the current proposal
    Result for that exact reference. The renderer checks the proposal digest
    against the dispatcher's candidate map. Send only the returned wire.
    """
    with _resuming(root, request.id, issue=request.issue, current=current, base=base,
                   recipient=recipient, destination=destination, grants=grants) as brief:
        if (brief["status"] != "assessed" or required is None
                or candidates is None or review is None):
            return render(request, None, eligible=None, byte_limit=byte_limit)

        outcomes = frozenset(required)
        # Never derive a report, outcome or approval from a saved verdict.
        admitted = {name: check["evidence"] for name, check in brief["observations"].items()}
        admitted.update(brief.get("released", {}))
        eligible = {}
        results = []
        for digest, ref in candidates.items():
            if ref.check in admitted and admitted[ref.check] == ref.evidence:
                row = review(ref)
                # The renderer checks a set of digests. A pair of swapped
                # approvals must not satisfy that check for these bindings.
                if type(row) is Result and row.status == "approved" and row.digest != digest:
                    row = None
                results.append(row)
                eligible[digest] = ref.report

        # Ranking only the survivors would silently redefine the dispute.
        # Retain the results so an explicit proposal denial still takes
        # precedence over the generic incomplete marker.
        if {report.outcome for report in eligible.values()} != outcomes:
            eligible = None
        return render(request, results, eligible=eligible, byte_limit=byte_limit)
