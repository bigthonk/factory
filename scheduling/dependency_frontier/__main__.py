"""Report the dependency frontier from one authorized local snapshot."""
import argparse
import json
from pathlib import Path

from dispatcher.plan import unique

from .evidence import reconcile
from .frontier import frontier


SAMPLE = Path(__file__).with_name("decision_review.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, nargs="?")
    parser.add_argument("--evidence", type=Path, help="local requirements and revision history")
    parser.add_argument("--repo", action="append", help="authorized owner/repo, repeat for each")
    args = parser.parse_args()
    if args.evidence and not args.snapshot:
        parser.error("supply a snapshot with --evidence")
    if args.snapshot and not args.repo:
        parser.error("supply --repo for each authorized repository")
    try:
        data = json.loads((args.snapshot or SAMPLE).read_text(encoding="utf-8"),
                          object_pairs_hook=unique)
        if args.evidence:
            evidence = json.loads(args.evidence.read_text(encoding="utf-8"),
                                  object_pairs_hook=unique)
            result = reconcile(data, evidence, args.repo)
        else:
            result = frontier(data, args.repo or ["demo/product"])
    except (ValueError, OSError, RecursionError):
        source = "snapshot or evidence" if args.evidence else "snapshot"
        parser.error(f"unreadable, invalid or out-of-scope {source}")
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
