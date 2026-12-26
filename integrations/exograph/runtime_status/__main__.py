"""Run a synthetic worker against a disposable loopback service."""
import argparse
import json
from dataclasses import replace

from integrations.exograph.client.fixture_server import FixtureServer, VAULT, WORKERS, checksum
from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.preflight import Claim, Query, Status
from integrations.exograph.worker_read.snapshot import Snapshot, note_path
from providers.contract import Budget, Request

from . import Target, capture, report
from .evidence import Approval, Inventory, Revision

PROJECT = "sample/export"
READER = "worker-b"
CATALOG = {"format": Claim("decision", "format", "JSON Lines")}
RECORD = "- factory-v1 2 B r2 result.txt format"


def fixture_release(server, version):
    """Set the tool's synthetic version independently of the MCP handshake."""
    original = type(server.memory).tool_status

    def status(worker, given):
        result = original(server.memory, worker, given)
        result["server"]["version"] = version
        return result

    server.memory.tool_status = status


def run_worker(server, attempt, at, project=PROJECT):
    """One independent fixture session with no previous worker context."""
    config = ClientConfig(enabled=True, endpoint=server.url, allow_loopback_http=True)
    query = Query(project, "B", "r2", ("result.txt",))
    with HostedClient(config, lambda: server.tokens[READER]) as client:
        info = client.status()
        if (info.identity_trust != "credential" or info.chain != (WORKERS[READER],)
                or VAULT not in info.vaults):
            return capture(READER, config.endpoint, attempt, at, status=info)
        doc = client.read(note=note_path(query.repository), vault=VAULT)
    brief = Snapshot(doc, query, VAULT, CATALOG).brief(query, CATALOG)
    data = (("memory_brief", brief.text),) if brief.text else ()
    request = Request(attempt, query.issue, "default", "Check the format.",
                      Budget(5, 5, 500, 500), untrusted=data)
    received = None
    if brief.status is Status.OK:
        # The synthetic worker consumes the citation before confirming receipt.
        lines = dict(request.untrusted)["memory_brief"].splitlines()
        if any(row["source"] == "handoff:2" and row["revision"] == "current"
               for row in map(json.loads, lines)):
            received = request
    return capture(READER, config.endpoint, attempt, at, status=info,
                   document=doc, brief=brief, received=received)


def demo():
    with FixtureServer() as server:
        server.memory.notes[note_path(PROJECT)] = [RECORD]
        target = Target(READER, server.url, "first", PROJECT, VAULT, WORKERS[READER],
                        "1.10.0", local_executable="1.10.0")
        fixture_release(server, "1.9.0")
        receipts = [run_worker(server, "first", 100)]
        before = report([target], receipts, now=105, max_age=60)
        restarted = replace(target, attempt="second")
        fixture_release(server, "1.10.0")
        pending = report([restarted], receipts, now=110, max_age=60)
        receipts.append(run_worker(server, "second", 115))
        after = report([restarted], receipts, now=120, max_age=60)
    return dict(before=before, pending=pending, after=after)


def evidence_demo():
    """Replay two polls of an unchanged note against independent support updates."""
    with FixtureServer() as server:
        fixture_release(server, "1.10.0")
        lines = [RECORD.replace("2 B", "1 B"), RECORD]
        server.memory.notes[note_path(PROJECT)] = lines
        target = Target(READER, server.url, "poll", PROJECT, VAULT, WORKERS[READER], "1.10.0")
        receipts = [run_worker(server, target.attempt, at) for at in (90, 115)]
        approvals = (Approval(1, "a", 80, 200), Approval(2, "b", 85, 150))
        unchanged = Revision(1, "a", "verified")
        baseline = Inventory(target, True, 119, checksum(lines), approvals,
                             (unchanged, Revision(2, "b", "verified")))

        def check(inventory, reader=target, now=120):
            return report([reader], receipts, now=now, max_age=60,
                          inventories=[inventory] if inventory else [])

        return dict(
            unchanged=check(baseline),
            corrected=check(replace(baseline, revisions=(unchanged, Revision(2, "c", "verified")))),
            withdrawn=check(replace(baseline, revisions=(unchanged, Revision(2, "c", "withdrawn")))),
            expired=check(baseline, now=150),
            missing=check(None),
            switched=check(baseline, replace(target, identity="other")),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", action="store_true", required=True,
                        help="start the synthetic loopback fixture only")
    parser.add_argument("--evidence", action="store_true",
                        help="compare delivered references with synthetic authorized revisions")
    options = parser.parse_args()
    print(json.dumps(evidence_demo() if options.evidence else demo(), indent=2))
