"""Check a private Git range and print only ordinals and fixed results."""
import argparse
import json

from integrations.exograph.artifact_observer.__main__ import load

from . import follow


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments, authorization, range or evidence. See --help.\n")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", required=True, help="approved standalone Git checkout")
    parser.add_argument("--project", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--vault", required=True)
    parser.add_argument("--plan", required=True, help="trusted range, rules and decision")
    parser.add_argument("--input", required=True, help="frozen outcomes indexed by commit")
    args = parser.parse_args()
    try:
        plan = load(args.plan, 256 * 1024)
        snapshots = load(args.input, 4 * 1024 * 1024)
        result = follow(args.repo, plan, snapshots, project=args.project,
                        repository=args.repository, vault=args.vault)
        print(json.dumps(result, allow_nan=False))
    except (ValueError, KeyError, TypeError, IndexError, OSError, OverflowError, RuntimeError):
        parser.error("invalid evidence")


if __name__ == "__main__":
    main()
