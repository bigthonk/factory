"""Give a fresh worker the handoffs that an operator approved. Only reads.

Reads one JSON task on stdin and prints one JSON result. The worker gets `brief` and nothing
else. The other fields are for the launcher.
"""
import argparse
import json
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

from integrations.exograph import worker_read
from integrations.exograph.client.hosted import HostedClient
from integrations.exograph.preflight import Claim, Limits, Query, Status, retrieve
from integrations.exograph.worker_write.record import Saved, build, sha256
from integrations.exograph.worker_write.remote import Remote, WrongWorker
from integrations.exograph.worker_write.settings import latest_decision, load_settings
from integrations.exograph.worker_write.task import ISSUE, decode, load_json
from workers.memory import State, Supervisor

LIMITS = Limits(tokens=4096)
RUN = "outcomes"  # Corrections are no attempt of a worker, so they have a run of their own.
OBSERVER = "service:github-outcomes"


@dataclass(frozen=True, repr=False)
class Located(Saved):
    """A record and the service that holds it. The record itself names only its vault, and
    two services can have vaults of the same name."""
    server: str

    @property
    def source(self):
        return dict(server=self.server, vault=self.candidate["vault"])


def located(saved, server):
    return Located(saved.key, saved.candidate, saved.record, server)


def record_id(saved):
    """The number that citations, corrections and outcomes use for this record."""
    return saved.history()["id"]


def locator(saved):
    return "handoff:%d" % record_id(saved)


@dataclass(frozen=True)
class Found(worker_read.Result):
    """The result of `worker_read` with the records behind it."""
    records: tuple = field(default=(), repr=False)  # Everything relevant, shown or not.

    def shown(self):
        """The locators that the brief contains."""
        return [json.loads(line)["source"] for line in self.brief.splitlines()]

    def to_dict(self):
        return dict(super().to_dict(), found=[
            dict(source=locator(saved), author=saved.record.author, issue=saved.candidate["issue"],
                 attempt=saved.candidate["attempt"]) for saved in self.records])


class Reader(Remote):
    """The session of `worker_write` without its write."""

    def open(self):
        self._ask("open")
        status = self._ask("status")
        if status.chain != (self.worker.identity,) or status.identity_trust != "credential":
            raise WrongWorker("identity_mismatch")
        if self.worker.vault not in status.vaults:
            raise WrongWorker("vault_not_readable")

    def append(self, destination, record, *, expected):
        raise PermissionError


def approved(settings, previews, vault):
    """The records in this vault that the operator's latest decisions allow, by handoff.

    `previews` are outputs of `worker_write preview` from the operator's own folder. A record
    in a note counts only if it equals one of these, so nobody can add words to the brief.
    """
    found = {}
    for shown in previews:
        preview = shown.get("preview")
        if preview is None:  # There was nothing to approve.
            continue
        if sha256(preview) != shown["digest"]:
            raise ValueError("a preview was changed")
        place = preview["destination"]
        if (place["server"], place["vault"]) != (settings.client.endpoint, vault):
            continue  # An approval holds for one vault of one service, even if another has a copy.
        decision = latest_decision(settings, preview["handoff"])
        if (decision is not None and decision["decision"] == "approve"
                and decision["digest"] == shown["digest"]
                and decision["approver"] in settings.approvers):
            saved = located(build(preview["content"], shown["digest"]), place["server"])
            found[saved.key] = saved
    return found


def disputes(candidate):
    """The records that an approved record contradicts. The writer lists those it found in the
    note at that moment. A correction also names its target, even if the note had lost it."""
    found = set(candidate["disagrees_with"])
    cited = {row["source"]: row for row in candidate["citations"]}
    if (candidate["run"] == RUN and {"event:handoff", "event:landing"} <= set(cited)
            and cited["event:landing"]["author"] == OBSERVER):
        kind, _, number = cited["event:handoff"]["origin"].partition(":")
        if kind == "handoff" and number.isdecimal():
            found.add(int(number))
    return found


def claim(saved):
    """What the brief says about one approved record."""
    candidate = saved.candidate
    if candidate["kind"] == "decision":
        return Claim("decision", candidate["topic"], candidate["finding"])
    return Claim("handoff", candidate["topic"],
                 "%s: %s" % (candidate["kind"].capitalize(), candidate["finding"]))


class Notes:
    """The source of `preflight.retrieve`, from records that were read before."""

    def __init__(self, records, allowed, query):
        self.records, self.rows = [], {}
        # From what the operator approved, not from the notes. A correction that is damaged, not
        # indexed yet or not relevant itself must not bring a disputed record back.
        # A record that neither they nor the notes hold may be in a vault this worker cannot read.
        known = {record_id(saved) for saved in (*allowed.values(), *records)}
        self.disagreements = [
            (record_id(saved), old) for saved in allowed.values()
            if saved.candidate["repository"] == query.repository
            for old in disputes(saved.candidate) & known]
        for saved in records:
            if saved.candidate["repository"] != query.repository:
                raise ValueError("a record of another repository")
            paths = [citation["source"].split(":")[1] for citation in saved.candidate["citations"]
                     if citation["source"].startswith("anchor:")]
            path = next((path for path in paths if path in query.paths), None)
            if saved.candidate["issue"] != query.issue and path is None:
                continue
            known = allowed.get(saved.key)
            usable = known is not None and known.record == saved.record
            row = dict(id=record_id(saved), repository=query.repository, visible=True,
                       issue=saved.candidate["issue"], revision=saved.candidate["revision"],
                       path=path or saved.candidate["path"], claim=saved.key if usable else None)
            if self.rows.setdefault(row["id"], row) != row:
                raise ValueError("two records share an ID")
            self.records.append(saved)

    def search(self, query, *, limit, timeout):
        def rank(row):
            return (row["revision"] != query.revision, row["issue"] != query.issue, row["id"])

        return sorted(self.rows.values(), key=rank)[:limit]

    def read(self, repository, number, *, timeout):
        return self.rows[number]

    def mark(self, brief):
        """Say on both sides which records disagree, even if one side was cut off. A worker
        should not follow a `disputed_by` line without asking."""
        lines, left, warnings = [], LIMITS.tokens, brief.warnings
        for line in brief.text.splitlines():
            row = json.loads(line)
            number = int(row["source"].partition(":")[2])
            for name, others in (
                    ("disagrees_with", {old for new, old in self.disagreements if new == number}),
                    ("disputed_by", {new for new, old in self.disagreements if old == number})):
                if others:
                    row[name] = ["handoff:%d" % other for other in sorted(others)]
            line = json.dumps(row, separators=(",", ":")) + "\n"
            left -= len(line)
            if left < 0:
                warnings = tuple(sorted({*warnings, "token_limit"}))
                break
            lines.append(line)
        status = Status.DEGRADED if warnings else brief.status
        return replace(brief, status=status, text="".join(lines), warnings=warnings)


def preflight(task, identity, settings, previews, *, supervisor=None,
              owns=lambda attempt: True, connect=HostedClient):
    """Look up the approved handoffs for one attempt. An outage never stops the task.

    `task` is the envelope of `worker_read`. Everything else comes from the operator.
    `previews` is a function that returns what is in the operator's folder when it is called.
    """
    worker_read.preflight(task)  # Memory is off here. This only checks the envelope.
    if not settings.enabled:
        return Found("disabled", "disabled", "disabled")
    if not ISSUE.fullmatch(task["issue"]):
        raise ValueError("expected an issue number")
    query = Query(task["repository"], task["issue"], task["revision"], tuple(task["paths"]))
    worker = settings.workers.get(identity)
    if worker is None or query.repository not in worker.repositories:
        return Found("denied", "worker_not_configured", "unknown")
    seen = []

    def look(call):
        remote = Reader(connect(settings.client, worker.secret), worker, query.repository,
                        int(query.issue), call.io, call.cancellation)
        try:
            remote.open()
            _, here = remote.saved()
            records = [located(saved, settings.client.endpoint)
                       for saved in (*here, *remote.elsewhere())]
        except WrongWorker:
            raise PermissionError from None
        finally:
            remote.close()
        # Last, because a correction may have been approved and saved during the reads.
        allowed = approved(settings, previews(), worker.vault)
        notes = Notes(records, allowed, query)
        brief = notes.mark(retrieve(
            query, notes, {key: claim(saved) for key, saved in allowed.items()}, limits=LIMITS))
        seen.append((brief, tuple(notes.records)))
        return brief

    report = (supervisor or Supervisor()).session(task["attempt"], owns).preflight(look)
    records = next((found for brief, found in list(seen) if brief is report.brief), ())
    coverage = "complete" if report.state is State.READY else "partial" if report.brief else "unknown"
    return Found(report.state.value, report.reason, coverage, report.text,
                 report.brief.warnings if report.brief else (), report.continue_task, records)


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="reader", description=__doc__.partition("\n")[0])
    parser.add_argument("--settings", required=True, help="the operator's worker_write settings")
    parser.add_argument("--identity", required=True, metavar="agent:NAME")
    parser.add_argument("--previews", required=True, metavar="FOLDER",
                        help="the operator's folder of *.preview.json files")
    options = parser.parse_args(arguments)
    try:
        task = decode(sys.stdin.read())
        settings = load_settings(options.settings)

        def previews():
            return [load_json(path) for path in sorted(Path(options.previews).glob("*.preview.json"))]

        if settings.enabled:
            previews()  # An unusable folder is the operator's mistake, not an outage.
        result = preflight(task, options.identity, settings, previews)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        print(json.dumps(dict(state="unusable", reason="invalid task, settings or previews")))
        return 2
    print(json.dumps(result.to_dict()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
