"""Turn what a test left behind into an outcome that a reader can recompute."""
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SCOPE = ("synthetic_fixture: The test uses a disposable local note. "
         "It says nothing about a live service.")


RECORD = {"attempt", "author", "content", "evidence"}
# How each variant reports its two deliveries when it works as designed.
STATUSES = {"append_again": ("unknown", "saved")}
CONFIRMED = ("verified", "verified")


def _same(a, b):
    """Compare JSON values strictly, so that true and 1 differ."""
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def _reads_agree(trace):
    """Check that each read fits its place: what it counted, and what relied on it."""
    count, looked, inside = 0, False, False
    for row in trace:
        event = row["event"]
        if event == "read":
            if not inside or not _same(row, dict(event="read", records=count)):
                return False
            looked = True
        elif event == "saved":
            if not looked:
                return False
            count, looked = count + 1, False
        elif event == "deliver":
            inside, looked = True, False
        elif event == "delivered":
            if row["status"] == "verified" and not looked:
                return False
            inside = False
    return True


def observe_retry(subject, trace, saved):
    """Return (observation, None), or (None, gap) when the evidence cannot answer.

    Only two histories count. Both save once and lose that acknowledgement. The second delivery
    then either confirms the saved record or saves another. Everything else is a gap.
    """
    if trace is None:
        return None, "trace_missing: The test left no readable trace."
    steps = [row for row in trace if row.get("event") != "read"]
    record = steps[0].get("record") if steps else None
    if (type(record) is not dict or set(record) != RECORD
            or not all(type(value) is str and value.strip() for value in record.values())):
        return None, "delivery_not_observed: The trace does not show what was delivered."
    first, second = STATUSES.get(subject, CONFIRMED)
    save = dict(event="saved", record=record["attempt"])
    before = [dict(event="deliver", number=1, record=record), save, dict(event="ack", state="lost")]
    if not _same(steps[:3], before):
        return None, "fault_not_observed: The trace does not show one save and a lost reply to it."
    if len(steps) < 6 or steps[-1].get("event") != "delivered" or steps[-1].get("number") != 2:
        return None, "retry_not_observed: The second delivery did not finish."
    if (steps[3].get("status"), steps[-1].get("status")) != (first, second):
        return None, "retry_unconfirmed: A delivery did not report the expected status."
    if not saved:
        return None, "saved_records_missing: The saved records could not be read back."
    if any(not _same(row, record) for row in saved):
        return None, "saved_records_unexpected: The note holds something other than this decision."
    again = [save, dict(event="ack", state="received")] if len(saved) == 2 else []
    history = before + [dict(event="delivered", number=1, status=first),
                        dict(event="deliver", number=2, record=record), *again,
                        dict(event="delivered", number=2, status=second)]
    if (len(saved) > 2 or not _same(steps, history) or not _reads_agree(trace)
            or (second == "saved") != (len(saved) == 2)):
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

SOURCES = ("integrations/exograph/append/__init__.py",
           "integrations/exograph/investigations/evidence.py")


def source_digests(test_id):
    names = (*SOURCES, TESTS[test_id].script.relative_to(ROOT).as_posix())
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in names}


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
        observation, gap = TESTS[request["test_id"]].observe(
            content["test"]["subject"], trace, saved)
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
