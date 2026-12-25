"""Run fictional tasks through memory failures. Nothing leaves this process."""
import json
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, enumerate as threads
from time import sleep

from integrations.exograph.append import (
    Approval, ChecksumConflict, Coordinator, Destination, Record, Snapshot)
from integrations.exograph.client.model import AuthenticationError, Unavailable, UncertainWrite
from integrations.exograph.preflight import Limits as BriefLimits, retrieve
from integrations.exograph.preflight.__main__ import CATALOG, HISTORY, QUERY, Fixture
from workers.leases import LEASE_MINUTES, Leases
from workers.memory import Limits, Supervisor

LIMITS = Limits(preflight_seconds=2, postflight_seconds=2, backoff_seconds=0.001)
ISSUE = 7
NOTE = Destination("team", "repositories/sample/export/issues/%d.jsonl" % ISSUE)


class Memory:
    """A synthetic service. `fault` runs before every answer. With `fail_after_append` the
    next append lands, but its receipt is lost and the service goes down."""

    def __init__(self):
        self.source, self.records = Fixture(HISTORY), ()
        self.fault = None
        self.fail_after_append = False
        self.requests = 0

    def request(self):
        self.requests += 1
        if self.fault is not None:
            self.fault()

    def search(self, query, *, limit, timeout):
        self.request()
        return self.source.search(query, limit=limit, timeout=timeout)

    def find(self, repository, record_id, *, timeout):
        self.request()
        return self.source.read(repository, record_id, timeout=timeout)

    def snapshot(self):
        self.request()
        return Snapshot(NOTE, str(len(self.records)) if self.records else None, self.records)

    def append(self, record, expected):
        if self.snapshot().checksum != expected:
            raise ChecksumConflict
        self.records += (record,)
        if self.fail_after_append:
            self.fail_after_append, self.fault = False, offline
            raise UncertainWrite("connection_lost", "note_append")


class Reads:
    """The source that `retrieve` expects, with every request inside `call.io()`."""

    def __init__(self, call, memory):
        self.call, self.memory = call, memory

    def search(self, query, *, limit, timeout):
        with self.call.io():
            return self.memory.search(query, limit=limit, timeout=timeout)

    def read(self, repository, record_id, *, timeout):
        with self.call.io():
            return self.memory.find(repository, record_id, timeout=timeout)


class Writes:
    """The tool that `Coordinator` expects, with every request inside `call.io()`."""

    def __init__(self, call, memory):
        self.call, self.memory = call, memory

    def read(self, destination):
        with self.call.io():
            return self.memory.snapshot()

    def append(self, destination, record, *, expected):
        with self.call.io():
            self.memory.append(record, expected)


class Reconciliation:
    """Stands in for a `Call` when an operator runs a handoff outside any worker."""

    io = staticmethod(nullcontext)


class Factory:
    """The worker around the memory. Its build check is the same whatever memory does."""

    def __init__(self, root, limits=LIMITS):
        self.now = 0
        self.memory = Memory()
        self.leases = Leases(root)
        self.journal = root / "journal.sqlite"
        self.supervisor = Supervisor(limits, clock=lambda: self.now)

    def brief(self, call):
        seconds = min(1, call.remaining)
        return retrieve(QUERY, Reads(call, self.memory), CATALOG,
                        limits=BriefLimits(milliseconds=int(seconds * 1000)))

    def task(self, issue, *, build=lambda: "pass", approve=True, meanwhile=lambda: None):
        """Preflight, build, postflight, completion. Returns one row for the demonstration."""
        attempt = self.leases.claim(issue)
        memory = self.supervisor.session(attempt.attempt_id, self.leases.heartbeat)
        before = memory.preflight(self.brief)
        checks = build()  # Mandatory, and given no memory report to excuse a failure.
        meanwhile()
        record = Record(attempt.attempt_id, "proof-" + issue, "worker-a", "Tests " + checks)
        approvals = {record.attempt: Approval(NOTE, record, True)} if approve else {}

        def handoff(call):
            coordinator = Coordinator(self.journal, "sample/export", approvals.get,
                                      Writes(call, self.memory))
            return coordinator.commit("team", ISSUE, record)

        self.last_handoff = handoff
        after = memory.postflight(handoff, lambda attempt_id: attempt_id in approvals)
        finished = checks == "pass" and after.continue_task and self.leases.complete(attempt.attempt_id)
        return dict(task=issue, preflight=show(before), checks=checks, postflight=show(after),
                    completed=finished)


def show(report):
    row = "%s/%s calls=%d" % (report.state.value, report.reason, report.calls)
    return row + (" reconcile" if report.reconcile else "")


def offline():
    raise Unavailable("connection_failed", "open")


def revoked():
    raise AuthenticationError("credential_refused", "open")


def outage(factory):
    factory.memory.fault = offline
    yield factory.task("during-outage")
    yield factory.task("still-down")
    yield factory.task("failing-build", build=lambda: "fail")
    factory.memory.fault = None
    factory.now += LIMITS.cooldown_seconds
    yield factory.task("after-recovery")


def credentials(factory):
    factory.memory.fault = revoked
    yield factory.task("revoked")
    factory.now += 3600
    yield factory.task("still-revoked")
    factory.memory.fault = None
    factory.supervisor.credentials_replaced()
    yield factory.task("new-credential")


def writes(factory):
    yield factory.task("no-approval", approve=False)
    factory.memory.fail_after_append = True
    yield factory.task("lost-receipt")
    # Later an operator approves reconciliation. The coordinator reads before it writes.
    factory.memory.fault = None
    result = factory.last_handoff(Reconciliation())
    yield dict(reconciled=result, records=len(factory.memory.records))


def superseded(factory):
    rows = []

    def replaced():
        factory.leases.advance(LEASE_MINUTES)
        rows.append(factory.task("shared"))

    first = factory.task("shared", meanwhile=replaced)
    yield dict(first, attempt="original")
    yield dict(rows[0], attempt="replacement")


def stuck(factory):
    release = Event()
    factory.memory.fault = release.wait
    before = set(threads())
    for number in range(3):
        yield factory.task("stuck-%d" % number)
        factory.now += 3600
    for thread in set(threads()) - before:
        if thread.name == "memory-preflight":  # It has given up and is about to end.
            thread.join(1)
    yield dict(extra_threads=len(set(threads()) - before), requests=factory.memory.requests)
    release.set()
    while set(threads()) - before:  # They still use the temporary directory.
        sleep(0.001)


def main():
    quick = Limits(preflight_seconds=0.25, postflight_seconds=0.25, backoff_seconds=0.001)
    for scenario in (outage, credentials, writes, superseded, stuck):
        with TemporaryDirectory() as root:
            factory = Factory(Path(root), quick if scenario is stuck else LIMITS)
            for row in scenario(factory):
                print(json.dumps(dict(scenario=scenario.__name__, **row)))


if __name__ == "__main__":
    main()
