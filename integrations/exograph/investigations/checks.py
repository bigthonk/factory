"""Check evidence without trusting whoever recorded it. Reads files and runs nothing."""
import hashlib
import json
import re
from contextlib import contextmanager
from pathlib import Path

from integrations.exograph.investigations.evidence import (
    changed_sources, result, seal, source_digests,
)
from integrations.exograph.investigations.request import (
    canonical, check_content, digest, is_id, load_json, read_file,
)

EVIDENCE_LIMIT = 1024 * 1024  # A request, a trace and saved records, all escaped to ASCII.


@contextmanager
def reading(name):
    """Report any structural damage as one plain error."""
    try:
        yield
    except (KeyError, IndexError, TypeError, AttributeError, UnicodeError, RecursionError,
            json.JSONDecodeError):
        raise ValueError(f"the {name} is damaged") from None


def _is_hash(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _is_rows(value):
    return value is None or type(value) is list and all(type(row) is dict for row in value)


def reference(raw):
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _check_evidence(raw):
    """Validate the fields that others follow from, then recompute the exact bytes."""
    evidence = json.loads(raw.decode("ascii"))
    agreed = check_content({key: evidence[key] for key in (
        "project", "queue_item", "request", "test")})
    number, previous = evidence["attempt"], evidence["previous"]
    if type(number) is not int or not 1 <= number <= agreed["request"]["max_attempts"]:
        raise ValueError("invalid attempt number")
    if (previous is None) != (number == 1):
        raise ValueError("the attempt history is incomplete")
    approval, sources = evidence["approval"], evidence["sources"]
    if set(approval) != {"id", "digest"} or not is_id(approval["id"]):
        raise ValueError("evidence names no approval")
    if approval["digest"] != digest(agreed):
        raise ValueError("the approval covers different content")
    if (type(sources) is not dict or set(sources) != set(source_digests(agreed["test"]["id"]))
            or not all(map(_is_hash, sources.values()))):
        raise ValueError("evidence does not identify its sources")
    if not _is_rows(evidence["trace"]) or not _is_rows(evidence["saved"]):
        raise ValueError("invalid trace or saved records")
    unseen = evidence["execution"] in ("not_started", "interrupted")
    if unseen and (evidence["trace"], evidence["saved"]) != (None, None):
        raise ValueError("an attempt that recorded nothing has a trace or saved records")
    rebuilt = seal(agreed, approval, *(evidence[key] for key in (
        "attempt", "previous", "sources", "execution", "trace", "saved")))
    if raw != canonical(rebuilt).encode("ascii"):
        changed = changed_sources(evidence)
        raise ValueError("the outcome does not follow from the evidence" + (
            f" under this checkout, where these sources differ: {', '.join(changed)}"
            if changed else ""))
    return evidence, agreed


def check_history(raws):
    """Check every attempt of one request, oldest first. Return the parsed evidence."""
    history, previous, content = [], None, None
    for number, raw in enumerate(raws, 1):
        evidence, agreed = _check_evidence(raw)
        if (evidence["attempt"] != number or evidence["previous"] != previous
                or history and (agreed != content or history[-1]["observation"] is not None)):
            raise ValueError("the attempt history is incomplete or inconsistent")
        history.append(evidence)
        previous, content = reference(raw), agreed
    return history


def verify(directory):
    """Recompute an exported result from its evidence alone, back to the first attempt."""
    directory = Path(directory)
    with reading("export"):
        latest = load_json(directory / "result.json")
        raws, wanted, left = [], latest["result_refs"][0], None
        while left != 0:  # Attempt numbers must count down to 1, which bounds the walk.
            name = wanted[len("sha256:"):]
            if not _is_hash(name):
                raise ValueError("invalid evidence reference")
            raw = read_file(directory / "evidence" / f"{name}.json", EVIDENCE_LIMIT)
            if reference(raw) != wanted:
                raise ValueError("evidence does not match its reference")
            evidence, _ = _check_evidence(raw)
            if left not in (None, evidence["attempt"]):
                raise ValueError("the attempt history is incomplete or inconsistent")
            raws.append(raw)
            wanted, left = evidence["previous"], evidence["attempt"] - 1
        raws.reverse()
        history = check_history(raws)
        if canonical(latest) != canonical(result(history[-1], digest(history[-1]))):
            raise ValueError("the result does not match its evidence")
        changed = sorted({name for evidence in history for name in changed_sources(evidence)})
    answer = dict(verified=not changed, request_id=latest["request_id"],
                  outcome=latest["outcome"], attempts=[row["outcome"] for row in history])
    return dict(answer, changed_sources=changed) if changed else answer
