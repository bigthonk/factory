"""Rank repeated worker friction from local exports. Prints a report and does nothing else."""
import argparse
import json

from integrations.exograph.audit_export import check_project
from metrics.handoff_audit.inputs import RowError, load, require
from metrics.memory.report import InputError, is_count

from .friction import FOREVER, build
from .render import to_markdown
from .sources import read_lines


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments or export. See --help and the input guide.\n")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--export", required=True, help="authorized worker bundle, as the handoff audit reads it")
    parser.add_argument("--project", required=True)
    parser.add_argument("--reviews", help="review router events, JSON Lines")
    parser.add_argument("--labels", help="triage labels, JSON Lines")
    parser.add_argument("--digest", action="store_true", help="the bundle came from audit_export, which hashes names")
    parser.add_argument("--as-of", type=int, default=FOREVER, help="last capture minute, inclusive (default: all)")
    parser.add_argument("--review-limit", type=int, default=5, help="the router's limit (default 5)")
    parser.add_argument("--top", type=int, default=5, help="groups shown in Markdown (default 5)")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args()
    try:
        require(is_count(args.as_of) and args.top > 0 and args.review_limit > 0)
        if args.digest:
            check_project(args.project)
        report = build(load(args.export, args.project), read_lines(args.labels, "labels"),
                       read_lines(args.reviews, "reviews"), args.project if args.digest else None,
                       args.as_of, args.review_limit)
        print(json.dumps(report, indent=2) if args.format == "json" else to_markdown(report, args.top),
              end="\n" if args.format == "json" else "")
    except (RowError, InputError) as error:
        parser.exit(2, f"{error}\n")
    except (ValueError, TypeError, KeyError, OSError, RecursionError, OverflowError):
        parser.error("invalid input")


if __name__ == "__main__":
    main()
