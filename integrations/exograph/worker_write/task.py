"""What the launcher knows about one attempt, and its translation for the policy."""
import json
import re
from dataclasses import dataclass, fields

from integrations.exograph.drafts import Anchor, Attempt, Basis, Decision, Reproduction
from integrations.exograph.policy import ID, Source
from integrations.exograph.worker_write.record import canonical, sha256

COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # A branch name can move, a commit cannot.
ISSUE = re.compile(r"[1-9][0-9]{0,17}")
KINDS = {Basis.HUMAN_DECISION: "decision", Basis.REPORTED_OBSERVATION: "observation",
         Basis.AGENT_HYPOTHESIS: "hypothesis"}


def unique(pairs):
    """Refuse JSON in which a second value hides the first."""
    if len(dict(pairs)) != len(pairs):
        raise ValueError("repeated key")
    return dict(pairs)


def decode(text):
    try:
        return json.loads(text, object_pairs_hook=unique)
    except RecursionError:
        raise ValueError("nested too deeply") from None


def load_json(path):
    with open(path, encoding="utf-8") as file:
        return decode(file.read())


@dataclass(frozen=True, repr=False)
class Task:
    """Trusted input. Nothing in it may come from the worker's own output."""
    attempt: Attempt
    topic: str
    events: tuple
    records: tuple
    sources: dict  # By locator.

    @property
    def issue(self):
        return int(self.attempt.issue)


def load_task(data):
    """Check a decoded task file. The policy checks the topic."""
    names = {"version", "attempt", "topic", "events", "decisions", "reproductions", "anchors",
             "sources"}
    try:
        if data.keys() != names or type(data["version"]) is not int or data["version"] != 1:
            raise ValueError
        attempt = Attempt(**data["attempt"])
        if not COMMIT.fullmatch(attempt.revision) or not ISSUE.fullmatch(attempt.issue):
            raise ValueError
        # The policy is stricter about IDs than the draft.
        if not all(re.fullmatch(ID, name) for name in (attempt.run, attempt.attempt)):
            raise ValueError
        if any(type(row.get("rejected", [])) is not list for row in data["decisions"]):
            raise ValueError
        records = [
            *(Decision(**dict(row, rejected=tuple(row.get("rejected", ()))))
              for row in data["decisions"]),
            *(Reproduction(**row) for row in data["reproductions"]),
            *(Anchor(**row) for row in data["anchors"])]
        found = {"event:%s" % event["id"]: (event, event.get("revision"), None)
                 for event in data["events"]}
        for record in records:
            if record.issue != attempt.issue:  # The draft ignores these too.
                continue
            row = {item.name: getattr(record, item.name) for item in fields(record)}
            found[_locator(record)] = row, record.revision, getattr(record, "chosen", None)
        sources = {}
        for locator, known in data["sources"].items():
            if not {"origin", "author", "shared"} <= known.keys():
                raise ValueError
            row, revision, decision = found[locator]
            # The digest covers the whole record, so changed evidence needs a new approval.
            sources[locator] = Source(**dict(dict(repository=attempt.repository), **known),
                                      digest=sha256(row), revision=revision, decision=decision)
        return Task(attempt, data["topic"], tuple(canonical(event).encode("ascii")
                                                  for event in data["events"]),
                    tuple(records), sources)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("invalid task") from None


def _locator(record):
    if type(record) is Anchor:
        return "anchor:%s:%d@%s" % (record.path, record.line, record.revision)
    return "%s:%s" % ("decision" if type(record) is Decision else "reproduction", record.id)


def propose(sidecar, task, vault, note):
    """Turn a draft into the policy's candidate. Return it with the sources it may cite."""
    # The policy allows no `@` in an ID and keeps the revision in a field of its own.
    names = {locator: locator.replace("@" + sidecar.revision, "").replace("@", ":")
             for locator in task.sources}
    citations, author = [], sidecar.actor
    for support in sidecar.evidence:
        source = task.sources.get(support.locator)
        if source is None:  # The policy refuses what the launcher did not vouch for.
            citations.append(dict(source=support.locator.replace("@", ":"), origin="unknown",
                                  author="unknown", revision=None, digest="0" * 64))
            continue
        citations.append(dict(source=names[support.locator], origin=source.origin,
                              author=source.author, revision=source.revision,
                              digest=source.digest))
        if sidecar.basis is Basis.HUMAN_DECISION and source.decision == sidecar.finding:
            author = source.author
    candidate = dict(
        version=1, repository=sidecar.repository, issue=sidecar.issue, run=sidecar.run,
        attempt=sidecar.attempt, revision=sidecar.revision, vault=vault, path=note,
        recorded_by=sidecar.actor, author=author, model=sidecar.model,
        kind=KINDS[sidecar.basis], topic=task.topic, finding=sidecar.finding,
        rationale=sidecar.rationale, uncertainty=sidecar.uncertainty,
        next_action=sidecar.next_action, citations=citations, disagrees_with=[])
    return candidate, {names[locator]: source for locator, source in task.sources.items()}
