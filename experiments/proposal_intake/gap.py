"""Private, read-only compatibility check for a #1308 direct replay export."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Optional, Tuple

from providers.contract import is_count, strict_json

from .intake import Premise, _index, _text


INSTRUCTIONS = ("For review only. Substitute only the listed direct inputs in the failed "
                "runs. Repeat controls unchanged. Leave the question open unless all "
                "readings match one full prediction.")
FIELDS = {"version", "id", "question", "decision_refs", "evidence_refs",
          "test_id", "outcome_rules", "hypotheses", "max_attempts"}


@dataclass(frozen=True)
class Compatibility:
    status: str
    request_id: Optional[str]
    fields: Tuple[str, ...] = ()
    clearance: str = "human_required"


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _matches(premise, request):
    if not isinstance(premise, Premise) or not isinstance(premise.proposal, str):
        return False
    try:
        return _canonical(strict_json(premise.proposal)) == _canonical(request)
    except (ValueError, RecursionError):
        return False


class _Incomplete(ValueError):
    pass


def _require(condition, field):
    if not condition:
        raise _Incomplete(field)


def _embedded(text, keys, field):
    try:
        obj = strict_json(text)
        _require(isinstance(obj, dict) and obj.keys() == keys and _canonical(obj) == text, field)
    except (ValueError, RecursionError):
        raise _Incomplete(field) from None
    return obj


def _label(value):
    return _text(value) and value == value.strip()


def _procedure(request):
    question = request["question"]
    _require(_text(question) and len(question) <= 1000, "question")
    lines = question.rsplit("\n", 2)
    _require(len(lines) == 3 and lines[1] == INSTRUCTIONS and lines[0].startswith("measurable: ")
             and lines[0][len("measurable: "):].strip(), "question")
    raw = lines[2]
    plan = _embedded(raw, {"name", "replace", "failed", "controls", "cost", "max_cost"},
                     "procedure")
    _require(_label(plan["name"]), "name")
    for field, minimum in (("failed", 2), ("controls", 1)):
        runs = plan[field]
        _require(isinstance(runs, list) and len(runs) >= minimum and all(map(_label, runs))
                 and len(set(runs)) == len(runs), field)
    _require(set(plan["failed"]).isdisjoint(plan["controls"]), "controls")
    _require(is_count(plan["cost"], 1) and is_count(plan["max_cost"], 1)
             and plan["cost"] <= plan["max_cost"], "cost")
    return plan


def _comparison(request, plan):
    runs = frozenset(plan["failed"] + plan["controls"])
    hypotheses = request["hypotheses"]
    _require(isinstance(hypotheses, list) and len(hypotheses) == 2, "hypotheses")
    causes, predictions, rules = {}, {}, {}
    for raw, answer, outcome in zip(hypotheses, ("yes", "no"), ("supported", "refuted")):
        _require(_text(raw) and len(raw) <= 1000, "hypotheses")
        item = _embedded(raw, {"answer", "cause", "predict"}, "hypotheses")
        cause = item["cause"]
        _require(item["answer"] == answer and isinstance(cause, dict)
                 and cause.keys() == {"kind", "name"} and _label(cause["name"])
                 and cause["kind"] in ("test", "fixture", "assumption", "output"), "causes")
        causes[answer] = cause
        prediction = item["predict"]
        _require(isinstance(prediction, dict) and prediction.keys() == runs
                 and all(v in ("pass", "fail") for v in prediction.values())
                 and all(prediction[c] == "pass" for c in plan["controls"]), outcome)
        # In #1308 the entire serialized prediction is one v1 observation key.
        key = _canonical(prediction)
        _require(len(key) <= 100 and key not in rules, "outcome_rules")
        rules[key] = outcome
        predictions[outcome] = prediction
    _require(request["outcome_rules"] == rules, "outcome_rules")
    _require(causes["yes"] != causes["no"], "causes")
    changes = plan["replace"]
    _require(isinstance(changes, dict) and changes and changes.keys() <= causes.keys(), "replace")
    for answer, value in changes.items():
        cause = causes[answer]
        # Only fixture labels use the producer's output: reference syntax.
        _require(_label(value) and value != cause["name"] and cause["kind"] != "output"
                 and not (cause["kind"] == "fixture" and value.startswith("output:")), "replace")
    return dict(name=plan["name"], failed=frozenset(plan["failed"]),
                controls=frozenset(plan["controls"]), replace=changes, causes=causes,
                observations=runs, **predictions)


def _references(request, runs, premise, current, granted_projects):
    """Check every pin against both the retained binding and today's readable records."""
    expected = _index(premise.sources)
    available = _index(current)
    _require(expected and available and isinstance(granted_projects, frozenset)
             and all(map(_text, granted_projects)), "references")
    seen, revisions = set(), {}
    questions = receipts = 0
    for field in ("decision_refs", "evidence_refs"):
        refs = request[field]
        _require(isinstance(refs, list) and 1 <= len(refs) <= 32, "references")
        for pin in refs:
            _require(_text(pin) and len(pin) <= 256, "references")
            ref, _, revision = pin.rpartition("@")
            note, _, line = ref.rpartition("#")
            _require(_text(note) and ref not in seen and re.fullmatch("sha256:[a-f0-9]{64}", revision)
                     and revisions.get(note, revision) == revision, "references")
            revisions[note] = revision
            seen.add(ref)
            if field == "evidence_refs" and re.fullmatch("L[1-9][0-9]*", line):
                receipts += 1
            else:
                _require(re.fullmatch(r"\^[0-9a-f]{12}", line), "references")
                if field == "evidence_refs":
                    questions += 1
            source = expected.get(ref)
            _require(source and source.revision == revision and source.project in granted_projects
                     and available.get(ref) == source, "references")
    _require(expected.keys() == seen and questions == 1 and receipts == len(runs), "references")


def _compare(identity, required, executor, cost_unit, ceiling):
    if not isinstance(executor, dict) or not _label(executor.get("test_id")):
        return Compatibility("incomplete", identity, ("executor",))
    if executor["test_id"] != "gap_direct_replay":
        return Compatibility("unsupported", identity, ("test_id",))
    if not _label(cost_unit) or not _label(executor.get("cost_unit")):
        return Compatibility("incomplete", identity, ("cost_unit",))
    if not is_count(executor.get("cost_bound"), 1):
        return Compatibility("incomplete", identity, ("cost_bound",))

    differences = []
    for field, needed in required.items():
        offered = executor.get(field)
        if type(offered) is not type(needed):
            return Compatibility("incomplete", identity, (field,))
        if field == "observations":
            if not needed <= offered:
                differences.append(field)
        elif offered != needed:
            differences.append(field)
    if executor["cost_unit"] != cost_unit:
        differences.append("cost_unit")
    if executor["cost_bound"] > ceiling:
        differences.append("max_cost")
    return Compatibility("unsupported" if differences else "compatible", identity, tuple(differences))


def check_export(text, *, executor=None, premise=None, current=None, granted_projects=None,
                 cost_unit=None):
    """Inspect one supplied export inside its original audience. Never dispatch it."""
    identity = None
    try:
        _require(isinstance(text, str) and len(text) <= 65536 and len(text.encode()) <= 65536,
                 "request")
        request = strict_json(text)
        _require(isinstance(request, dict), "request")
        _require(_text(request.get("id"))
                 and re.fullmatch("gap-[0-9a-f]{64}", request["id"]), "id")
        identity = request["id"]
        _require(request.keys() == FIELDS and is_count(request["version"])
                 and request["version"] == 1 and request["test_id"] == "gap_direct_replay"
                 and is_count(request["max_attempts"]) and request["max_attempts"] == 1, "request")
        content = {k: v for k, v in request.items() if k != "id"}
        _require(identity == "gap-" + sha256(_canonical(content).encode()).hexdigest(), "id")
        # The producer emits ASCII canonical JSON followed by a newline.
        _require(len(_canonical(request)) + 1 <= 65536, "request")
        _require(_matches(premise, request), "premise")
        plan = _procedure(request)
        required = _comparison(request, plan)
        _references(request, required["observations"], premise, current, granted_projects)
    except _Incomplete as error:
        return Compatibility("incomplete", identity, (str(error),))
    except (ValueError, RecursionError):
        return Compatibility("incomplete", identity, ("request",))
    return _compare(identity, required, executor, cost_unit, plan["max_cost"])
