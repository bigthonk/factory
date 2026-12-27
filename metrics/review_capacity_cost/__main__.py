"""Read a frozen synthetic or operator-authorized export."""
import argparse
import json
from pathlib import Path

from providers.contract import strict_json
from .compare import compare
from .report import ReceiptConflict, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", action="store_true", help="match wait and start decisions")
    parser.add_argument("export", type=Path, nargs="?")
    args = parser.parse_args()
    sample = "cohorts.json" if args.compare else "sample.json"
    source = args.export or Path(__file__).with_name(sample)
    try:
        data = strict_json(source.read_text(encoding="utf-8"))
    except OSError:
        parser.error("cannot read review capacity export")
    except UnicodeDecodeError:
        parser.error("review capacity export must be UTF-8")
    except ValueError:
        parser.error("invalid JSON in review capacity export")
    try:
        result = compare(data) if args.compare else report(data)
    except ReceiptConflict:
        parser.error("conflicting job receipts in review capacity export")
    except ValueError:
        parser.error("invalid fields or timing in review capacity export")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
