"""CLI entry point for python3 -m metrics.decision_gain."""
import sys

from .evaluate import main as evaluate_main
from .replay import main as replay_main


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if "--replay" in args:
        args.remove("--replay")
        return replay_main(args)
    return evaluate_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
