"""Exercise the real read-only client and preflight against disposable memory."""
import json
import secrets

from integrations.exograph.client.fixture_server import FixtureServer, VAULT, WORKERS
from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.client.model import AuthenticationError, ClientError
from integrations.exograph.preflight import Claim, Query, Status
from integrations.exograph.worker_read.snapshot import Snapshot, note_path


PROJECT = "sample/export"
RELEASE = "1.10.0"
OLD = "worker-b"
NEW = "staged-reader"
IDENTITY = "agent:staged-reader"
CATALOG = {"format": Claim("decision", "format", "JSON Lines")}


def _configure(server):
    # Give the disposable service a second read-only principal without
    # changing the shared fixture's worker registry or enabling writes.
    original = server.memory.tool_status

    def status(worker, given):
        result = original(OLD if worker == NEW else worker, given)
        result["server"]["version"] = RELEASE
        if worker == NEW:
            result["server"]["chain"] = [IDENTITY]
        return result

    server.memory.tool_status = status


def _lookup(config, value, identity, citation):
    query = Query(PROJECT, "B", "r2", ("result.txt",))
    with HostedClient(config, lambda: value) as client:
        info = client.status()
        if (info.identity_trust != "credential" or info.chain != (identity,)
                or info.role != "reader" or info.vaults != (VAULT,) or info.write_vaults):
            return "wrong_access"
        if info.version != RELEASE:
            return "wrong_version"
        doc = client.read(note=note_path(PROJECT), vault=VAULT)
    if doc.location.note != note_path(PROJECT) or doc.location.vault != VAULT:
        return "wrong_project"
    brief = Snapshot(doc, query, VAULT, CATALOG).brief(query, CATALOG)
    if brief.status is not Status.OK or brief.warnings:
        return "lookup_unverified"
    for line in brief.text.splitlines():
        row = json.loads(line)
        if row["source"] == f"handoff:{citation}" and row["revision"] == "current":
            return "verified"
    return "citation_missing"


def _probe_prior(config, prior):
    try:
        with HostedClient(config, lambda: prior) as client:
            client.status()
    except AuthenticationError as error:
        if error.http_status == 401 and error.reason == "credential_refused":
            return "refused"
        raise
    return "still_accepted"


def _run(server):
    steps = dict(baseline="pending", staged="pending", prior="pending")
    config = ClientConfig(enabled=True, endpoint=server.url, allow_loopback_http=True)
    note = note_path(PROJECT)
    prior = server.tokens[OLD]
    server.memory.notes[note] = ["- factory-v1 1 B r2 result.txt format"]
    try:
        steps["baseline"] = _lookup(config, prior, WORKERS[OLD], 1)
        if steps["baseline"] != "verified":
            return dict(state="failed", **steps)
        server.tokens[NEW] = secrets.token_hex(16)
        # A previous successful read cannot contain this new synthetic citation.
        citation = 2 + secrets.randbelow(2**32)
        server.memory.notes[note] = [f"- factory-v1 {citation} B r2 result.txt format"]
        steps["staged"] = _lookup(config, server.tokens[NEW], IDENTITY, citation)
        if steps["staged"] != "verified":
            return dict(state="failed", **steps)
        del server.tokens[OLD]
        steps["prior"] = _probe_prior(config, prior)
    except AuthenticationError as error:
        if error.http_status == 401:
            return dict(state="failed", reason="reader_refused", **steps)
        return dict(state="unknown", reason="probe_incomplete", **steps)
    except ClientError:
        return dict(state="unknown", reason="probe_incomplete", **steps)
    return dict(state="passed" if steps["prior"] == "refused" else "failed", **steps)


def rehearse():
    """No endpoint, settings, broker or credential supplied by the caller."""
    with FixtureServer() as server:
        _configure(server)
        return _run(server)
