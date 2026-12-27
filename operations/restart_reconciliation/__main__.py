"""Print one advisory restart report from two private local files."""
import argparse
import json
import os
import stat

from dispatcher.plan import unique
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
    parser.add_argument("snapshot", help="pre-restart observer claims.json")
    parser.add_argument("evidence", help="authorized restart evidence")
    parser.add_argument("--minute", required=True, type=int)
    args = parser.parse_args()
    try:
        result = reconcile(read(args.snapshot), read(args.evidence), args.minute)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        parser.error("invalid or unavailable private input")
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
