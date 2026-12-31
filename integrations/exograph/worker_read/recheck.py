"""Recheck a delivered pool decision before acting on a disposable server."""
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from threading import Timer
from typing import Optional

from integrations.exograph.client.model import (
    AppendReceipt, Location, Observation, ProtocolError, Superseded)
from integrations.exograph.client.smoke import check
from integrations.exograph.worker_write.service import Relay
from providers.contract import Request
from providers.memory.access import ISSUED
from providers.memory.settings import MemoryConfig, Secret
from workers.assignment_evidence import MAX_NOTE_CHARS, Review, prepare
from workers.assignment_evidence.demo import assignment
from workers.memory import Limits, State, Supervisor

from . import _authorized
from .delivery import (
    ATTRIBUTION, CATALOG, NOTE, QUERY, READER, TABLE, TITLE, VAULT, Readback,
    append, reviewed, revoke, run, save)

JOURNAL = "factory/sample/pools/corrections.md"
MARKER = "Calibration log opened"
ABSTAIN = dict(pool="abstain", limit=None, citation=None)


@dataclass(frozen=True, repr=False)
class Evidence:
    """Trusted writer receipts and the independent review, held by the adapter."""
    first: AppendReceipt
    marker: AppendReceipt
    review: Review
    correction: Optional[AppendReceipt] = None


@dataclass(frozen=True, repr=False)
class Selection:
    state: str
    reason: str
    request: Optional[Request] = None
    original_checksum: Optional[str] = None


def require(condition):
    if not condition:
        raise ProtocolError("bad_answer")


def read_note(client, call, path, receipt):
    with call.io():
        doc = client.read(note=path, vault=VAULT, cancel=call.cancellation)
    require(receipt.note == path and receipt.vault == VAULT and not receipt.unresolved
            and all(line.line > 0 and line.line_id for line in receipt.lines)
            and doc.location == Location(note=path, vault=VAULT, checksum=receipt.checksum)
            and not doc.cut and not doc.truncated and doc.next_lines is None
            and len(doc.text) <= MAX_NOTE_CHARS
            and "sha256:" + hashlib.sha256(doc.text.encode()).hexdigest() == receipt.checksum)
    return doc


def select(client, call, evidence):
    """Read both allowlisted notes. Never follow a service-supplied path."""
    first, marker, correction = evidence.first, evidence.marker, evidence.correction
    journal = read_note(client, call, JOURNAL, correction or marker)
    source = read_note(client, call, NOTE, first)
    require(not journal.superseded and marker.note == JOURNAL and marker.vault == VAULT
            and len(first.lines) == len(marker.lines) == 1)
    lines = journal.text.split("\n")
    start = marker.lines[0].line
    require(0 < start <= len(lines) and re.fullmatch(
        re.escape("- [observation] " + MARKER) + ATTRIBUTION, lines[start - 1]))
    # A change in the log and a change in the original's supersession
    # metadata must agree, even when both original checksums still match.
    if not source.superseded:
        require(correction is None and "factory-v1" not in journal.text
                and "[supersedes]" not in journal.text)
        selected, receipt = source, first
    else:
        require(correction is not None and len(correction.lines) == 2)
        measurement, link = correction.lines
        require(link.line == measurement.line + 1 and start < measurement.line < len(lines))
        target = f"- [supersedes] [[{TITLE}#^{first.lines[0].line_id}]] corrected"
        require(re.fullmatch(re.escape(target) + ATTRIBUTION, lines[link.line - 1]))
        location = replace(journal.location, line_id=link.line_id, lines=(link.line, link.line))
        require(source.superseded == (Superseded(first.lines[0].line, (location,)),))
        # Only after checking the physical note, project its reviewed
        # observation into the local single-note assignment contract.
        selected = replace(journal, location=replace(journal.location, note=NOTE))
        receipt = correction
    projection = Readback(receipt, None)
    projection.project(None, selected)
    return projection.document, source.location.checksum


def lookup(original, evidence, config, broker, supervisor):
    """One bounded action-time lookup. No previous brief is a fallback."""
    prepared = checksum = None

    def fetch(call):
        nonlocal prepared, checksum
        if config.mode != "retrieval_only" or config.identity != READER or config.vault != VAULT:
            raise PermissionError
        with _authorized(call, config, broker) as (client, _):
            document, checksum = select(client, call, evidence)
        prepared = prepare(original, QUERY, vault=VAULT, document=document, catalog=CATALOG,
                           review=evidence.review, now=int(time.time()))
        return prepared.brief

    session = supervisor.session(original.id, lambda _: True)
    report = session.preflight(fetch)
    if report.state != State.READY:
        state = "review" if report.reason in ("protocol", "partial", "stale") else "unavailable"
        return Selection(state, report.reason)
    if report.reason == "no_hits":
        return Selection("no_hits", "no_hits")
    if (prepared.request is original or evidence.review.expires_at <= time.time()
            or ISSUED.found_in(report.text)):
        return Selection("review", "inconsistent")
    return Selection("ready", "ok", prepared.request, checksum)


def send(child, message):
    wire = json.dumps(message, default=sorted).encode("ascii") + b"\n"
    check(len(wire) <= 8192)
    child.stdin.write(wire)
    child.stdin.flush()
    return hashlib.sha256(wire).hexdigest()


def expected(review):
    limit = int(review.claim.value)
    return dict(pool="compact" if 9 * 8 <= limit else "large", limit=limit,
                citation=[QUERY.repository, QUERY.revision, f"handoff:{review.record_id}",
                          f"{TABLE}:{review.line}"])


def trial(name, config, broker, evidence, after_delivery):
    """Keep the same receiver alive across the simulated build and its check."""
    original = assignment(name, 9, "abstain")
    supervisor = Supervisor(Limits(preflight_seconds=3, preflight_tries=1))
    initial = lookup(original, evidence, config, broker, supervisor)
    check(initial.state == "ready")
    script = Path(__file__).with_name("before_action.py").resolve()
    with tempfile.TemporaryDirectory() as home, subprocess.Popen(
            [sys.executable, "-I", "-S", str(script)], cwd=home, env={"HOME": home},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        watchdog = Timer(20, child.kill)
        watchdog.start()
        try:
            receipt = send(child, asdict(initial.request))
            assigned = json.loads(child.stdout.readline(8192))
            check(assigned == dict(receipt=receipt, assigned=expected(evidence.review)))
            current = after_delivery(evidence)
            send(child, "built")
            request = json.loads(child.stdout.readline(8192))
            check(request == dict(recheck=receipt, unchecked=assigned["assigned"]))
            final = lookup(original, current, config, broker, supervisor)
            reply = dict(recheck=receipt, state=final.state, reason=final.reason)
            if final.request:
                fields = dict(final.request.untrusted)
                reply.update(memory_brief=fields["memory_brief"], memory_review=fields["memory_review"])
            digest = send(child, reply)
            result = json.loads(child.stdout.readline(8192))
            check(child.wait(timeout=5) == 0 and result == dict(
                receipt=digest, units=72, answer=expected(current.review) if final.request else ABSTAIN))
        finally:
            watchdog.cancel()
            if child.poll() is None:
                child.kill()
    return dict(assigned=assigned["assigned"], unchecked=request["unchecked"],
                rechecked=result["answer"], units=result["units"], state=final.state, reason=final.reason,
                same_checksum=(initial.original_checksum == final.original_checksum)
                if final.request else None)


def exercise(server, revoke_reader=revoke):
    first = save(server)
    marker = append(server, JOURNAL, [Observation("observation", MARKER, "stated",
                                                unsourced="Synthetic calibration")],
                    title="Pool corrections")
    initial = Evidence(first, marker, reviewed(first, 2))
    secret = Secret(server.tokens[READER], time.time() + 300)
    config = MemoryConfig(mode="retrieval_only", endpoint=server.url, vault=VAULT,
                          identity=READER, secret_ref="secret://sample/reader",
                          allow_loopback_fixture=True)

    def broker(reference):
        return secret if reference == config.secret_ref else None

    def correct(old):
        nonlocal corrected
        receipt = save(server, old.first, destination=old.marker)
        corrected = replace(old, correction=receipt, review=reviewed(receipt, 3))
        return corrected

    def deny(old):
        revoke_reader(server)
        return old

    try:
        corrected = None
        rows = {}
        rows["quiet"] = trial("quiet", config, broker, initial, lambda old: old)
        with Relay(server.url) as relay:
            def lose(old):
                relay.down = True
                return old

            rows["offline"] = trial("offline", replace(config, endpoint=relay.url), broker,
                                    initial, lose)
        rows["changed"] = trial("changed", config, broker, initial, correct)
        rows["denied"] = trial("denied", config, broker, corrected, deny)
        for name, reason in (("quiet", "ok"), ("changed", "ok"), ("offline", "unavailable"),
                             ("denied", "credentials")):
            check(rows[name]["reason"] == reason)
        check(rows["quiet"]["assigned"] == rows["quiet"]["rechecked"]
              and rows["changed"]["same_checksum"]
              and rows["changed"]["unchecked"]["pool"] == "large"
              and rows["changed"]["rechecked"]["pool"] == "compact")
        return rows
    finally:
        secret.clear()


if __name__ == "__main__":
    sys.exit(run(None, __doc__, exercise))
