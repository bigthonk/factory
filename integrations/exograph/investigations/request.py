"""Read the shared v1 request and the operator's files. Performs no other work."""
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from dispatcher.plan import load as load_queue, unique
from integrations.exograph.investigations.evidence import TESTS

LIMIT = 64 * 1024
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")
OUTCOMES = ("supported", "refuted", "inconclusive")
MAX_ATTEMPTS = 100


class RequestError(ValueError):
    """The request is not a valid v1 request. The message never quotes it."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode("ascii")).hexdigest()


def _refuse(literal):
    raise ValueError("not a JSON number")


def read_file(path, limit=LIMIT):
    try:
        with Path(path).open("rb") as file:
            data = file.read(limit + 1)
    except OSError:
        raise ValueError(f"cannot read {Path(path).name}") from None
    if len(data) > limit:
        raise ValueError(f"{Path(path).name} is larger than {limit} bytes")
    return data


def parse_json(data):
    """Refuse repeated keys and NaN, which could hide a contradiction."""
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=_refuse)


def load_json(path, limit=LIMIT):
    """Read one strict JSON file. Do not quote the content on failure."""
    data = read_file(path, limit)
    try:
        return parse_json(data)
    except (ValueError, RecursionError):
        raise ValueError(f"{Path(path).name} is not valid JSON") from None


def is_id(value):
    return type(value) is str and ID.fullmatch(value) is not None


def _count(value, most):
    return type(value) is int and 1 <= value <= most


def is_text(value, most=1000):
    return type(value) is str and bool(value.strip()) and len(value) <= most


def _texts(value, least, most=1000):
    return (type(value) is list and least <= len(value) <= 32
            and all(is_text(v, most) for v in value))


def _rules(value):
    return (type(value) is dict and 1 <= len(value) <= 32 and all(is_text(k, 100) for k in value)
            and all(type(v) is str and v in OUTCOMES for v in value.values()))


REQUEST = {
    "version": lambda v: type(v) is int and v == 1,
    "id": is_id,
    "question": is_text,
    "decision_refs": lambda v: _texts(v, 0, 256),
    "evidence_refs": lambda v: _texts(v, 0, 256),
    "hypotheses": lambda v: _texts(v, 1),
    "test_id": is_id,
    "outcome_rules": _rules,
    "max_attempts": lambda v: _count(v, MAX_ATTEMPTS),
}


def parse_request(value):
    if type(value) is not dict:
        raise RequestError("expected an object")
    if set(value) != set(REQUEST):
        missing = sorted(set(REQUEST) - set(value))
        raise RequestError(f"missing {missing}" if missing else "unknown fields")
    for name, valid in REQUEST.items():
        if not valid(value[name]):
            raise RequestError(f"invalid {name}")
    return value


def unknown_observations(request):
    """Return rule keys that the registered test can never observe."""
    return set(request["outcome_rules"]) - set(TESTS[request["test_id"]].observations)


def content(project, queue_item, request, settings):
    """Everything an operator approves: what runs, for whom, and under which queue item."""
    test = dict(id=request["test_id"], **settings)
    return dict(project=project, queue_item=queue_item, request=request, test=test)


def check_content(value):
    """Validate content that was read back from the journal or an export."""
    _fields(value, ("project", "queue_item", "request", "test"), "content")
    if type(value["test"]) is not dict:
        raise ValueError("content: the test is not an object")
    test = dict(value["test"])
    if test.pop("id") != parse_request(value["request"])["test_id"]:
        raise ValueError("content: the test is not the requested one")
    if unknown_observations(value["request"]):
        raise ValueError("content: the rules name an unknown observation")
    check_test(value["request"]["test_id"], test)
    if not is_text(value["project"], 128) or not is_text(value["queue_item"], 256):
        raise ValueError("content: invalid project or queue item")
    return value


@dataclass(frozen=True)
class Config:
    policy: dict
    approvals: list
    queue: dict


def _fields(row, names, where):
    if type(row) is not dict or set(row) != set(names):
        raise ValueError(f"{where}: expected exactly {sorted(names)}")


def check_test(name, settings):
    if name not in TESTS:
        raise ValueError("test is not registered in this checkout")
    _fields(settings, ("subject", "timeout_seconds"), "test")
    if settings["subject"] not in TESTS[name].subjects:
        raise ValueError("unknown test subject")
    if not _count(settings["timeout_seconds"], 600):
        raise ValueError("timeout_seconds must be 1 to 600")


def _policy(policy):
    _fields(policy, ("version", "project", "approvers", "attempt_quota", "max_attempts", "tests"),
            "policy")
    if not (type(policy["version"]) is int and policy["version"] == 1
            and is_text(policy["project"], 128) and _texts(policy["approvers"], 0, 128)
            and type(policy["attempt_quota"]) is int and policy["attempt_quota"] >= 0
            and _count(policy["max_attempts"], MAX_ATTEMPTS) and type(policy["tests"]) is dict):
        raise ValueError("policy: invalid value")
    for name, settings in policy["tests"].items():
        check_test(name, settings)


def _approvals(approvals):
    if type(approvals) is not list:
        raise ValueError("approvals: expected a list")
    for row in approvals:
        _fields(row, ("version", "id", "request_id", "queue_item", "approver", "decision",
                      "digest"), "approval")
        if not (type(row["version"]) is int and row["version"] == 1 and is_id(row["id"])
                and is_id(row["request_id"]) and is_text(row["queue_item"], 256)
                and is_text(row["approver"], 128) and row["decision"] in ("approve", "reject")
                and type(row["digest"]) is str and re.fullmatch("[0-9a-f]{64}", row["digest"])):
            raise ValueError("approval: invalid value")
    if len({row["id"] for row in approvals}) != len(approvals):
        raise ValueError("approvals: repeated id")


def load_config(directory):
    """Load the operator's policy, approvals and queue. Any mistake here stops everything."""
    policy, approvals, queue = (load_json(Path(directory) / f"{name}.json")
                                for name in ("policy", "approvals", "queue"))
    _policy(policy)
    _approvals(approvals)
    load_queue(queue)
    return Config(policy, approvals, queue)
