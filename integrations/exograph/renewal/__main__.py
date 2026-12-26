"""Inspect sanitized JSON on stdin or run the disposable rotation rehearsal."""
import argparse
import json
import sys

from providers.contract import strict_json

from . import _empty_report, report
from .rehearsal import rehearse


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--now", type=int, help="launcher Unix second for the snapshot")
    mode.add_argument("--rehearse", action="store_true", help="synthetic loopback only")
    parser.add_argument("--lead", type=int, action="append", help="warning seconds, repeatable")
    parser.add_argument("--max-age", type=int, help="receipt lifetime in seconds")
    args = parser.parse_args()
    if args.rehearse:
        if args.lead is not None or args.max_age is not None:
            parser.error("--lead and --max-age require --now")
        result = rehearse()
    else:
        try:
            raw = sys.stdin.buffer.read(65537)
            if len(raw) > 65536:
                raise ValueError
            result = report(strict_json(raw.decode("utf-8")), now=args.now,
                            leads=args.lead or (900, 300),
                            max_age=3600 if args.max_age is None else args.max_age)
        except (ValueError, OSError):
            print(json.dumps(dict(_empty_report(), reason="invalid_input")))
            return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
