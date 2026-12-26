"""Turn what a test left behind into an outcome that a reader can recompute."""
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCOPE = ("synthetic_fixture: One injected fault on a disposable local note. "
         "This says nothing about a live service.")


def observe_retry(trace, saved):
    """Return (observation, None), or (None, gap) when the evidence cannot answer."""
    def seen(event, start=0, **details):
        wanted = dict(event=event, **details)
        for index in range(start, len(trace)):
            if wanted.items() <= trace[index].items():
                return index + 1
        return None

    if trace is None:
        return None, "trace_missing: The test left no readable trace."
    first = next((row for row in trace if row.get("event") == "deliver"), {})
    record = first.get("record")
    step = seen("deliver", number=1, record=record) if type(record) is str else None
    step = step and seen("saved", step, record=record)
    step = step and seen("ack", step, state="lost")
    if not step:
        return None, "fault_not_observed: No acknowledgement was lost after a save."
    step = seen("deliver", step, number=2, record=record)
    if not step or not seen("delivered", step, number=2):
        return None, "retry_not_observed: The second delivery did not finish."
    if not saved:
        return None, "saved_records_missing: The saved records could not be read back."
    if any(row.get("attempt") != record or row != saved[0] for row in saved):
        return None, "saved_records_unexpected: The note holds something other than this decision."
    if sum(row.get("event") == "saved" for row in trace) != len(saved):
        return None, "evidence_inconsistent: The trace and the saved records disagree."
    return ("single_save" if len(saved) == 1 else "duplicate_save"), None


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
