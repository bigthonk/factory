"""Read a frozen synthetic or operator-authorized export."""
import argparse
import json
from pathlib import Path

from providers.contract import strict_json
from review.disposition_state.state import AccessDenied
from scheduling.reviewer_reserve.replay import contention_fixture
from .compare import compare
from .marginal import marginal
from .report import ReceiptConflict, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--compare", action="store_true", help="match wait and start decisions")
    mode.add_argument("--marginal", action="store_true",
                      help="compare single capacity changes on an outstanding snapshot")
    parser.add_argument("export", type=Path, nargs="?")
    args = parser.parse_args()
    sample = "cohorts.json" if args.compare else "sample.json"
    source = args.export or Path(__file__).with_name(sample)
    try:
        if args.marginal and args.export is None:
            data = contention_fixture()
        else:
            data = strict_json(source.read_text(encoding="utf-8"))
    except OSError:
        parser.error("cannot read review capacity export")
    except UnicodeDecodeError:
        parser.error("review capacity export must be UTF-8")
    except ValueError:
        parser.error("invalid JSON in review capacity export")
    try:
        if args.marginal:
            result = marginal(data)
        else:
            result = compare(data) if args.compare else report(data)
    except AccessDenied:
        parser.error("access unavailable")
    except ReceiptConflict:
        parser.error("conflicting job receipts in review capacity export")
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        parser.error("invalid fields or timing in review capacity export")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
