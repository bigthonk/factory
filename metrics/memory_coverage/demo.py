"""Generate fictional launches and boundary receipts without a server."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from integrations.exograph.audit_export import record_delivery
from integrations.exograph.client.model import Document, Location, Status
from integrations.exograph.preflight import Brief, Status as Lookup
from integrations.exograph.runtime_status import Target, capture, report as snapshot
from integrations.exograph.worker_read.snapshot import note_path
from providers.contract import Budget, Request

from . import job, report


def runtime(attempt, at, lookup=Lookup.OK, *, version="1.2.0", age=0, received=True):
    target = Target("reader", "service", attempt, "sample/export", "notes", "reader", "1.2.0")
    status = Status(version, "reader", ("reader",), "credential", ("notes",), (), 0, 0, 0, 1, 1)
    document = Document(Location(note=note_path(target.repository), vault="notes", checksum="v1"),
                        "example", False, None, False, ())
    if lookup in (Lookup.TIMEOUT, Lookup.UNAVAILABLE):
        status = document = None  # No response, only the local preflight result.
    brief = Brief(lookup, "example" if lookup == Lookup.OK else "")
    request = Request(attempt, "A", "default", "Check format", Budget(1, 1, 10, 10),
                      untrusted=(("memory_brief", brief.text),))
    obs = capture(target.worker, target.endpoint, attempt, at - age, status=status,
                  document=document, brief=brief, received=request if received else None)
    return snapshot([target], [obs], now=at, max_age=60)["workers"][0]


def fixture(jobs, receipts):
    # Each row is one hour. Replays of the same job or receipt add no weight.
    hours = [
        ["credentials", "timeout", "unavailable", "disabled"],
        ["timeout", "unavailable", "missing"],
        ["older", "fresh", "empty"],
        ["cache", "cache", "cache"],
        ["fresh", "fresh", "fresh", "empty"],
    ]
    with open(jobs, "w", encoding="ascii") as stream:
        for hour, scenarios in enumerate(hours):
            for i, case in enumerate(scenarios):
                at = hour * 3600 + 120 + i * 60
                attempt = f"run-{at}"
                lookup = {"timeout": Lookup.TIMEOUT, "unavailable": Lookup.UNAVAILABLE,
                          "empty": Lookup.NO_HITS, "disabled": Lookup.DISABLED}.get(case, Lookup.OK)
                worker = None
                if case not in ("credentials", "missing"):
                    worker = runtime(attempt, at, lookup, version="1.1.0" if case == "older" else "1.2.0",
                                     age=90 if case == "cache" else 0)
                row = job(project="p0", client="c1", issue="A", attempt=attempt, at=at,
                          passed=True, enabled=case != "disabled", cached=case == "cache",
                          runtime=worker, failure="credentials" if case == "credentials" else None)
                stream.write(json.dumps(row) + "\n")
                if worker and worker["delivered"]:
                    record_delivery(receipts, project="p0", issue="A", attempt=attempt,
                                    minute=at // 60, evidence="format", writer="prior", delivered=True)


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        jobs, receipts = Path(folder) / "jobs.jsonl", Path(folder) / "delivery.jsonl"
        fixture(jobs, receipts)
        print(json.dumps(report(project="p0", jobs=jobs, receipts=receipts), indent=2))
