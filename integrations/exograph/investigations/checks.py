"""Check evidence without trusting whoever recorded it. Reads files and runs nothing."""
import hashlib
import json
import re
from contextlib import contextmanager
from pathlib import Path

from integrations.exograph.investigations.evidence import result, seal, source_digests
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
    rebuilt = seal(agreed, approval, *(evidence[key] for key in (
        "attempt", "previous", "sources", "execution", "trace", "saved")))
    if raw != canonical(rebuilt).encode("ascii"):
        raise ValueError("the outcome does not follow from the evidence")
    return evidence, agreed


def check_history(raws):
    """Check every attempt of one request, oldest first. Return the parsed evidence."""
    history, previous, content = [], None, None
    for number, raw in enumerate(raws, 1):
        evidence, agreed = _check_evidence(raw)
        if (type(evidence["attempt"]) is not int or evidence["attempt"] != number
                or evidence["previous"] != previous or number > agreed["request"]["max_attempts"]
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
        raws, wanted = [], latest["result_refs"][0]
        while not raws or wanted is not None:
            name = wanted[len("sha256:"):]
            if not _is_hash(name):
                raise ValueError("invalid evidence reference")
            raw = read_file(directory / "evidence" / f"{name}.json", EVIDENCE_LIMIT)
            if reference(raw) != wanted:
                raise ValueError("evidence does not match its reference")
            raws.insert(0, raw)
            wanted = json.loads(raw.decode("ascii"))["previous"]
        history = check_history(raws)
        if canonical(latest) != canonical(result(history[-1], digest(history[-1]))):
            raise ValueError("the result does not match its evidence")
        current = source_digests(history[-1]["test"]["id"])
        changed = sorted({name for evidence in history for name in current
                          if evidence["sources"][name] != current[name]})
    answer = dict(verified=not changed, request_id=latest["request_id"],
                  outcome=latest["outcome"], attempts=[row["outcome"] for row in history])
    return dict(answer, changed_sources=changed) if changed else answer
