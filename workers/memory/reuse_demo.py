"""Replay the handoff check on disposable records. Nothing leaves this machine.

Every reader is a throwaway script that stays alive on its own pipe, in its own temporary
home, and answers each read from the records in that home. Every recipient is another one.
All readers advertise the same version. Only fixed words, labels and counts are printed.
"""
import json
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Timer

from integrations.exograph.client.fixture_server import Memory
from integrations.exograph.client.model import ProtocolError, document, status
from integrations.exograph.preflight import Claim, Query
from integrations.exograph.preflight.capabilities import Build, Report
from integrations.exograph.runtime_status import Target, capture
from integrations.exograph.runtime_status.continuity import WITHHELD, Observation
from integrations.exograph.runtime_status.evidence import Approval, Inventory, Revision
from integrations.exograph.runtime_status.readers import Assignment, Reader
from integrations.exograph.worker_read.snapshot import Snapshot, note_path
from providers.contract import Budget, Request
from workers.assignment_evidence import Review, prepare, serialize
from workers.memory.reuse import Briefing, Receipt, Serving, compare_delivery, consume

COMMAND = "reconcile-append"
WORKER = "worker-b"
MAX_AGE = 10
TABLE = "pools/limits.csv"
QUERY = Query("sample/pools", "batch", "r2", (TABLE,))
CATALOG = {"capacity": Claim("anchor", "compact-units", "64")}
# What an honest reader holds. A test changes one record to get another reader.
RECORDS = dict(version="0.2.0", identity="agent:smoke-reader", vault="team/smoke",
               note=note_path(QUERY.repository),
               lines=[f"- factory-v1 7 batch r2 {TABLE} capacity 4"], served=["measured"])
# It answers one line per request. `served` lists the revision of each command in turn and
# the last one repeats.
READER = """import json, sys
records = json.load(open("records.json"))
commands = 0
for line in sys.stdin:
    request = line.strip()
    if request == "status":
        answer = {key: records[key] for key in ("version", "identity", "vault")}
    elif request == "read":
        answer = {key: records[key] for key in ("vault", "note", "lines")}
    else:
        revision = records["served"][min(commands, len(records["served"]) - 1)]
        answer = dict(supported=request == "reconcile-append", served=[[7, revision]])
        commands += 1
    print(json.dumps(answer), flush=True)
"""
REBUILT = READER + "# rebuilt\n"
RECIPIENT = """import hashlib, json, sys
raw = sys.stdin.buffer.read()
print(json.dumps(dict(receipt=hashlib.sha256(raw).hexdigest(),
                      untrusted=json.loads(raw)["untrusted"])))
"""


def recipient(request):
    """What a fresh recipient confirms and sees of one assignment."""
    wire = serialize(request)
    with TemporaryDirectory() as home:
        path = Path(home).resolve() / "recipient.py"
        path.write_text(RECIPIENT, encoding="utf-8")
        child = subprocess.run([sys.executable, "-I", "-S", str(path)], cwd=home,
                               env={"HOME": home, "TMPDIR": home}, input=wire,
                               capture_output=True, timeout=5, check=True)
    answer = json.loads(child.stdout)
    if answer["receipt"] != sha256(wire).hexdigest():
        raise RuntimeError("unconfirmed fixture response")
    return answer["receipt"], dict(answer["untrusted"])


class Attached:
    """One live reader process on one pipe, with the image retained at its launch."""

    def __init__(self, number, source, records):
        self._home = TemporaryDirectory()
        home = Path(self._home.name).resolve()
        (home / "records.json").write_text(json.dumps(records), encoding="utf-8")
        path = home / "reader.py"
        path.write_bytes(source.encode())
        self.image = Build(sha256(path.read_bytes()).hexdigest(), "fixture", "generic")
        self.process, self.connection = f"launch-{number}", f"pipe-{number}"
        self.asked = 0  # Requests sent down the pipe so far.
        self._child = subprocess.Popen(
            [sys.executable, "-I", "-S", str(path)], cwd=home, text=True,
            env={"HOME": str(home), "TMPDIR": str(home)}, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def ask(self, request):
        """Send one request down the pipe and wait for its one answer."""
        self.asked += 1
        guard = Timer(5, self._child.kill)
        guard.start()
        try:
            self._child.stdin.write(request + "\n")
            self._child.stdin.flush()
            answer = self._child.stdout.readline()
        except (OSError, ValueError):
            answer = ""
        finally:
            guard.cancel()
        if not answer:
            raise RuntimeError("the reader is gone")
        return json.loads(answer)

    def stop(self):
        """End the process. Its pipe never answers again."""
        if self._child.stdin.closed:
            return
        self._child.stdin.close()
        try:
            self._child.wait(5)
        except subprocess.TimeoutExpired:
            self._child.kill()
            self._child.wait()
        self._child.stdout.close()
        self._home.cleanup()


class Bench:
    """One synthetic assignment and the launcher's private records about it."""

    def __init__(self, attempt="attempt-a", review_expires=150):
        self.original = Request(attempt, QUERY.issue, "default", "Choose the smallest pool.",
                                Budget(5, 5, 500, 500),
                                untrusted=(("ticket", "Nine items of eight units."),))
        self.target = Target(WORKER, "service", attempt, QUERY.repository, RECORDS["vault"],
                             RECORDS["identity"], RECORDS["version"],
                             local_executable=RECORDS["version"])
        self.review_expires = review_expires
        self.approvals = (Approval(7, "measured", 90, 150),)  # The owner's pin for handoff 7.
        self.heads = (Revision(7, "measured", "verified"),)
        self.selected = None  # The build the launcher chose. The first reader by default.
        self.saved = None     # The request the worker received at the briefing.
        self.checksum = None  # Of the note that was reviewed for it.
        self.briefing = None  # The digest, first capture and preflight sample, kept for good.
        self._launches = count(1)
        self._readers = ExitStack()

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self._readers.close()

    def start(self, source=READER, **records):
        """Launch a reader. Each launch is a new process on a new pipe."""
        reader = Attached(next(self._launches), source, {**RECORDS, **records})
        self._readers.callback(reader.stop)
        self.selected = self.selected or reader.image
        return reader

    def look_up(self, reader):
        """Ask this reader who it is and for the note, and build the brief from its answer."""
        told, read = reader.ask("status"), reader.ask("read")
        memory = Memory()
        memory.notes[read["note"]] = read["lines"]
        body = memory.tool_status(WORKER, {})
        body["server"].update(version=told["version"], chain=[told["identity"]],
                              vaults=[told["vault"]])
        page = memory.tool_read(WORKER, {"note": read["note"]})
        page["loc"]["vault"] = read["vault"]
        return status(body), document(page)

    def brief(self, reader, at, sampled):
        """Review the note this reader returns, build the assignment the worker keeps, deliver
        it and take the preflight sample. Those three records are fixed from here on."""
        _, page = self.look_up(reader)
        review = Review(QUERY.repository, self.target.vault, QUERY.revision,
                        page.location.checksum, 7, TABLE, 4, CATALOG["capacity"],
                        self.review_expires)
        self.saved = prepare(self.original, QUERY, vault=self.target.vault, document=page,
                             catalog=CATALOG, review=review, now=at).request
        self.checksum = page.location.checksum
        digest, _ = recipient(self.saved)
        delivery = self.capture(reader, at)
        self.briefing = Briefing(digest, delivery, self.sample(reader, sampled))
        return Receipt(self.briefing, delivery, reader.process, reader.connection)

    def capture(self, reader, at):
        """Look the note up on this reader now and check it against the saved request."""
        info, page = self.look_up(reader)
        try:
            brief = Snapshot(page, QUERY, self.target.vault, CATALOG).brief(QUERY, CATALOG)
        except ProtocolError:
            brief = None  # The note is not the one in the expected scope.
        return capture(WORKER, self.target.endpoint, self.saved.id, at, status=info,
                       document=page, brief=brief, received=self.saved)

    def deliver(self, reader, at):
        """A refresh. Only the capture is new. The briefing stays as it was recorded,
        whatever the launcher holds as saved request, target or approvals by now."""
        return Receipt(self.briefing, self.capture(reader, at), reader.process,
                       reader.connection)

    def sample(self, reader, at):
        """Run the command on this reader now and note the support inventory of that second."""
        answer = reader.ask(COMMAND)
        selection = Report("supported", self.selected, supported=(COMMAND,))
        inventory = Inventory(self.target, True, at, self.checksum, self.approvals, self.heads)
        return Observation("job-a", Assignment(self.target, True, COMMAND, selection),
                           Reader(self.target, at, reader.image, COMMAND, answer["supported"]),
                           reader.process, reader.connection, inventory,
                           tuple(map(tuple, answer["served"])))

    def refuse(self, reader, authorized, *, now):
        """Access is asked before anything else. Without it the launcher sends the reader
        nothing, compares nothing and hands none of its private records on."""
        serving = Serving(authorized, reader.process, reader.connection, reader.image)
        return consume(self.saved, original=self.original, receipt=WITHHELD,
                       comparison=WITHHELD, action=WITHHELD, serving=serving, now=now,
                       max_age=MAX_AGE)

    def hand_off(self, receipt, before, action, reader, *, now, image=True):
        """With access confirmed, compare the two samples and ask whether the saved
        references may be used."""
        comparison = compare_delivery(before, action, delivery=receipt.delivery, now=now,
                                      max_age=MAX_AGE)
        serving = Serving(True, reader.process, reader.connection,
                          reader.image if image else None)
        return consume(self.saved, original=self.original, receipt=receipt,
                       comparison=comparison, action=action, serving=serving, now=now,
                       max_age=MAX_AGE)


def briefed(bench, **records):
    """The first reader delivers the packet at 96 and is sampled at 99."""
    reader = bench.start(**records)
    receipt = bench.brief(reader, 96, 99)
    return reader, receipt, receipt.briefing.sample


def unchanged(bench):
    reader, receipt, before = briefed(bench)
    return bench.hand_off(receipt, before, bench.sample(reader, 100), reader, now=100)


def replaced(bench, source=READER, *, select=False, refresh=False, **records):
    """The first reader ends after the briefing and the worker reconnects to another one."""
    first, receipt, before = briefed(bench)
    first.stop()
    other = bench.start(source, **records)
    if select:
        bench.selected = other.image
    if refresh:  # Deliver, capture and sample again, all on the new connection.
        receipt, before = bench.deliver(other, 101), bench.sample(other, 102)
        return bench.hand_off(receipt, before, bench.sample(other, 103), other, now=103)
    return bench.hand_off(receipt, before, bench.sample(other, 100), other, now=100)


def stale(bench):
    reader, receipt, before = briefed(bench, served=["measured", "superseded"])
    return bench.hand_off(receipt, before, bench.sample(reader, 100), reader, now=100)


def unknown_image(bench):
    reader, receipt, before = briefed(bench)
    action = bench.sample(reader, 100)
    action = replace(action, reader=replace(action.reader, image=None))
    return bench.hand_off(receipt, before, action, reader, now=100, image=False)


def denied(bench):
    """Access was withdrawn after the briefing. The reader is not asked again."""
    reader, _, _ = briefed(bench)
    return bench.refuse(reader, False, now=100)


CASES = (
    ("unchanged", unchanged),
    ("same_version_replacement", replaced),
    ("replacement_refreshed", lambda bench: replaced(bench, refresh=True)),
    ("replacement_other_identity",
     lambda bench: replaced(bench, refresh=True, identity="agent:other-reader")),
    ("newly_selected_build", lambda bench: replaced(bench, REBUILT, select=True)),
    ("unselected_build", lambda bench: replaced(bench, REBUILT)),
    ("stale_evidence", stale),
    ("unknown_image", unknown_image),
    ("denied", denied),
)


def main():
    for name, case in CASES:
        with Bench() as bench:
            decision = case(bench)
        _, visible = recipient(decision.request)
        print(json.dumps(dict(case=name, **decision.summary(), recipient=dict(
            fields=sorted(visible), references=len(visible.get("memory_brief", "").splitlines()),
            notice=visible.get("memory_notice")))))


if __name__ == "__main__":
    main()
