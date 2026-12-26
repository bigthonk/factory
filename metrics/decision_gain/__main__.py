"""CLI entry point for python3 -m metrics.decision_gain."""
import sys

from .evaluate import main as evaluate_main
from .replay import main as replay_main


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if "--replay" in args:
        if any(arg == "--input" or arg.startswith("--input=") for arg in args):
            print("error: --replay cannot be combined with --input", file=sys.stderr)
            return 2
        remaining = [arg for arg in args if arg != "--replay"]
        return replay_main(remaining)
    return evaluate_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
