"""Report observed recurrence around one repair using a local JSON export."""
import argparse
import json
from pathlib import Path
import sys

from integrations.github.rerun_comparison.compare import read
from .report import analyze


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark-back", action="store_true",
                        help="require a labeled benchmark Back export with viewport and motion")
    parser.add_argument("export", nargs="?", type=Path, default=Path(__file__).with_name("sample.json"))
    args = parser.parse_args()
    try:
        result = analyze(read(args.export), benchmark_back=args.benchmark_back)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print("Cannot read or validate the follow-up export.", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
