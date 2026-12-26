"""Local wrapper around the investigation v1 JSON. No commands or route choices."""
from dataclasses import dataclass
import json

from providers.contract import Budget, is_count, strict_json


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _fields(row, names):
    if not isinstance(row, dict) or set(row) != set(names.split()):
        raise ValueError("unexpected or missing fields")


@dataclass(frozen=True)
class Candidate:
    identity: str
    envelope: str
    budget: Budget
    attempts: int


def parse(text):
    item = strict_json(text)
    _fields(item, "request novelty_reason estimated_resources stop_condition")
    req = item["request"]
    _fields(req, "version id question decision_refs evidence_refs hypotheses "
                 "test_id outcome_rules max_attempts")
    if (type(req["version"]) is not int or req["version"] != 1
            or not is_count(req["max_attempts"], 1)
            or not all(map(_text, (req["id"], req["question"], item["novelty_reason"])))):
        raise ValueError("invalid v1 request")
    for name in ("decision_refs", "evidence_refs", "hypotheses"):
        if not isinstance(req[name], list) or not all(map(_text, req[name])):
            raise ValueError("expected an array of strings")
    if (req["test_id"] != "retry_after_ack_loss"
            or req["outcome_rules"] != {"single": "refuted", "duplicate": "supported"}):
        raise ValueError("unsupported local investigation or interpretation")

    share, total = item["estimated_resources"], item["stop_condition"]
    for row in (share, total):
        _fields(row, "tokens seconds")
    budget = Budget(share["seconds"], total["seconds"], share["tokens"], total["tokens"])
    if budget.attempt_seconds != 60 or not 2 <= budget.attempt_tokens <= 10**12:
        raise ValueError("a fixture step needs one minute and up to two tokens")
    return Candidate(req["id"], json.dumps(item, sort_keys=True), budget, req["max_attempts"])
