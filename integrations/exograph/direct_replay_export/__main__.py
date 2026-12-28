"""Export or verify the public South demo using only its synthetic grants."""
import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys

from experiments.direct_replay.__main__ import ACCESS, APPROVAL, SOUTH
from experiments.direct_replay.adapter import recover
from providers.contract import strict_json
from .evidence import export, verify, LIMIT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    writer = commands.add_parser("export")
    writer.add_argument("ledger", type=Path)
    writer.add_argument("directory", type=Path)
    reader = commands.add_parser("verify", help="read the independent receipt on stdin")
    reader.add_argument("directory", type=Path)
    args = parser.parse_args()

    if args.command == "export":
        grant = dict(approval=APPROVAL, current=replace(ACCESS, observed_at=11), now=11)
        report = recover(args.ledger, SOUTH, **grant)
        if report["status"] in ("measured", "open"):
            ref = (report["result"]["result_refs"][0] if report["status"] == "measured"
                   else report["result_ref"])
            report = export(args.ledger, args.directory, SOUTH, ref, **grant)
    else:
        try:
            data = sys.stdin.buffer.read(LIMIT + 1)
            receipt = strict_json(data.decode()) if len(data) <= LIMIT else None
        except (ValueError, OSError):
            receipt = None
        report = verify(args.directory, SOUTH, receipt, approval=APPROVAL,
                        current=replace(ACCESS, observed_at=12), now=12)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] in ("exported", "measured", "open") else 1


if __name__ == "__main__":
    sys.exit(main())
