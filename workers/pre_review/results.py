"""Disposable result reader for a check that can lose its response."""

import sys


def outcome(record):
    if record is None:
        return "missing"
    if record.get("complete") is not True:
        return "uncertain"
    if record.get("found") is False:
        return "negative"
    if record.get("found") is True:
        return "positive"
    return "uncertain"


def probe():
    return (
        outcome(None) == "missing"
        and outcome({"complete": False, "found": False}) == "uncertain"
        and outcome({"complete": True}) == "uncertain"
        and outcome({"complete": True, "found": False}) == "negative"
        and outcome({"complete": True, "found": True}) == "positive"
    )


if __name__ == "__main__":
    if sys.argv[1] != "uncertain":
        sys.exit(2)
    sys.exit(10 if probe() else 11)
