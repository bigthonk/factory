"""Compare authorized first submissions and terminal answers without deciding retries."""
from collections import defaultdict
from dataclasses import dataclass
import re
from typing import Optional

from dispatcher.plan import fields, integer
from metrics.decision_gain.evaluate import DIGEST_RE, is_safe_label
from metrics.decision_gain.first_actions import FirstAction


@dataclass(frozen=True)
class TerminalReport:
    attempt_id: str
    pair_id: str
    task_input_digest: str
    revision: str
    answer: Optional[str]


def _receipt(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _validate_action(action):
    integer(action.ordinal, "ordinal", 1)
    for flag in (action.independent, action.no_batch, action.checked_before_dispatch):
        if flag is not None and type(flag) is not bool:
            raise ValueError("expected optional boolean")
    for label in (action.observer_id, action.observed):
        if label is not None and not is_safe_label(label):
            raise ValueError("invalid observation")
    if action.target_receipt is not None and not _receipt(action.target_receipt):
        raise ValueError("invalid target receipt")


def _index(rows, record_type):
    """Collapse only identical records. Keep different assignments separate on retries."""
    if not isinstance(rows, list):
        raise ValueError("expected evidence list")
    index = defaultdict(set)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("expected record")
        data = row.copy()
        assignment = data.pop("assignment_receipt")
        record = record_type(**data)
        if (not _receipt(assignment) or not is_safe_label(record.attempt_id)
                or not is_safe_label(record.pair_id) or not is_safe_label(record.revision)
                or not DIGEST_RE.fullmatch(record.task_input_digest)):
            raise ValueError("invalid binding")
        if isinstance(record, FirstAction):
            _validate_action(record)
        elif record.answer is not None and not is_safe_label(record.answer):
            raise ValueError("invalid answer")
        index[record.attempt_id, assignment].add(record)
    return index


def _receipt_status(action):
    if action is None:
        return "missing"
    if not action.independent or not action.observer_id or action.observed is None:
        return "unverified"
    if action.observed == "abstain":
        if action.no_batch is True and action.target_receipt is None:
            return "no_batch"
        return "unverified"
    if action.target_receipt is None:
        return "missing"
    return "submitted" if action.no_batch is False else "unverified"


def _compare(actions, reports, reused):
    action = next(iter(actions)) if len(actions) == 1 else None
    report = next(iter(reports)) if len(reports) == 1 else None
    receipt = "conflict" if len(actions) > 1 or reused else _receipt_status(action)
    if receipt == "conflict":
        status = "conflicting_acknowledgements"
    elif len(reports) > 1:
        status = "conflicting_reports"
    elif receipt == "missing":
        status = "missing_receipt"
    elif receipt == "unverified":
        status = "unverified_receipt"
    elif report is None:
        status = "pending_report"
    elif (action.pair_id != report.pair_id or action.task_input_digest != report.task_input_digest
          or action.revision != report.revision):
        status = "binding_conflict"
    elif report.answer is None:
        status = "unknown_answer"
    elif action.observed != report.answer:
        status = "confirmed_mismatch"
    else:
        status = "concordant_completion"
    return dict(status=status, receipt=receipt, acknowledgements=len(actions), reports=len(reports),
                observed=action.observed if receipt in ("submitted", "no_batch") else None,
                answer=report.answer if report else None)


def compare_actions(inventory):
    """Inspect the union of persisted records, including one-sided evidence."""
    fields(inventory, "inventory", ("acknowledgements", "reports"))
    actions = _index(inventory["acknowledgements"], FirstAction)
    reports = _index(inventory["reports"], TerminalReport)
    # Later submissions can reveal receipt reuse but never fill a first-action gap.
    owners = defaultdict(set)
    for key, records in actions.items():
        for action in records:
            if action.target_receipt is not None:
                owners[action.target_receipt].add((key, action.ordinal))

    results = []
    for key in sorted(actions.keys() | reports.keys()):
        first = {action for action in actions[key] if action.ordinal == 1}
        reused = any(len(owners[action.target_receipt]) > 1 for action in first
                     if action.target_receipt is not None)
        row = _compare(first, reports[key], reused)
        results.append(dict(attempt_id=key[0], assignment_receipt=key[1], **row))
    return results
