"""Print a snapshot of issues and pull requests. It only reads, and it never starts or claims work."""
import argparse
import json
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from integrations.github.reader import Unreadable

from .collect import Run, repository
from .github import Gh
from .replay import SAMPLE, Replay, load
from .view import build, counts

INCOMPLETE = 75  # The snapshot is printed, but not every source is complete.


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="python3 -m integrations.github.snapshot", description=__doc__)
    parser.add_argument("--repo", action="append", metavar="OWNER/NAME",
                        help="a repository to read, repeatable. A replay reads all it has by default")
    parser.add_argument("--replay", nargs="?", type=Path, const=SAMPLE, metavar="FILE",
                        help="read a synthetic file and never contact GitHub")
    parser.add_argument("--state", type=Path, metavar="DIRECTORY",
                        help="keep progress and the last whole read here, to resume and to fall back on")
    parser.add_argument("--max-age", type=int, default=900, metavar="SECONDS",
                        help="older reads count as stale (default 900)")
    parser.add_argument("--max-requests", type=int, metavar="N", help="stop after N requests")
    parser.add_argument("--counts", action="store_true", help="print totals only, with no issue or pull request")
    options = parser.parse_args(arguments)
    if options.max_age < 0 or (options.max_requests is not None and options.max_requests < 0):
        parser.error("--max-age and --max-requests cannot be negative")
    if not options.repo and not options.replay:
        parser.error("name at least one --repo, or use --replay")
    clock, transport, origin, names = time.time, Gh(), "github", options.repo
    if options.replay:
        try:
            data = load(options.replay)
            transport, own = Replay(data), sorted(data["repositories"].keys())
            now = datetime.strptime(data["now"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            parser.error("the replay file cannot be used")
        clock, origin, names = (lambda: now), "replay", names or own
        if not names:
            parser.error("the replay file has no repositories")
    try:
        names = [repository(name) for name in names]
    except ValueError as error:
        parser.error(str(error))
    with tempfile.TemporaryDirectory() as scratch:
        run = Run(transport, options.state or scratch, clock, origin, options.max_requests)
        try:
            reports = run.collect(names)
        except (OSError, Unreadable):
            print("the state directory cannot be used", file=sys.stderr)
            return 1
    snapshot = build(reports, int(clock()), options.max_age, origin)
    print(json.dumps(counts(snapshot) if options.counts else snapshot, indent=2))
    print("%d requests" % run.requests, file=sys.stderr)
    return 0 if all(row["status"] == "complete" for row in snapshot["coverage"]) else INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
