"""Read one private briefing coverage snapshot on stdin."""
import json
import sys

from providers.contract import strict_json

from . import report


def main():
    try:
        snapshot = strict_json(sys.stdin.buffer.read().decode("utf-8"))
        result = report(snapshot)
    except (OSError, ValueError):
        sys.exit("invalid coverage snapshot")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
