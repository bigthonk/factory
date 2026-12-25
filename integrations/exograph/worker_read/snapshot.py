"""Project one authorized note into the read-only preflight interface."""
import re
from dataclasses import replace

from integrations.exograph.client.model import ProtocolError
from integrations.exograph.preflight import Claim, Status, retrieve

SLUG = r"[a-z0-9][a-z0-9._-]{0,99}"
WORD = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"
KINDS = ("decision", "attempt", "rejected", "handoff", "anchor")


def supported_path(path):
    return (type(path) is str and 0 < len(path) <= 512
            and all(part not in (".", "..") and re.fullmatch(r"[A-Za-z0-9._+-]+", part)
                    for part in path.split("/")))


def validate_catalog(catalog):
    if not isinstance(catalog, dict):
        raise ValueError("expected a public vocabulary")
    for key, claim in catalog.items():
        if (not isinstance(key, str) or not re.fullmatch(WORD, key)
                or not isinstance(claim, Claim) or claim.kind not in KINDS
                or not all(type(v) is str and v.strip() and len(v) <= 512 for v in claim)):
            raise ValueError("invalid vocabulary entry")


def note_path(repository):
    if not re.fullmatch(f"{SLUG}/{SLUG}", repository):
        raise ValueError("expected owner/project")
    return f"factory/{repository}/handoffs.md"


class Snapshot:
    """Search and read the same immutable snapshot, never a path chosen by a hit."""

    def __init__(self, document, query, vault, catalog):
        where = document.location
        if (where.note != note_path(query.repository) or where.vault != vault
                or not where.checksum or where.repo is not None
                or document.cut or document.truncated or document.next_lines is not None
                or (where.lines is not None and where.lines[0] != 1)):
            raise ProtocolError("bad_answer")
        lines = document.text.split("\n")
        hidden = {item.line for item in document.superseded}
        if any(number < 1 or number > len(lines) for number in hidden):
            raise ProtocolError("bad_answer")

        self.records = {}
        self.warnings = set()
        stale = False
        seen = set()
        for number, line in enumerate(lines, 1):
            if number in hidden or not line.startswith("- factory-v1 "):
                continue
            parts = line.split()
            if len(parts) not in (7, 8):
                self.warnings.add("invalid_record")
                continue
            _, _, key, issue, revision, path, claim, *anchor = parts
            if (not re.fullmatch("[1-9][0-9]{0,15}", key) or int(key) >= 2**53
                    or not all(re.fullmatch(WORD, v) for v in (issue, revision, claim))
                    or not supported_path(path)):
                self.warnings.add("invalid_record")
                continue
            record_id = int(key)
            if record_id in seen:
                raise ProtocolError("bad_answer")
            seen.add(record_id)
            if issue != query.issue and path not in query.paths:
                continue
            if revision != query.revision:
                stale = True
                continue
            entry = catalog.get(claim)
            if (anchor and (not re.fullmatch("[1-9][0-9]{0,9}", anchor[0])
                            or int(anchor[0]) >= 2**31)
                    or entry and (entry.kind == "anchor") != bool(anchor)):
                self.warnings.add("invalid_record")
                continue
            self.records[record_id] = dict(
                repository=query.repository, issue=issue, revision=revision, path=path,
                id=record_id, visible=True, claim=claim, line=int(anchor[0]) if anchor else None)
        if stale and not self.records:
            self.warnings.add("stale")

    def search(self, query, *, limit, timeout):
        # Apply preflight's current-revision priority before clipping the window.
        def priority(record):
            return (record["issue"] != query.issue, record["path"] not in query.paths, record["id"])

        return sorted(self.records.values(), key=priority)[:limit]

    def read(self, repository, record_id, *, timeout):
        return self.records[record_id]

    def brief(self, query, catalog):
        result = retrieve(query, self, catalog)
        if self.warnings and result.status in (Status.OK, Status.NO_HITS, Status.DEGRADED):
            warnings = self.warnings.union(result.warnings)
            status = Status.STALE if warnings == {"stale"} else Status.DEGRADED
            return replace(result, status=status, warnings=tuple(sorted(warnings)))
        return result
