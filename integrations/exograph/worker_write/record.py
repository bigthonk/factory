"""The saved form of one approved handoff, and how to read it back.

A record is one line of a note. The service stamps the author on it. Everything here treats
a line that was read as untrusted, and refuses one that is not exactly what `build` makes.
"""
import hashlib
import json
import re
from dataclasses import dataclass

from integrations.exograph.append import Record
from integrations.exograph.policy import FIELDS

TEXT_LIMIT = 2000  # The service takes no longer observation.
PROVENANCE = {"decision": "stated", "observation": "inferred", "hypothesis": "hunch"}
# The service wants a source from its own vault or this marker. The approval is the reason
# this line may exist, and the evidence is in the record itself.
UNSOURCED = "approved by a Factory operator"
MARKER = "factory-handoff"
HEAD = re.compile(r"- \[([^\]]*)\] (?=" + MARKER + r" )")
KEY = re.compile(MARKER + r" handoff-[0-9a-f]{32} ")
TAIL = re.compile(
    r" #(stated|inferred|hunch) \(by:([a-z0-9][a-z0-9-]*)@[0-9a-f]{8} \d{4}-\d\d-\d\d\) "
    r"\(unsourced - owner fiat, " + UNSOURCED + r"\) \(\d{4}-\d\d-\d\d\)\s*")
APPROVAL = re.compile(r"approval-[0-9a-f]{32}")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def sha256(value):
    return hashlib.sha256(canonical(value).encode("ascii")).hexdigest()


def note_path(repository, issue):
    return "repositories/%s/issues/%s.md" % (repository, issue)


def handoff_key(candidate):
    """One attempt has one handoff. Restarts, retries and edits keep its key."""
    return "handoff-" + sha256([candidate[name] for name in (
        "repository", "issue", "run", "attempt")])[:32]


@dataclass(frozen=True, repr=False)
class Saved:
    key: str
    candidate: dict
    record: Record

    def history(self):
        """The entry that the policy compares new candidates with."""
        entry = {name: self.candidate[name]
                 for name in ("vault", "repository", "topic", "kind", "finding")}
        return dict(entry, id=int(self.key[8:21], 16) + 1,
                    origins=[citation["origin"] for citation in self.candidate["citations"]],
                    approval=json.loads(self.record.content)["approval"])


def build(candidate, digest):
    """The record for content that is approved under this preview digest.

    The IDs depend on nothing else, so every redelivery finds the same record. Content that
    was reviewed again gets new ones, and the unchanged key still shows whose handoff it is.
    """
    return _saved(candidate, "approval-" + digest[:32])


def _saved(candidate, approval):
    key = handoff_key(candidate)
    attempt = key + "." + approval[9:25]
    evidence = "evidence-" + sha256([attempt, candidate["citations"]])[:32]
    content = canonical(dict(approval=approval, candidate=candidate))
    return Saved(key, candidate, Record(attempt, evidence, candidate["recorded_by"], content))


def text(saved):
    """The observation text. Characters that mean something in a note are escaped. They only
    occur inside JSON strings, so the content stays the same."""
    content = saved.record.content.replace("[[", "[\\u005b")
    for character in "#(@":
        content = content.replace(character, "\\u%04x" % ord(character))
    return "%s %s %s" % (MARKER, saved.key, content)


def parse(line, vault, note):
    """The record on a line of this note, or None if the line is something else. Raise
    `ValueError` for one that claims to be a record and is not."""
    head = HEAD.match(line)
    if head is None:
        return None
    key = KEY.match(line, head.end())
    if key is None:
        raise ValueError("unreadable record")
    try:
        content, end = json.JSONDecoder().raw_decode(line, key.end())
    except RecursionError:
        raise ValueError("unreadable record") from None
    tail = TAIL.fullmatch(line, end)
    if tail is None or type(content) is not dict or content.keys() != {"approval", "candidate"}:
        raise ValueError("unreadable record")
    approval, candidate = content["approval"], content["candidate"]
    if (type(approval) is not str or not APPROVAL.fullmatch(approval)
            or type(candidate) is not dict or candidate.keys() != FIELDS.keys()
            or not all(check(candidate[name]) for name, check in FIELDS.items())):
        raise ValueError("unreadable record")
    saved = _saved(candidate, approval)
    # The stamp is the service's word on who wrote the line. Its names are unique.
    if (text(saved) != line[head.end():end]
            or (candidate["vault"], candidate["path"]) != (vault, note)
            or note != note_path(candidate["repository"], candidate["issue"])
            or (head[1], tail[1]) != (candidate["kind"], PROVENANCE[candidate["kind"]])
            or candidate["recorded_by"] != "agent:" + tail[2]):
        raise ValueError("unreadable record")
    return saved
