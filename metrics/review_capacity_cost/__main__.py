"""Read a frozen synthetic or operator-authorized export."""
import argparse
import json
from pathlib import Path

from providers.contract import strict_json
from .report import report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, nargs="?", default=Path(__file__).with_name("sample.json"))
    args = parser.parse_args()
    try:
        result = report(strict_json(args.export.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        parser.error("invalid or unreadable review capacity export")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
