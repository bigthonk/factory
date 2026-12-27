"""Check one approved JSON field for an accepted outcomes trial."""
import json
import math
import re
import subprocess

from integrations.exograph.outcomes.retention import assess
from metrics.handoff_audit.inputs import fields, require
from metrics.memory.report import unique_fields

from .objects import read_blob, store


SCOPE = ("project", "repository", "vault", "issue")
CHECK = ("attempt", "evidence", "artifact", "revision", "by", "minute", "independent")
COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")


def _number(value):
    number = float(value)
    require(math.isfinite(number))
    return number


def decode(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields,
                      parse_float=_number, parse_constant=_number)


def _scalar(value):
    if type(value) is int:
        require(-(2**63) <= value < 2**63)
    elif isinstance(value, str):
        require(len(value.encode("utf-8")) <= 256)
    else:
        require(type(value) is bool)


def _validate(rule):
    fields(rule, (*SCOPE, *CHECK, "change", "expected", "path", "field", "op", "value"))
    require(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", rule["revision"]))
    require(isinstance(rule["path"], str))
    parts = rule["path"].split("/")
    require(1 <= len(parts) <= 8 and all(COMPONENT.fullmatch(p) for p in parts))
    require(COMPONENT.fullmatch(rule["field"]))
    _scalar(rule["value"])
    require(rule["op"] == "equals" or
            (rule["op"] == "at_least" and type(rule["value"]) is int))
    return parts


def _compare(raw, rule):
    obj = decode(raw)
    require(isinstance(obj, dict))
    value, target = obj[rule["field"]], rule["value"]
    _scalar(value)
    require(type(value) is type(target))
    if rule["op"] == "equals":
        return value == target
    return value >= target


def observe(root, data, rule):
    """Return an outcomes snapshot and a fixed status. Reject unapproved reads."""
    parts = _validate(rule)
    require(all(data[key] == rule[key] for key in SCOPE))
    require(isinstance(data["trials"], list))
    trials = data["trials"].copy()
    index, = [i for i, row in enumerate(trials) if row["attempt"] == rule["attempt"]]
    trial = trials[index]
    require(trial.get("check") is None)
    action, = trial["actions"]
    require(action["expected"] == rule["expected"] and action["change"] == rule["change"])
    check = {key: rule[key] for key in CHECK}

    # Probe eligibility on a disposable copy. Only #209 decides whether a check
    # would count (including attribution, independence, timing and reopens).
    trials[index] = dict(trial, check=dict(check, observed=action["expected"]))
    snapshot = dict(data, trials=trials)
    rows, _ = assess(snapshot, rule["project"])
    require(rows[index]["retained"] is True)
    trials[index] = dict(trial, check=check)

    objects = store(root)
    try:
        matched = _compare(read_blob(objects, rule["revision"], parts), rule)
    except (ValueError, KeyError, OSError, RecursionError, OverflowError, subprocess.SubprocessError):
        return snapshot, "unknown"
    if matched:
        check["observed"] = action["expected"]
        return snapshot, "match"
    # Use a reserved negative label distinct from the edit, never the blob value.
    check["observed"] = "different" if action["expected"] != "different" else "mismatch"
    return snapshot, "mismatch"
