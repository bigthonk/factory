"""Compare three separately authorized synthetic fixtures."""
import argparse
import json

from examples.proposal_roundtrip import roundtrip
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES

from .executor import Approval, READ_FIRST, RETRY, run


def compare(binary):
    def note(executor):
        return run(OFFER, current=SOURCES, approval=Approval(POLICY, executor),
                   binary=binary, history=[])

    control = roundtrip.run(OFFER, current=SOURCES, policy=POLICY, premise=PREMISE,
                            executor=roundtrip.FIXTURE, history=[])
    return {"retry": note(RETRY), "read_first": note(READ_FIRST), "file": control}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, help="absolute path to trusted Exograph 0.2.0")
    report = compare(parser.parse_args().binary)
    for row in report.values():
        row.pop("diagnostic", None)
    print(json.dumps(report, indent=2))
    if any(row["status"] != "measured" for row in report.values()):
        raise SystemExit(1)
