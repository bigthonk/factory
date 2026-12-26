"""Build a private handoff export and print coverage for one capture cutoff."""
import argparse
import json

from metrics.handoff_audit.inputs import RowError

from . import private_file
from .export import SourceError, assemble


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments, records or output path. See --help and the input guide.\n")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", required=True, help="opaque project label, e.g. p1")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--job", help="project-tagged job history JSONL")
    source.add_argument("--fixture", action="store_true", help="reconciliation job and memory (p0)")
    parser.add_argument("--memory", dest="memory_log", help="project-tagged memory JSONL")
    parser.add_argument("--observations", help="project-tagged final assessments JSONL")
    parser.add_argument("--receipts", help="boundary delivery JSONL from record_delivery")
    parser.add_argument("--start", type=int, required=True)
    parser.add_argument("--end", type=int, required=True)
    parser.add_argument("--as-of", type=int, help="last capture minute, inclusive (defaults to end)")
    parser.add_argument("--export", required=True, help="new file for the local audit bundle")
    args = vars(parser.parse_args())
    path = args.pop("export")
    if args["as_of"] is None:
        args["as_of"] = args["end"]
    try:
        bundle, counts = assemble(**args)
        with open(path, "x", encoding="ascii", opener=private_file) as out:
            json.dump(bundle, out, allow_nan=False)
        print(json.dumps(counts, indent=2, allow_nan=False))
    except (SourceError, RowError) as error:
        parser.exit(2, f"{error}\n")
    except (ValueError, KeyError, TypeError, OSError, RecursionError, OverflowError):
        parser.error("invalid input")


if __name__ == "__main__":
    main()
