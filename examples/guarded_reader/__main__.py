"""Launch isolated synthetic readers on loopback. No external endpoint option."""
import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

from integrations.exograph.client.fixture_server import failure
from integrations.exograph.client.model import Observation
from integrations.exograph.client.smoke import check
from integrations.exograph.reader_authority.test_reader_authority import FixtureAudit
from integrations.exograph.worker_read import recheck
from integrations.exograph.worker_read.recheck import JOURNAL, NOTE, READER, TABLE, VAULT
from integrations.exograph.worker_read.snapshot import note_path
from integrations.exograph.worker_write.service import LocalTeam, Relay, TeamMemory, TeamService
from providers.memory.settings import MemoryConfig, Secret

from . import INDEX, trial


PLAIN = note_path(INDEX.repository)
RECORD = f"- factory-v1 7 calibration r2 {TABLE} compact-64 2"
POLICY = dict(organisation="smoke", chain=[READER], required_reads=[VAULT], allowed_writes=[])


class ScopedMemory(TeamMemory):
    """Enforce the fixture reader's grant and match the stored checksum on read."""
    writable = False
    delegated = False

    def tool_status(self, worker, given):
        body = super().tool_status(worker, given)
        if worker == READER:
            if not self.writable:
                body["server"]["write_vaults"] = []
            if self.delegated:
                body["server"]["chain"] = ["person:sample", READER]
        return body

    def tool_note_append(self, worker, given):
        if worker == READER and not self.writable:
            return failure("refused")
        return super().tool_note_append(worker, given)

    def tool_read(self, worker, given):
        if given.get("vault") != VAULT:
            return failure("refused")
        body = super().tool_read(worker, given)
        if "text" in body:
            # TeamMemory's checksum excludes its extra wire newline.
            body["text"] = body["text"].removesuffix("\n")
        return body


class Observe(Relay):
    """Count reader calls on the wire to either server without retaining headers."""
    def __init__(self, server):
        super().__init__(server.url)
        self.calls = []
        self.valid = True
        self.reader = server.tokens[READER]

    def answer(self, handler, body):
        if handler.headers.get("Authorization") != "Bearer " + self.reader:
            self.valid = False
        if body:
            message = json.loads(body)
            if message["method"] == "tools/call":
                params = message["params"]
                name, args = params["name"], params["arguments"]
                if name == "status" and args == {}:
                    self.calls.append("status")
                elif name == "read" and args in [dict(note=n, vault=VAULT) for n in (PLAIN, JOURNAL, NOTE)]:
                    self.calls.append("read")
                else:
                    self.valid = False
        super().answer(handler, body)


def exercise(server, name, audit=FixtureAudit):
    # A separate writer seeds only synthetic data. No writer credential crosses
    # into the reader path. The portable team server cannot meet the policy.
    first = recheck.save(server)
    marker = recheck.append(server, JOURNAL, [
        Observation("observation", recheck.MARKER, "stated", unsourced="Synthetic calibration")
    ], title="Pool corrections")
    evidence = recheck.Evidence(first, marker, recheck.reviewed(first, 2))
    if name != "portable":
        memory = server.memory
        memory.notes[PLAIN] = [RECORD]
        memory.writable = name == "excess"

    def change():
        if name == "delegated":
            memory.delegated = True
        elif name == "revoked":
            del server.tokens[READER]
        elif name == "empty":
            memory.notes[PLAIN] = ["- factory-v1 9 unrelated r2 other.csv compact-64 2"]
        elif name == "missing":
            del memory.notes[PLAIN]
        elif name == "portable":
            recheck.revoke(server)

    with tempfile.TemporaryDirectory() as folder, Observe(server) as relay:
        policy = Path(folder) / "policy.json"
        policy.write_text(json.dumps(POLICY), encoding="utf-8")
        config = MemoryConfig("retrieval_only", relay.url, VAULT, READER,
                              "secret://sample/reader", allow_loopback_fixture=True)
        # Retain the original credential for the refusal probe after revocation.
        secret = Secret(server.tokens[READER], time.time() + 300)
        try:
            row = trial(config, secret, evidence, change, endpoint=relay.url, policy=policy, audit=audit)
            check(relay.valid)
            return dict(row, status=relay.calls.count("status"), reads=relay.calls.count("read"))
        finally:
            secret.clear()


CASES = {
    "scoped": ("ok", "ok"),
    "excess": ("policy_mismatch", "policy_mismatch"),
    "delegated": ("ok", "policy_mismatch"),
    "revoked": ("ok", "denied"),
    "empty": ("ok", "no_hits"),
    "missing": ("ok", "indeterminate"),
    "portable": ("policy_mismatch", "denied"),
}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--exograph", type=Path, help="also test a trusted portable team server")
    args = parser.parse_args(argv)
    rows = {}
    try:
        for name, reasons in CASES.items():
            if name == "portable":
                if args.exograph is None:
                    continue
                service = LocalTeam(str(args.exograph.resolve(strict=True)))
            else:
                service = TeamService()
                service.memory = ScopedMemory()
            with service as server:
                try:
                    row = exercise(server, name)
                    check((row["initial_reason"], row["final_reason"]) == reasons)
                    rows[name] = row
                finally:
                    server.tokens.clear()
    except Exception:
        print(json.dumps(dict(state="unverified")))
        return 1
    print(json.dumps(rows, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
