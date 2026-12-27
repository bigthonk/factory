"""Opt-in 0.2.0 integration check. Inspect both notes before cleanup."""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiments.proposal_intake.__main__ import OFFER

from . import executor
from .__main__ import compare


def verify(binary):
    identity = json.loads(OFFER)["request"]["id"]
    physical = []

    @contextmanager
    def observe():
        with TemporaryDirectory() as directory:
            yield directory
            note = Path(directory) / "store/vaults/org/retry.md"
            if note.is_file():
                lines = note.read_text(encoding="utf-8").splitlines()
                physical.append([line for line in lines if identity in line])

    with patch.object(executor, "TemporaryDirectory", observe):
        report = compare(binary)
    for name, row in report.items():
        if row["status"] != "measured":
            raise AssertionError((name, row["status"], row.get("reason")))
        if row["request_id"] != identity or row["max_attempts"] != 1:
            raise AssertionError("request changed")
    if [len(lines) for lines in physical] != [2, 1]:
        raise AssertionError("unexpected physical counts")
    for name, lines in zip(("retry", "read_first"), physical):
        row = report[name]
        writes = row["evidence"]["writes"]
        if row["copies"] != len(lines) or [w["line"] for w in writes] != lines:
            raise AssertionError("independent read disagrees with " + name)
    if report["file"]["artifact"]["saved_ids"] != [identity]:
        raise AssertionError("unexpected exclusive create result")
    print("Exograph 0.2.0 verified. Refreshed retry 2, read-first 1, exclusive create 1.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True)
    verify(parser.parse_args().binary)
