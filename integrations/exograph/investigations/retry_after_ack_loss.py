"""Disposable test: save one decision, lose the acknowledgement, deliver it again.

Factory starts this file in an empty directory with one operator-chosen subject. It writes the
saved records to `saved.jsonl` and what happened to `trace.jsonl`, and draws no conclusion.
"""
import hashlib
import json
import os
import signal
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from integrations.exograph.append import (  # noqa: E402
    Approval, ChecksumConflict, Coordinator, Destination, Record, Snapshot,
)

DESTINATION = Destination("team", "repositories/sample/export/issues/7.jsonl")
DECISION = Record("decision-1", "proof-1", "worker-a", "Write JSON Lines.")


def trace(event, **details):
    with open("trace.jsonl", "a", encoding="ascii") as file:
        file.write(json.dumps(dict(event=event, **details), sort_keys=True) + "\n")


class SavedNote:
    """An append-only note on disk whose first acknowledgement can be lost."""

    def __init__(self, lose_first):
        self.lose_next = lose_first
        self.path = Path("saved.jsonl")

    def read(self, destination):
        lines = self.path.read_bytes().splitlines() if self.path.exists() else []
        trace("read", records=len(lines))
        records = tuple(Record(**json.loads(line)) for line in lines)
        checksum = hashlib.sha256(b"\n".join(lines)).hexdigest() if lines else None
        return Snapshot(destination, checksum, records)

    def append(self, destination, record, *, expected):
        if self.read(destination).checksum != expected:
            raise ChecksumConflict
        with self.path.open("a", encoding="ascii") as file:
            file.write(json.dumps(asdict(record), sort_keys=True) + "\n")
            file.flush()
            os.fsync(file.fileno())
        trace("saved", record=record.attempt)
        lost, self.lose_next = self.lose_next, False
        trace("ack", state="lost" if lost else "received")
        if lost:
            raise TimeoutError


def reconcile(note):
    """Factory's own append coordinator, restarted for each delivery."""
    approval = Approval(DESTINATION, DECISION, True)
    return Coordinator(Path("journal.sqlite"), "sample/export",
                       {DECISION.attempt: approval}.get, note).commit("team", 7, DECISION)


def append_again(note):
    """A writer that never looks for its own earlier record."""
    try:
        note.append(DESTINATION, DECISION, expected=note.read(DESTINATION).checksum)
    except TimeoutError:
        return "unknown"
    return "saved"


def exit_with_runner():
    """The runner holds the other end of standard input, which closes when it dies."""
    os.read(0, 1)
    os._exit(1)


def main(subject, seconds):
    signal.alarm(seconds + 5)  # A second limit, in case the runner cannot enforce its own.
    threading.Thread(target=exit_with_runner, daemon=True).start()
    deliver = append_again if subject == "append_again" else reconcile
    note = SavedNote(lose_first=subject != "ack_kept")
    for number in (1, 2):
        trace("deliver", number=number, record=asdict(DECISION))
        trace("delivered", number=number, status=deliver(note))
        while subject == "stalled":
            time.sleep(1)


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]))
