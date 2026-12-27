"""Check one frozen issue export locally. Null means unknown or inapplicable."""
import argparse
import json

from integrations.exograph.audit_export import private_file
from metrics.memory.report import unique_fields
from .retention import assess


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments, evidence or output path. See --help.\n")


def reject_constant(value):
    raise ValueError("invalid JSON number")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", required=True, help="authorized project label")
    parser.add_argument("--input", required=True, help="private JSON issue snapshot")
    parser.add_argument("--export", help="new private file for metrics.handoff_audit")
    args = parser.parse_args()
    try:
        with open(args.input, encoding="utf-8") as stream:
            data = json.load(stream, object_pairs_hook=unique_fields, parse_constant=reject_constant)
        results, bundle = assess(data, args.project)
        if args.export:
            with open(args.export, "x", encoding="ascii", opener=private_file) as out:
                json.dump(bundle, out, allow_nan=False)
        print(json.dumps(results))
    except (ValueError, KeyError, TypeError, OSError, RecursionError, OverflowError):
        parser.error("invalid input")


if __name__ == "__main__":
    main()
