"""Measure a fresh synthetic retry or verify an owner's saved export offline."""
import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from examples.exograph_retry_executor import executor
from examples.proposal_roundtrip.roundtrip import PROJECT
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.release import Access, Approval, Result
from providers.contract import strict_json

from .evidence import LIMIT, PROPOSAL, export, read_back


def measure(directory, binary):
    """One new public fixture with its own empty history and synthetic grants."""
    attempt = uuid4().hex
    approval = Approval("sample", "reader", PROPOSAL, PREMISE, POLICY, uuid4().hex, 12)
    history = []
    with TemporaryDirectory() as staging:
        fixture = Path(staging).absolute() / "completion"
        report = executor.run(OFFER, current=SOURCES, history=history, binary=binary,
                              approval=executor.Approval(POLICY, executor.RETRY), fixture=fixture)
        if report["status"] != "measured":
            return {"status": "incomplete"}
        record = Result(approval.approval_id, approval.result_ref, SOURCES, history[-1])
        access = Access("sample", "reader", PROJECT, POLICY, SOURCES, 10, 11)
        return export(directory, attempt_id=attempt, approval=approval, result=record,
                      current=access, now=10, report=report, fixture=fixture)


def sample():
    """Exercise the same file round trip with a simulated CLI in a temporary directory."""
    import subprocess
    from unittest.mock import patch
    from examples.exograph_retry_executor.test_executor import Fixture

    with TemporaryDirectory() as directory:
        with patch.object(subprocess, "run", side_effect=Fixture().command):
            receipt = measure(directory, sys.executable)
        return dict(read_back(directory, receipt), simulated=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sample", help="offline simulation")
    run = commands.add_parser("measure", help="one new public synthetic trial")
    run.add_argument("directory")
    run.add_argument("--binary", required=True, help="absolute path to trusted Exograph 0.2.0")
    read = commands.add_parser("read", help="check the export against a private receipt on stdin")
    read.add_argument("directory")
    args = parser.parse_args()
    try:
        if args.command == "sample":
            response = sample()
        elif args.command == "measure":
            response = measure(args.directory, args.binary)
        else:
            data = sys.stdin.buffer.read(LIMIT + 1)
            if len(data) > LIMIT:
                raise ValueError
            response = read_back(args.directory, strict_json(data.decode()))
    except (OSError, ValueError):
        response = {"status": "incomplete"}
    print(json.dumps(response))
    return 0 if response["status"] in ("exported", "verified") else 1


if __name__ == "__main__":
    sys.exit(main())
