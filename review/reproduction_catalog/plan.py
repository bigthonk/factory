"""Select a synthetic reproduction from a full finding-history ledger on stdin."""
import json
import re
import sys
from typing import NamedTuple

from review.finding_history.ledger import distinct_fields


class Entry(NamedTuple):
    issue: str
    finding: str
    revision: str
    report: str
    severity: str
    test_id: str


class JournalFixture(NamedTuple):
    id: str
    attempt: int
    delete_before_finish: bool


# Trusted source only. Keep duplicate keys visible so selection can refuse them.
JOURNAL_TEST = "review.reproduction_catalog.test_journal.Persistence.test_deleted_attempt"
CATALOG = (
    Entry("pr118-journal", "b1-final-write", "rev-5", "r5", "blocker", JOURNAL_TEST),
)
FIXTURES = {
    JOURNAL_TEST: JournalFixture("deleted-attempt-v1", 1, True),
}
MAX_BYTES = 128 * 1024


def one(rows, key, value):
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError
    matches = [row for row in rows if row[key] == value]
    if len(matches) != 1:
        raise ValueError
    return matches[0]


def check_report(entry, ledger):
    # A brief alone cannot tell which revision a report actually reviewed.
    issue, finding, revision = entry[:3]
    if set(ledger) != {"issues"} or set(ledger["issues"]) != {issue}:
        raise ValueError
    state = ledger["issues"][issue]
    # The pinned round controls selection. The latest round can be a different review.
    if set(state) - {"last_review_complete"} != {"revision", "unresolved", "rounds", "findings"}:
        raise ValueError
    if state["revision"] != revision:
        raise ValueError
    target = one(state["unresolved"], "id", finding)
    if target != {"id": finding, "severity": entry.severity, "report": entry.report}:
        raise ValueError
    record = state["findings"][finding]
    if set(record) != {"status", "history"} or record["status"] != "open":
        raise ValueError
    report = one(record["history"], "event", entry.report)
    review = one(state["rounds"], "event", entry.report)
    if set(review) != {"event", "revision", "round", "independent", "verdict", "complete", "findings"}:
        raise ValueError
    if (review["revision"] != revision or review["independent"] is not True
            or review["verdict"] != "changes-requested" or review["complete"] is not True
            or type(review["round"]) is not int or review["round"] < 1
            or type(review["findings"]) is not int or review["findings"] < 1):
        raise ValueError
    if set(report) != {"event", "revision", "round", "kind", "reported_as", "independent",
                      "scope", "severity", "reproducible", "evidence", "reopened", "status"}:
        raise ValueError
    if (report["revision"] != revision or report["kind"] != "report"
            or type(report["round"]) is not int or report["round"] != review["round"]
            or report["scope"] != "in" or report["status"] != "open"
            or type(report["reopened"]) is not bool
            or report["severity"] != entry.severity or report["reported_as"] != finding
            or report["independent"] is not True or report["evidence"] is not True
            or report["reproducible"] is not True):
        raise ValueError


def check_access(value):
    """A denial anywhere in the supplied ledger holds the whole request."""
    if isinstance(value, dict):
        if any(value.get(key, True) is not True for key in ("authorized", "authenticated")):
            raise ValueError
        for child in value.values():
            check_access(child)
    elif isinstance(value, list):
        for child in value:
            check_access(child)


def select(issue, finding, revision, ledger):
    """Return only maintained constants. No lookup by command, path or claim."""
    check_access(ledger)
    matches = [row for row in CATALOG if row[:3] == (issue, finding, revision)]
    if len(matches) != 1:
        raise ValueError
    entry = matches[0]
    check_report(entry, ledger)
    fixture = FIXTURES.get(entry.test_id)
    if (not isinstance(fixture, JournalFixture) or not re.fullmatch("[a-z0-9-]{1,64}", fixture.id)
            or type(fixture.attempt) is not int or fixture.attempt != 1
            or fixture.delete_before_finish is not True):
        raise ValueError
    return {
        "issue": entry.issue, "finding": entry.finding, "revision": entry.revision,
        "report": entry.report, "status": "open", "reproduced": None,
        "plan": {"test_id": entry.test_id, "fixture": fixture._asdict()},
    }


def reject_number(_):
    # Ledger counts are integers. Reject nonstandard constants and float overflow.
    raise ValueError


def main(args, stream):
    # Use a fixed diagnostic even for malformed arguments or private input.
    try:
        issue, finding, revision = args
        raw = stream.read(MAX_BYTES + 1)
        if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
            raise ValueError
        ledger = json.loads(raw.decode("utf-8"), object_pairs_hook=distinct_fields,
                            parse_constant=reject_number, parse_float=reject_number)
        result = select(issue, finding, revision, ledger)
    except (KeyError, TypeError, ValueError, RecursionError, OSError):
        print(json.dumps({"plan": None, "reproduced": None,
                          "reason": "need one approved mapping and matching open report with evidence"}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin.buffer))
