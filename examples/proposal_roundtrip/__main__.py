"""Replay six offers, then compare one control with a synthetic note recording."""
from dataclasses import asdict, replace
import json

from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES

from .roundtrip import FILE_CREATE, FIXTURE, NOTE_APPEND, NOTE_SAMPLE_ID, reuse, run


def note_sample():
    """Model the two physical copies in the refreshed-checksum scenario."""
    identity = json.loads(OFFER)["request"]["id"]
    return {
        "request_id": identity,
        "executor_id": NOTE_SAMPLE_ID,
        "scope": asdict(NOTE_APPEND),
        "sources": [asdict(source) for source in SOURCES],
        "saved_ids": [identity, identity],
    }


def compare(control):
    note = note_sample()

    def verdict(artifact, target):
        result = reuse(artifact, target=target, offer=OFFER, premise=PREMISE,
                       current=SOURCES, policy=POLICY)
        result.pop("artifact", None)  # Print the two original recordings only once.
        return result

    return {
        "synthetic_note": note,
        "file_for_file": verdict(control, FILE_CREATE),
        "note_for_note": verdict(note, NOTE_APPEND),
        "file_for_note": verdict(control, NOTE_APPEND),
        "note_for_file": verdict(note, FILE_CREATE),
        "missing_target": verdict(control, None),
        "changed_retry": verdict(note, replace(NOTE_APPEND, retry_policy="read_before_retry")),
    }


def replay():
    history = []

    def submit(*, current=SOURCES, policy=POLICY, executor=FIXTURE):
        return run(OFFER, premise=PREMISE, current=current, policy=policy,
                   executor=executor, history=history)

    limited = replace(POLICY, granted_projects=POLICY.granted_projects - {"Loft"})
    authorized = submit()
    return {
        "authorized": authorized,
        "replay": submit(),
        "changed_premise": submit(current=SOURCES[:2] + (replace(SOURCES[2], revision="r2"),)),
        "denied_project": submit(policy=limited),
        "two_attempts": submit(executor=replace(FIXTURE, attempts=2)),
        "missing_source": submit(current=SOURCES[:2]),
        "trials": len(history),
        "comparison": compare(authorized.get("artifact")),
    }


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
