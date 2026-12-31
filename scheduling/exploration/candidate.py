"""Local wrapper around the investigation v1 JSON. No commands or route choices."""
from dataclasses import dataclass
import json

from metrics.usage.usage import text as identifier
from providers.contract import Budget, is_count, strict_json

MIN_TOKENS = 2  # one lookup and at most one insertion


def _text(value, limit=1000):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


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
            or not is_count(req["max_attempts"], 1) or req["max_attempts"] > 100
            or not _text(req["question"]) or not _text(item["novelty_reason"])):
        raise ValueError("invalid v1 request")
    for name, minimum, length in (("decision_refs", 0, 256), ("evidence_refs", 0, 256),
                                  ("hypotheses", 1, 1000)):
        values = req[name]
        if (not isinstance(values, list) or not minimum <= len(values) <= 32
                or not all(_text(v, length) for v in values)):
            raise ValueError("expected an array of strings")
    if (req["test_id"] != "retry_after_ack_loss"
            or req["outcome_rules"] != {"single_save": "refuted", "duplicate_save": "supported"}):
        raise ValueError("unsupported local investigation or interpretation")

    share, total = item["estimated_resources"], item["stop_condition"]
    for row in (share, total):
        _fields(row, "tokens seconds")
    budget = Budget(share["seconds"], total["seconds"], share["tokens"], total["tokens"])
    if budget.attempt_seconds != 60 or not MIN_TOKENS <= budget.attempt_tokens <= 10**12:
        raise ValueError("reserve one minute and between two and 10^12 tokens per step")
    return Candidate(identifier(req, "id"), json.dumps(item, sort_keys=True),
                     budget, req["max_attempts"])
