"""Replay the handoff check on disposable records. Nothing leaves this machine.

Every reader and recipient is a throwaway script in its own temporary home. All readers
advertise the same version. Only fixed words, labels and counts are printed.
"""
import json
import subprocess
import sys
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory

from integrations.exograph.client.fixture_server import VAULT, WORKERS, Memory
from integrations.exograph.client.model import document, status
from integrations.exograph.preflight import Claim, Query
from integrations.exograph.preflight.capabilities import Build, Report
from integrations.exograph.runtime_status import Target, capture
from integrations.exograph.runtime_status.continuity import Observation, compare_use
from integrations.exograph.runtime_status.evidence import Approval, Inventory, Revision
from integrations.exograph.runtime_status.readers import Assignment, Reader
from integrations.exograph.worker_read.snapshot import Snapshot, note_path
from providers.contract import Budget, Request
from workers.assignment_evidence import serialize
from workers.memory.reuse import Receipt, Serving, consume

COMMAND = "reconcile-append"
WORKER = "worker-b"
MAX_AGE = 10
# With --drift, every answer after the first serves the revision that was replaced.
READER = """import json, sys
for number, line in enumerate(sys.stdin):
    revision = "prior" if number and "--drift" in sys.argv else "corrected"
    print(json.dumps(["0.2.0", line.strip() == "reconcile-append", 8, revision]))
"""
REBUILT = READER + "# rebuilt\n"
RECIPIENT = """import hashlib, json, sys
raw = sys.stdin.buffer.read()
print(json.dumps(dict(receipt=hashlib.sha256(raw).hexdigest(),
                      untrusted=json.loads(raw)["untrusted"])))
"""


def _run(source, data, *flags):
    """Run one throwaway script and return the hash of the bytes that ran with its output."""
    with TemporaryDirectory() as home:
        path = Path(home).resolve() / "script.py"
        path.write_bytes(source.encode())
        digest = sha256(path.read_bytes()).hexdigest()
        child = subprocess.run([sys.executable, "-I", "-S", str(path), *flags], cwd=home,
                               env={"HOME": home, "TMPDIR": home}, input=data,
                               capture_output=True, timeout=5, check=True)
        return digest, child.stdout


def recipient(request):
    """What a fresh recipient confirms and sees of one assignment."""
    wire = serialize(request)
    answer = json.loads(_run(RECIPIENT, wire)[1])
    if answer["receipt"] != sha256(wire).hexdigest():
        raise RuntimeError("unconfirmed fixture response")
    return answer["receipt"], dict(answer["untrusted"])


@dataclass(frozen=True, repr=False)
class Attached:
    """One reader process on one pipe, with the image retained at its launch."""

    process: str
    connection: str
    image: Build
    answers: tuple


class Bench:
    """One synthetic assignment and the launcher's private records about it."""

    def __init__(self, attempt="attempt-a"):
        memory = Memory()
        query = Query("sample/export", "B", "r2", ("result.txt",))
        note = note_path(query.repository)
        memory.notes[note] = ["- factory-v1 7 B r2 result.txt csv",
                              "- factory-v1 8 B r2 result.txt json"]
        catalog = {"csv": Claim("decision", "format", "CSV"),
                   "json": Claim("decision", "format", "JSON Lines")}
        body = memory.tool_read(WORKER, {"note": note})
        body["superseded"] = [{"line": 1, "by": [memory.location(note, 2)]}]
        self.status = status(memory.tool_status(WORKER, {}))
        self.document = document(body)
        self.brief = Snapshot(self.document, query, VAULT, catalog).brief(query, catalog)
        self.saved = Request(attempt, query.issue, "default", "Check the format.",
                             Budget(5, 5, 500, 500),
                             untrusted=(("ticket", "Export B as agreed."),
                                        ("memory_brief", self.brief.text)))
        self.target = Target(WORKER, "service", attempt, query.repository, VAULT,
                             WORKERS[WORKER], "0.2.0", local_executable="0.2.0")
        self.approvals = (Approval(8, "corrected", 90, 150),)
        self.heads = (Revision(8, "corrected", "verified"),)
        self.selected = None  # The build the launcher chose. The first reader by default.
        self._launches = count(1)

    def start(self, source=READER, *flags, samples=2):
        """Launch a reader. Each launch is a new process on a new pipe."""
        digest, output = _run(source, (COMMAND + "\n").encode() * samples, *flags)
        number = next(self._launches)
        reader = Attached(f"launch-{number}", f"pipe-{number}",
                          Build(digest, "fixture", "generic"),
                          tuple(json.loads(line) for line in output.splitlines()))
        self.selected = self.selected or reader.image
        return reader

    def deliver(self, reader, at):
        """Confirm the saved assignment at a recipient and capture the lookup on this reader."""
        digest, _ = recipient(self.saved)
        info = replace(self.status, version=reader.answers[0][0])
        delivery = capture(WORKER, self.target.endpoint, self.saved.id, at, status=info,
                           document=self.document, brief=self.brief, received=self.saved)
        return Receipt(digest, delivery, reader.process, reader.connection)

    def sample(self, reader, number, at):
        """Observe one answer of this reader, with the support inventory of the same second."""
        _, supported, record, revision = reader.answers[number]
        selection = Report("supported", self.selected, supported=(COMMAND,))
        inventory = Inventory(self.target, True, at, self.document.location.checksum,
                              self.approvals, self.heads)
        return Observation("job-a", Assignment(self.target, True, COMMAND, selection),
                           Reader(self.target, at, reader.image, COMMAND, supported),
                           reader.process, reader.connection, inventory, ((record, revision),))

    def hand_off(self, receipt, before, action, reader, *, now, authorized=True, image=True):
        """Compare the two samples and ask whether the saved references may be used."""
        comparison = compare_use(before, action, receipt=receipt.delivery, now=now,
                                 max_age=MAX_AGE)
        serving = Serving(authorized, reader.process, reader.connection,
                          reader.image if image else None)
        return consume(self.saved, receipt=receipt, comparison=comparison, action=action,
                       serving=serving, now=now, max_age=MAX_AGE)


def briefed(*flags):
    """A bench whose first reader delivered the packet at 96 and was sampled at 99."""
    bench = Bench()
    reader = bench.start(READER, *flags)
    return bench, reader, bench.deliver(reader, 96), bench.sample(reader, 0, 99)


def unchanged():
    bench, reader, receipt, before = briefed()
    return bench.hand_off(receipt, before, bench.sample(reader, 1, 100), reader, now=100)


def replaced(source=READER, *, select=False, refresh=False):
    """The worker reconnects to a new process of the same version after the briefing."""
    bench, _, receipt, before = briefed()
    other = bench.start(source)
    if select:
        bench.selected = other.image
    if refresh:  # Deliver, capture and sample again, all on the new connection.
        receipt, before = bench.deliver(other, 101), bench.sample(other, 0, 102)
        return bench.hand_off(receipt, before, bench.sample(other, 1, 103), other, now=103)
    return bench.hand_off(receipt, before, bench.sample(other, 0, 100), other, now=100)


def stale():
    bench, reader, receipt, before = briefed("--drift")
    return bench.hand_off(receipt, before, bench.sample(reader, 1, 100), reader, now=100)


def unknown_image():
    bench, reader, receipt, before = briefed()
    action = bench.sample(reader, 1, 100)
    action = replace(action, reader=replace(action.reader, image=None))
    return bench.hand_off(receipt, before, action, reader, now=100, image=False)


def denied():
    bench, reader, receipt, before = briefed()
    return bench.hand_off(receipt, before, bench.sample(reader, 1, 100), reader, now=100,
                          authorized=False)


CASES = (
    ("unchanged", unchanged),
    ("same_version_replacement", replaced),
    ("replacement_refreshed", lambda: replaced(refresh=True)),
    ("newly_selected_build", lambda: replaced(REBUILT, select=True)),
    ("unselected_build", lambda: replaced(REBUILT)),
    ("stale_evidence", stale),
    ("unknown_image", unknown_image),
    ("denied", denied),
)


def main():
    for name, case in CASES:
        decision = case()
        _, visible = recipient(decision.request)
        print(json.dumps(dict(case=name, **decision.summary(), recipient=dict(
            fields=sorted(visible), references=len(visible.get("memory_brief", "").splitlines()),
            notice=visible.get("memory_notice")))))


if __name__ == "__main__":
    main()
