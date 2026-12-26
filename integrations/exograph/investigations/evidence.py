"""Turn what a test left behind into an outcome that a reader can recompute."""
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCOPE = ("synthetic_fixture: One injected fault on a disposable local note. "
         "This says nothing about a live service.")


def observe_retry(trace, saved):
    """Return (observation, None), or (None, gap) when the evidence cannot answer.

    Only two histories count. Both save once and lose that acknowledgement. The second delivery
    then either confirms the saved record or saves another.
    """
    if trace is None:
        return None, "trace_missing: The test left no readable trace."
    steps = [row for row in trace if row.get("event") != "read"]
    record = steps[0].get("record") if steps else None
    if type(record) is not str or steps[:3] != [
            dict(event="deliver", number=1, record=record), dict(event="saved", record=record),
            dict(event="ack", state="lost")]:
        return None, "fault_not_observed: The trace does not show one save and a lost reply to it."
    again = dict(event="deliver", number=2, record=record)
    ends = [dict(row, status=None) for row in steps[3:4] + steps[-1:]]
    if steps[4:5] != [again] or ends != [dict(event="delivered", number=number, status=None)
                                         for number in (1, 2)]:
        return None, "retry_not_observed: The second delivery did not finish."
    status, extra = steps[-1].get("status"), steps[5:-1]
    if status not in ("verified", "saved"):
        return None, "retry_unconfirmed: The second delivery did not confirm a saved record."
    if not any(row.get("event") == "read" for row in trace[trace.index(again):]):
        return None, "retry_not_observed: The second delivery never looked at the note."
    if not saved:
        return None, "saved_records_missing: The saved records could not be read back."
    if any(row.get("attempt") != record or row != saved[0] for row in saved):
        return None, "saved_records_unexpected: The note holds something other than this decision."
    if not extra and status == "verified" and len(saved) == 1:
        return "single_save", None
    if len(saved) == 2 and extra == [dict(event="saved", record=record),
                                     dict(event="ack", state="received")]:
        return "duplicate_save", None
    return None, "evidence_inconsistent: The trace and the saved records disagree."


@dataclass(frozen=True)
class RegisteredTest:
    script: Path
    subjects: tuple
    observations: tuple
    observe: object


# Only tests listed here can run. A request can name one but cannot add or change one.
TESTS = {
    "retry_after_ack_loss": RegisteredTest(
        HERE / "retry_after_ack_loss.py",
        ("reconcile", "append_again", "ack_kept", "stalled"),
        ("single_save", "duplicate_save"), observe_retry),
}

FAILURES = {
    "timeout": "timeout: The test was stopped at its time limit.",
    "error": "test_error: The test exited with an error.",
    "interrupted": "interrupted: The runner stopped before it recorded an outcome.",
}


def seal(content, approval, attempt, previous, sources, execution, trace, saved):
    """Build the evidence for one attempt. Every conclusion follows from the other fields."""
    request = content["request"]
    observation = None
    limitations = [SCOPE, f"subject: Only the {content['test']['subject']} variant was tested."]
    if execution != "completed":
        outcome = "failed"
        limitations.append(FAILURES[execution])
    else:
        observation, gap = TESTS[request["test_id"]].observe(trace, saved)
        outcome = request["outcome_rules"].get(observation, "inconclusive")
        if gap:
            limitations.append(gap)
        elif observation not in request["outcome_rules"]:
            limitations.append(f"no_rule: The request gives no meaning to {observation}.")
    if observation is None:
        limitations.append("no_observation: Treat this as missing data, not as a negative result.")
    return dict(version=1, **content, approval=approval, attempt=attempt, previous=previous,
                sources=sources, execution=execution, trace=trace, saved=saved,
                observation=observation, outcome=outcome, limitations=limitations)


def result(evidence, digest):
    """The shared v1 result for one attempt."""
    request_id = evidence["request"]["id"]
    return dict(version=1, request_id=request_id, attempt_id=f"{request_id}:{evidence['attempt']}",
                outcome=evidence["outcome"], result_refs=[f"sha256:{digest}"],
                limitations=evidence["limitations"])
