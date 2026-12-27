"""Compare offline review previews on a synthetic example or a local export."""
import argparse
import json
from pathlib import Path

from providers.contract import strict_json
from .example import fixture
from .replay import replay


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", type=Path)
    parser.add_argument("--details", action="store_true", help="include both full audits per pass")
    args = parser.parse_args()
    try:
        data = fixture() if args.file is None else strict_json(args.file.read_text(encoding="utf-8"))
        report = replay(data)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if not args.details:
        for batch in report["passes"]:
            del batch["unchanged"], batch["adjusted"]
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
