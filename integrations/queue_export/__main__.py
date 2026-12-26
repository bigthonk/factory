"""Write refill input to stdout and save its source evidence separately."""
import argparse
import json
import os
from pathlib import Path

from dispatcher.plan import unique
from .export import export


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, help="authorized local JSON observations")
    parser.add_argument("--minute", required=True, type=int, help="current observation clock minute")
    parser.add_argument("--audit", required=True, type=Path, help="new private JSON file")
    args = parser.parse_args()
    try:
        bundle = json.loads(args.bundle.read_text(encoding="utf-8"), object_pairs_hook=unique)
        result, audit = export(bundle, args.minute)
        fd = os.open(args.audit, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            print(json.dumps(audit, sort_keys=True, indent=2), file=out)
    except (ValueError, RecursionError):
        parser.error("invalid snapshot bundle or minute")
    except OSError:
        parser.error("cannot read bundle or create new audit file")
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
