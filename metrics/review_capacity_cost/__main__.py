"""Read a frozen synthetic or operator-authorized export."""
import argparse
import json
from pathlib import Path

from providers.contract import strict_json
from .compare import compare
from .report import ReceiptConflict, report


def _marginal(data, parser):
    from review.disposition_state.state import AccessDenied
    from .marginal import marginal

    try:
        return marginal(data)
    except AccessDenied:
        parser.error("access unavailable")
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        parser.error("invalid outstanding snapshot")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--compare", action="store_true", help="match wait and start decisions")
    mode.add_argument("--fallback", action="store_true", help="compare observed eligible build offers")
    mode.add_argument("--marginal", action="store_true",
                      help="compare single capacity changes on an outstanding snapshot")
    parser.add_argument("export", type=Path, nargs="?")
    args = parser.parse_args()
    kind = "outstanding snapshot" if args.marginal else "review capacity export"
    try:
        if args.marginal and args.export is None:
            from scheduling.reviewer_reserve.replay import contention_fixture

            data = contention_fixture()
        else:
            sample = "cohorts.json" if args.compare else "sample.json"
            if args.fallback:
                sample = "fallback.json"
            source = args.export or Path(__file__).with_name(sample)
            data = strict_json(source.read_text(encoding="utf-8"))
    except OSError:
        parser.error(f"cannot read {kind}")
    except UnicodeDecodeError:
        parser.error(f"{kind} must be UTF-8")
    except ValueError:
        parser.error(f"invalid JSON in {kind}")
    try:
        if args.marginal:
            result = _marginal(data, parser)
        elif args.fallback:
            from review.disposition_state.state import AccessDenied
            from .fallback import fallback

            try:
                result = fallback(data)
            except AccessDenied:
                parser.error("access unavailable")
        else:
            result = compare(data) if args.compare else report(data)
    except ReceiptConflict:
        parser.error("conflicting job receipts in review capacity export")
    except RecursionError:
        parser.error("review capacity export nested too deeply")
    except ValueError:
        parser.error("invalid fields or timing in review capacity export")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
