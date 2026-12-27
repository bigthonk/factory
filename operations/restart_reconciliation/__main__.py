"""Reconcile a restart or compare private reports or action evidence."""
import argparse
import json
import os
import stat

from dispatcher.plan import unique
from .compare import compare
from .reconcile import reconcile


def read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("expected private file")
        return json.load(stream, object_pairs_hook=unique)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", help="snapshot and evidence, reports or action inventory")
    parser.add_argument("--minute", type=int, help="current minute for one restart")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--compare", action="store_true", help="compare successive restarts")
    mode.add_argument("--actions", action="store_true", help="compare first actions and final answers")
    parser.add_argument("--quota-unclaimed", help="private quota inventory for the last report")
    args = parser.parse_args()
    try:
        if args.actions:
            from .actions import compare_actions

            if len(args.files) != 1 or args.minute is not None or args.quota_unclaimed is not None:
                parser.error("expected --actions inventory")
            result = compare_actions(read(args.files[0]))
        elif args.compare:
            if args.minute is not None:
                parser.error("comparison uses the saved report minutes")
            quota = read(args.quota_unclaimed) if args.quota_unclaimed is not None else None
            result = compare([read(path) for path in args.files], quota)
        else:
            if len(args.files) != 2 or args.minute is None or args.quota_unclaimed is not None:
                parser.error("expected snapshot evidence --minute N")
            result = reconcile(read(args.files[0]), read(args.files[1]), args.minute)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        parser.error("invalid or unavailable private input")
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
