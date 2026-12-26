"""CLI for read-only pre-PR worker health analysis."""
import argparse
import sys
from pathlib import Path

from .analyzer import analyze, to_json, to_markdown
from .inputs import PrePrError, parse_json

SAMPLE = Path(__file__).with_name("fixtures") / "replay.json"


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python3 -m metrics.pre_pr",
        description="Distinguish an idle queue from workers stuck before their first PR.",
    )
    parser.add_argument(
        "export",
        nargs="?",
        type=Path,
        default=SAMPLE,
        help="local v1 pre-PR JSON export (default: synthetic two-repo replay)",
    )
    parser.add_argument(
        "--minute",
        type=int,
        default=None,
        help="override observation minute (useful to inspect signal staleness)",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="restrict report to a single authorized repository (owner/repo)",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="output format (default: markdown)",
    )
    args = parser.parse_args(argv)
    try:
        raw = args.export.read_text(encoding="utf-8")
        data = parse_json(raw)
        report = analyze(data, now_override=args.minute, repo_filter=args.repo)
    except OSError:
        parser.error("unable to read export file")
    except UnicodeDecodeError:
        parser.error("export file is not valid UTF-8")
    except PrePrError as exc:
        parser.error(str(exc))
    output = to_json(report) if args.format == "json" else to_markdown(report)
    print(output, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
