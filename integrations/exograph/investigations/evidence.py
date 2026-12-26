"""Turn what a test left behind into an outcome that a reader can recompute."""
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SCOPE = ("synthetic_fixture: The test uses a disposable local note. "
         "It says nothing about a live service.")


# What the fixture delivers, stated again here so that the evidence is held to it.
DECISION = {"attempt": "decision-1", "evidence": "proof-1", "author": "worker-a",
            "content": "Write JSON Lines."}


def _key(row):
    """Compare JSON values strictly, so that true and 1 differ."""
    return json.dumps(row, sort_keys=True)


TOKENS = {
    **{_key(dict(event="deliver", number=n, record=DECISION)): f"D{n}" for n in (1, 2)},
    **{_key(dict(event="read", records=n)): f"R{n}" for n in (0, 1, 2)},
    _key(dict(event="saved", record="decision-1")): "S",
    _key(dict(event="ack", state="lost")): "LOST",
    _key(dict(event="ack", state="received")): "OK",
    **{_key(dict(event="delivered", number=n, status=status)): f"E{n}:{status}"
       for n in (1, 2) for status in ("verified", "review", "unknown", "saved")},
}
# The complete histories that answer the question, for each writer that can answer it. R1 is a
# read that found one record. A repeated read of an unchanged note adds nothing. The coordinator
# would normally save once, but a second save would be a duplicate whatever it reported.
ANSWERS = {
    "reconcile": {
        "single_save": "D1 (R0 )+S LOST (R1 )+E1:verified D2 (R1 )+E2:verified",
        "duplicate_save": "D1 (R0 )+S LOST (R1 )*E1:(verified|review) "
                          "D2 (R1 )+S OK (R2 )*E2:(verified|review)"},
    "append_again": {
        "duplicate_save": "D1 (R0 )+S LOST E1:unknown D2 (R1 )+S OK E2:saved"},
}
COPIES = {"single_save": 1, "duplicate_save": 2}


def observe_retry(subject, trace, saved):
    """Return (observation, None), or (None, gap) when the evidence cannot answer."""
    if trace is None:
        return None, "trace_missing: The test left no readable trace."
    tokens = [TOKENS.get(_key(row), "?") for row in trace]
    if "LOST" not in tokens:
        return None, "fault_not_observed: No acknowledgement was lost, so nothing was tested."
    if not tokens[-1].startswith("E2:"):
        return None, "retry_not_observed: The second delivery did not finish."
    if not saved:
        return None, "saved_records_missing: The saved records could not be read back."
    if any(_key(row) != _key(DECISION) for row in saved):
        return None, "saved_records_unexpected: The note holds something other than this decision."
    for observation, pattern in ANSWERS.get(subject, {}).items():
        if re.fullmatch(pattern, " ".join(tokens)) and len(saved) == COPIES[observation]:
            return observation, None
    return None, "evidence_inconclusive: This history does not show what the retry did."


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


def changed_sources(evidence):
    """Name the sources that differ from this checkout."""
    current = source_digests(evidence["test"]["id"])
    return sorted(name for name in current if evidence["sources"][name] != current[name])


def source_digests(test_id):
    names = (*SOURCES, TESTS[test_id].script.relative_to(ROOT).as_posix())
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in names}


FAILURES = {
    "not_started": "not_started: The test could not be started.",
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
