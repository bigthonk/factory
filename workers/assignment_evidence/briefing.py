"""Fit one decision's approved references into the fixture's final assignment."""
import json
from dataclasses import dataclass, replace

from integrations.exograph.brief_candidates import Result
from integrations.exograph.brief_candidates.ranking import Report, Selection, rank
from providers.contract import Request, strict_json

from . import serialize


FIELD = "evidence_references"
INCOMPLETE = "Evidence incomplete."


@dataclass(frozen=True, repr=False)
class Assignment:
    """Send only wire. Selection and its identifiers stay with the launcher."""

    wire: bytes
    selection: Selection


def _priced(report):
    if type(report) is not Report:
        raise ValueError("expected an eligible report")
    # rank charges UTF-8 lines ending in LF. Each JSON string fragment is
    # ASCII, and the escaped final LF costs two bytes. Use CRLF for that
    # cost only. The child always gets the original, approved text.
    report.line.encode("utf-8")  # Reject lone surrogates before JSON escapes them.
    fragment = json.dumps(report.line[:-1])[1:-1]
    return replace(report, line=fragment + "\r\n")


def _allowlist(eligible):
    if eligible is None:
        return None
    if type(eligible) is not dict:
        raise ValueError("expected a digest allowlist")
    return eligible.copy()


def _select(results, eligible, allowance):
    if results is None:
        return rank(None, eligible=eligible, byte_budget=allowance)
    rows = tuple(results)
    if any(type(row) is Result and row.reason == "denied" for row in rows):
        return Selection("withheld", "denied")
    if any(type(row) is not Result or row.status == "unknown" for row in rows):
        return Selection("unknown", "inventory_missing")
    priced = None if eligible is None else {k: _priced(v) for k, v in eligible.items()}
    return rank(rows, eligible=priced, byte_budget=allowance)


def _frame(request, byte_limit):
    if type(byte_limit) is not int or byte_limit < 0:
        raise ValueError("expected a nonnegative integer byte limit")
    if any(k in (FIELD, "memory_brief", "memory_review") for k, _ in request.untrusted):
        raise ValueError("expected the original assignment without evidence")
    original = serialize(request)
    if len(original) > byte_limit:
        raise ValueError("task exceeds assignment limit")
    return original, len(_with_evidence(request, ""))


def _with_evidence(request, text):
    return serialize(replace(request, untrusted=request.untrusted + ((FIELD, text),)))


def _finish(request, original, text, byte_limit, expected_size):
    wire = _with_evidence(request, text)
    if len(wire) > byte_limit:
        raise ValueError("task and evidence exceed assignment limit")
    # Check the final bytes at the same boundary the child decodes. A
    # substring check would also accept a citation in unrelated task data.
    expected = strict_json(original)
    expected["untrusted"].append([FIELD, text])
    if strict_json(wire) != expected:
        raise ValueError("assignment changed during rendering")
    if len(wire) != expected_size:
        raise ValueError("reference byte accounting changed")
    return wire


def render(request: Request, results, *, eligible, byte_limit: int) -> Assignment:
    """Render once from an original request and a fresh, trusted task allowlist.

    The limit covers the entire serialized request. Refuse an impossible
    assignment instead of shortening the task or dropping a required marker.
    """
    original, framed_size = _frame(request, byte_limit)
    eligible = _allowlist(eligible)
    selection = _select(results, eligible, max(0, byte_limit - framed_size))
    if selection.status in ("no_hits", "withheld"):
        return Assignment(original, selection)
    if selection.status == "selected":
        text = "".join(eligible[key].line for key in selection.selected)
        cost = selection.bytes_used
    else:
        text = INCOMPLETE
        cost = len(INCOMPLETE)
    wire = _finish(request, original, text, byte_limit, framed_size + cost)
    return Assignment(wire, selection)
