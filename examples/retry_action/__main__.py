"""Observe the next write after a lost acknowledgement from measured evidence."""
import argparse
import json
from pathlib import Path
import sys

from .runner import verify


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--checkout", type=Path,
                        help="trusted local Exograph checkout with public fixtures")
    parser.add_argument("--binary", type=Path,
                        help="trusted local Exograph 0.2.0 binary")
    args = parser.parse_args(argv)
    response = verify(args.checkout, args.binary)
    print(json.dumps(response, indent=2))
    return 0 if response["status"] == "verified" else 1


if __name__ == "__main__":
    sys.exit(main())
