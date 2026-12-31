"""Check a disposable MCP handoff to the scripted assignment receiver."""
import argparse
import csv
import json
import re
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.client.model import Observation, ProtocolError
from integrations.exograph.client.smoke import check
from integrations.exograph.preflight import Claim, Query
from integrations.exograph.runtime_status import capture
from integrations.exograph.worker_write.service import LocalTeam, VAULT, WRITERS
from providers.memory.settings import MemoryConfig, Secret
from workers.assignment_evidence import Review, prepare
from workers.assignment_evidence.demo import assignment, launch

from . import preflight
from .snapshot import note_path


WRITER, READER = WRITERS
TABLE = "integrations/exograph/worker_read/calibration.csv"
QUERY = Query("sample/pools", "batch", "r2", (TABLE,))
NOTE = note_path(QUERY.repository)
TITLE = "Pool measurements"
CATALOG = {f"compact-{n}": Claim("anchor", "compact-units", str(n)) for n in (64, 80)}
ATTRIBUTION = (
    r" #stated \(by:" + re.escape(WRITER.split(":")[1])
    + r"@[0-9a-f]{8} \d{4}-\d\d-\d\d\) \(unsourced - owner fiat, Synthetic calibration\)"
    r" \(\d{4}-\d\d-\d\d\)")
STAMP = re.compile(r"- \[observation\] (factory-v1 .+)" + ATTRIBUTION)


def append(server, note, observations, **options):
    """Check the fixture writer and retain the receipt outside the receiver."""
    config = ClientConfig(enabled=True, endpoint=server.url, allow_loopback_http=True)
    with HostedClient(config, lambda: server.tokens[WRITER]) as writer:
        info = writer.status()
        check(info.identity_trust == "credential" and info.chain == (WRITER,)
              and VAULT in info.write_vaults)
        receipt = writer.note_append(note, vault=VAULT, observations=observations, **options)
        check(receipt.note == note and receipt.vault == VAULT and not receipt.unresolved
              and len(receipt.lines) == len(observations) and all(r.line_id for r in receipt.lines))
        return receipt


def save(server, previous=None, *, destination=None):
    """Create the first measurement or atomically correct it and retire its exact line."""
    record, units, line = (7, 64, 2) if previous is None else (8, 80, 3)
    text = f"factory-v1 {record} calibration r2 {TABLE} compact-{units} {line}"
    observations = [Observation("observation", text, "stated", unsourced="Synthetic calibration")]
    if previous is None:
        return append(server, NOTE, observations, title=TITLE)
    target = f"[[{TITLE}#^{previous.lines[0].line_id}]]"
    observations.append(Observation("supersedes", target + " corrected", "stated",
                                    unsourced="Synthetic calibration"))
    destination = destination or previous
    return append(server, destination.note, observations, expected_checksum=destination.checksum)


def reviewed(receipt, line):
    """A synthetic operator review from the fixture table and independent write receipt."""
    with Path(__file__).with_name("calibration.csv").open(newline="", encoding="ascii") as stream:
        row = list(csv.DictReader(stream))[line - 2]
    return Review(QUERY.repository, VAULT, row["revision"], receipt.checksum, int(row["record"]),
                  TABLE, line, Claim("anchor", "compact-units", row["compact_units"]),
                  expires_at=int(time.time()) + 60)


class Readback:
    """Retain the same authorized snapshot for prepare. Never re-fetch at launch."""

    status = document = None

    def __init__(self, receipt, previous):
        self.receipt, self.previous = receipt, previous

    def project(self, status, document):
        lines = document.text.split("\n")
        records = set()
        for index, line in enumerate(lines):
            if "factory-v1" in line:
                match = STAMP.fullmatch(line)
                if not match:
                    raise ProtocolError("bad_answer")
                lines[index] = "- " + match[1]
                records.add(index + 1)
        expected = {r.lines[0].line for r in (self.previous, self.receipt) if r}
        if (not self.receipt or document.location.checksum != self.receipt.checksum
                or records != expected):
            raise ProtocolError("bad_answer")
        if self.previous:
            # Require the server's link to the correction, then let Snapshot
            # exclude the hidden record using the original line numbers.
            if not any(old.line == self.previous.lines[0].line
                       and any(by.note == NOTE and by.vault == VAULT
                               and by.line_id == self.receipt.lines[1].line_id for by in old.by)
                       for old in document.superseded):
                raise ProtocolError("bad_answer")
        self.status = status
        self.document = replace(document, text="\n".join(lines))
        return self.document.text


def receive(attempt, items, *, config=MemoryConfig(), broker=None, receipt=None, previous=None,
            review=None, drop=False, query=QUERY):
    original = assignment(attempt, items, "abstain")
    task = dict(repository=query.repository, revision=query.revision, issue=original.issue,
                paths=list(query.paths), attempt=attempt, provider="codex", model="scripted")
    readback = Readback(receipt, previous)
    result = preflight(task, config, catalog=CATALOG, broker=broker, project=readback.project)
    check(result.continue_task)
    now = int(time.time())
    ready = result.state == "ready" and result.coverage == "complete" and not result.warnings
    prepared = prepare(original, query, vault=config.vault, document=readback.document if ready else None,
                       catalog=CATALOG, review=review, now=now, enabled=config.mode != "disabled")
    offered = prepared.request is not original
    if offered:
        check(ready and prepared.brief.text == result.brief and result.reason == "ok")
    sent = original if drop else prepared.request
    answer = launch(sent)  # Raises on a missing or mismatched receipt.
    ingress = capture(READER, config.endpoint, attempt, now, status=readback.status,
                      document=readback.document, brief=prepared.brief, received=sent)
    check(ingress.delivered == (offered and not drop))
    if ingress.delivered:
        limit = int(review.claim.value)
        expected = "compact" if items * 8 <= limit else "large"
        reference = [QUERY.repository, QUERY.revision, f"handoff:{review.record_id}",
                     f"{TABLE}:{review.line}"]
        check(answer["citation"] == reference and type(answer["limit"]) is int
              and answer["limit"] == limit and answer["pool"] == expected)
    else:
        check(answer == dict(pool="abstain", limit=None, citation=None))
    return dict(lookup=result.reason, coverage=result.coverage, offered=offered,
                delivered=ingress.delivered, cited=answer["citation"] is not None, pool=answer["pool"])


def revoke(server):
    """Revoke by ID. Keep the original reader credential for the refusal probe."""
    def credential(command, *args):
        result = subprocess.run(
            [server.binary, "credential", command, "--root", str(Path(server.folder) / "root"), *args],
            cwd=server.folder, env={"HOME": server.folder}, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=10, check=True)
        return json.loads(result.stdout)

    [reader] = [row for row in credential("list") if row["chain"] == [READER]]
    credential("revoke", reader["id"])


def exercise(server, revoke_reader=revoke):
    config = MemoryConfig(mode="retrieval_only", endpoint=server.url, vault=VAULT,
                          identity=READER, secret_ref="secret://sample/reader",
                          allow_loopback_fixture=True)
    secret = Secret(server.tokens[READER], time.time() + 300)

    def broker(reference):
        return secret if reference == config.secret_ref else None

    rows = {}

    def trial(name, items, reason, pool="abstain", *, vault=VAULT, **options):
        control = receive(name + "-control", items)
        check(control["lookup"] == "disabled" and control["pool"] == "abstain")
        row = receive(name, items, config=replace(config, vault=vault), broker=broker, **options)
        coverage = "complete" if reason in ("ok", "no_hits") else "unknown"
        check(row["lookup"] == reason and row["pool"] == pool
              and row["coverage"] == coverage
              and row["offered"] == (reason == "ok")
              and row["delivered"] == (pool != "abstain"))
        rows[name] = dict(control=control["pool"], **row)

    try:
        trial("missing", 9, "not_found")
        first = save(server)
        initial = dict(receipt=first, review=reviewed(first, 2))
        trial("private", 9, "denied", vault=WRITER.replace(":", "/"), **initial)
        trial("unrelated", 9, "no_hits", query=replace(QUERY, paths=()), **initial)
        trial("boundary", 8, "ok", "compact", **initial)
        trial("batch", 9, "ok", "large", **initial)
        trial("dropped", 9, "ok", drop=True, **initial)
        second = save(server, first)
        corrected = dict(previous=first, receipt=second, review=reviewed(second, 3))
        trial("corrected", 9, "ok", "compact", **corrected)
        revoke_reader(server)
        trial("revoked", 9, "credentials", **corrected)
        return rows
    finally:
        secret.clear()


def run(argv, description, exercise):
    parser = argparse.ArgumentParser(description=description, allow_abbrev=False)
    parser.add_argument("--exograph", type=Path, metavar="PATH", help="trusted portable executable")
    options = parser.parse_args(argv)
    try:
        if options.exograph is None:
            report = dict(control=receive("control", 9))
        else:
            binary = options.exograph.resolve(strict=True)
            check(binary.is_file())
            with LocalTeam(str(binary)) as server:
                try:
                    report = exercise(server)
                finally:
                    server.tokens.clear()
    except Exception:
        # No subprocess diagnostics, launch data, local paths or service messages.
        print(json.dumps(dict(state="unverified")))
        return 1
    print(json.dumps(report))
    return 0


def main(argv=None):
    return run(argv, __doc__, exercise)


if __name__ == "__main__":
    sys.exit(main())
