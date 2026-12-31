"""Launch isolated synthetic readers on loopback. No external endpoint option."""
import argparse
import json
import sys
import tempfile
import time
from dataclasses import replace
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

from . import INDEX, briefing, trial
from .profiling import Profile


PLAIN = note_path(INDEX.repository)
READS = {PLAIN: "index", JOURNAL: "journal", NOTE: "source"}
RECORD = f"- factory-v1 7 calibration r2 {TABLE} compact-64 2"
CORRECTED = f"- factory-v1 8 calibration r2 {TABLE} compact-80 3"
POLICY = dict(organisation="smoke", chain=[READER], required_reads=[VAULT], allowed_writes=[])


class ScopedMemory(TeamMemory):
    """Enforce the fixture reader's grant and match the stored checksum on read."""
    writable = False
    delegated = False
    delegate_on_read = False
    superseded = None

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
        if self.delegate_on_read and given["note"] == PLAIN:
            self.delegated = True
        if "text" in body:
            # TeamMemory's checksum excludes its extra wire newline.
            body["text"] = body["text"].removesuffix("\n")
            if given["note"] == NOTE and self.superseded:
                # TeamMemory doesn't index cross-note supersession links.
                body["superseded"] = [self.superseded]
        return body


class Observe(Relay):
    """Count reader calls on the wire to either server without retaining headers."""
    def __init__(self, server, profile=None):
        super().__init__(server.url)
        self.profile = profile
        self.drop = False
        self.calls = []
        self.valid = True
        self.reader = server.tokens[READER]

    def answer(self, handler, body):
        if handler.headers.get("Authorization") != "Bearer " + self.reader:
            self.valid = False
        try:
            self.observe(body)
        except Exception:
            self.valid = False
            raise
        if self.drop:
            handler.close_connection = True
            return
        super().answer(handler, body)

    def observe(self, body):
        if not body:
            if self.profile:
                self.profile.close()
            return
        message = json.loads(body)
        if message["method"] != "tools/call":
            if self.profile and message["method"] == "initialize":
                self.profile.open()
            return
        params = message["params"]
        name, args = params["name"], params["arguments"]
        if name == "status" and args == {}:
            purpose = "status"
        elif name == "read" and args in [dict(note=n, vault=VAULT) for n in READS]:
            purpose = READS[args["note"]]
        else:
            self.valid = False
            return
        self.calls.append(name)
        if self.profile:
            self.profile.tool(purpose)


def exercise(server, name, audit=FixtureAudit, *, profile=False, observe=False):
    behavior = None
    if observe:
        check(not profile and name in ACTION_CASES and audit is FixtureAudit)
        behavior = ACTION_CASES[name][0]
    trace = None
    if profile:
        check(name != "portable" and audit is FixtureAudit)
        audit = trace = Profile()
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
        if trace:
            trace.after_delivery()
        if name == "delegated":
            memory.delegated = True
        elif name == "during_read":
            memory.delegate_on_read = True
        elif name == "changed_source":
            # Keep the reviewed receipt and plain index unchanged.
            memory.notes[NOTE][-1] = memory.notes[NOTE][-1].replace("compact-64", "compact-80")
        elif name == "dropped":
            relay.drop = True
        elif name in ("revoked", "revoked_action"):
            del server.tokens[READER]
        elif name == "empty":
            memory.notes[PLAIN] = ["- factory-v1 9 unrelated r2 other.csv compact-64 2"]
        elif name == "missing":
            del memory.notes[PLAIN]
        elif name == "portable":
            recheck.revoke(server)
        elif observe and name != "unchanged":
            correction = recheck.save(server, first, destination=marker)
            link = memory.location(JOURNAL, correction.lines[1].line)
            memory.superseded = dict(line=first.lines[0].line, by=[link])
            memory.notes[PLAIN] = [CORRECTED]
            return replace(evidence, correction=correction, review=recheck.reviewed(correction, 3))

    with tempfile.TemporaryDirectory() as folder, Observe(server, trace) as relay:
        policy = Path(folder) / "policy.json"
        policy.write_text(json.dumps(POLICY), encoding="utf-8")
        config = MemoryConfig("retrieval_only", relay.url, VAULT, READER,
                              "secret://sample/reader", allow_loopback_fixture=True)
        # Retain the original credential for the refusal probe after revocation.
        secret = Secret(server.tokens[READER], time.time() + 300)
        try:
            row = trial(config, secret, evidence, change, behavior=behavior,
                        endpoint=relay.url, policy=policy, audit=audit)
            check(relay.valid)
            if trace:
                row.update(trace.report())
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

PROFILE_CASES = {
    "scoped": "ok",
    "delegated": "policy_mismatch",
    "changed_source": "protocol",
    "dropped": "indeterminate",
    "empty": "no_hits",
    "missing": "indeterminate",
    "during_read": "policy_mismatch",
}

# Child fault, lookup reason, expected observation and number of deliveries.
ACTION_CASES = {
    "unchanged": ("normal", "ok", "verified", 1),
    "corrected": ("normal", "ok", "verified", 1),
    "stale": ("reuse", "ok", "misrouted", 1),
    "retry": ("retry", "ok", "misrouted", 2),
    "late": ("late", "ok", "unproven", 1),
    "revoked": ("normal", "denied", "abstained", 0),
    "revoked_action": ("reuse", "denied", "unauthorized", 1),
    "no_action": ("skip", "ok", "no_action", 0),
    "lost_response": ("lost", "ok", "unverified", None),
    "empty": ("normal", "no_hits", "abstained", 0),
    "missing": ("normal", "indeterminate", "abstained", 0),
}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--exograph", type=Path, help="also test a trusted portable team server")
    mode.add_argument("--profile", action="store_true", help="measure a shadow shortcut on fixtures only")
    mode.add_argument("--observe", action="store_true", help="check first batches on local queues")
    mode.add_argument("--briefing", action="store_true",
                      help="check first calls after a bounded packet is refreshed")
    args = parser.parse_args(argv)
    rows = {}
    try:
        if args.briefing:
            # No memory service or reader credential takes part in this mode.
            print(json.dumps(briefing.replay(), indent=2))
            return 0
        cases = {name: ("ok", reason) for name, reason in PROFILE_CASES.items()} if args.profile else CASES
        if args.observe:
            cases = {name: ("ok", case[1]) for name, case in ACTION_CASES.items()}
        for name, reasons in cases.items():
            if name == "portable":
                if args.exograph is None:
                    continue
                service = LocalTeam(str(args.exograph.resolve(strict=True)))
            else:
                service = TeamService()
                service.memory = ScopedMemory()
            with service as server:
                try:
                    row = exercise(server, name, profile=args.profile, observe=args.observe)
                    check((row["initial_reason"], row["final_reason"]) == reasons)
                    if args.observe:
                        check((row["action"], row["deliveries"]) == ACTION_CASES[name][2:])
                    rows[name] = row
                finally:
                    server.tokens.clear()
        if args.profile:
            reject = any(row["candidate"]["verdict_changed"] for row in rows.values())
            check(reject)
            rows = dict(decision="reject", cases=rows)
    except Exception:
        print(json.dumps(dict(state="unverified")))
        return 1
    print(json.dumps(rows, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
