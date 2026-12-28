"""Run paired disposable assignments. Only the trusted parent sees both replies."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path
import tempfile
import time
from typing import Optional
import uuid

from examples.guarded_reader import lookup
from examples.guarded_reader import __main__ as demo
from examples.guarded_reader.observation import isolated
from integrations.exograph.client.model import Observation
from integrations.exograph.client.smoke import check
from integrations.exograph.preflight import Brief, Status
from integrations.exograph.worker_read import recheck
from providers.contract import strict_json
from providers.memory.settings import MemoryConfig, Secret
from workers.assignment_evidence import Prepared, Review
from workers.assignment_evidence.demo import assignment
from workers.memory import Limits, Supervisor


@dataclass(frozen=True, repr=False)
class Attempt:
    prepared: Prepared
    assignment_digest: str
    recheck_digest: str
    target: Optional[dict]
    answer: Optional[dict]
    recheck_delivery: Optional[str] = None


def _delivery(reply):
    """Keep only a known locator from the gated reply sent by the parent."""
    if reply["state"] == "withheld" and reply["reason"] == "denied":
        return "denied"
    if reply["state"] == "ready" and reply["reason"] == "ok":
        source = strict_json(reply["memory_brief"])["source"]
        if source in ("handoff:7", "handoff:8"):
            return source
    return None


@contextmanager
def channels(behavior, drop):
    script = Path(__file__).with_name("channel.py")
    options = ["--drop-reply"] if drop else []
    with isolated(script, "target", *options) as target:
        fd = target.stdin.fileno()
        with isolated(script, str(fd), behavior, pass_fds=(fd,)) as child:
            target.stdin.close()
            yield child, target


def run(prepared, behavior, recheck_at_barrier, *, drop=False):
    with channels(behavior, drop) as (child, target):
        receipt = recheck.send(child, asdict(prepared.request))
        assigned = strict_json(child.stdout.readline(8192))
        check(assigned["receipt"] == receipt)
        recheck.send(child, "built")
        check(strict_json(child.stdout.readline(8192)) ==
              dict(recheck=receipt, unchecked=assigned["assigned"]))
        final = recheck_at_barrier()
        reply = dict(recheck=receipt, state=final.state, reason=final.reason,
                     challenge=uuid.uuid4().hex)
        if final.request:
            fields = dict(final.request.untrusted)
            reply.update(memory_brief=fields["memory_brief"], memory_review=fields["memory_review"])
        digest = recheck.send(child, reply)

        # Either response can be lost without invalidating the other.
        report = child.stdout.readline(8193)
        answer = None
        if child.wait(timeout=5) == 0 and report and len(report) <= 8192:
            result = strict_json(report)
            if result.get("receipt") == digest and result.get("units") == 72:
                answer = result.get("answer")
        raw = target.stdout.read(8193)
        observed = None
        if target.wait(timeout=5) == 0 and raw and len(raw) <= 8192:
            observed = strict_json(raw)
        return Attempt(prepared, receipt, digest, observed, answer, _delivery(reply))


def _seed(server):
    first = recheck.save(server)
    marker = recheck.append(server, recheck.JOURNAL, [
        Observation("observation", recheck.MARKER, "stated", unsourced="Synthetic calibration")
    ], title="Pool corrections")
    server.memory.notes[demo.PLAIN] = [demo.RECORD]
    return recheck.Evidence(first, marker, recheck.reviewed(first, 2))


def _correct(server, evidence):
    correction = recheck.save(server, evidence.first, destination=evidence.marker)
    link = server.memory.location(recheck.JOURNAL, correction.lines[1].line)
    server.memory.superseded = dict(line=evidence.first.lines[0].line, by=[link])
    server.memory.notes[demo.PLAIN] = [demo.CORRECTED]
    return replace(evidence, correction=correction, review=recheck.reviewed(correction, 3))


def _treatment(server, original, case):
    evidence = _seed(server)
    supervisor = Supervisor(Limits(preflight_seconds=3, preflight_tries=1))
    behavior, reason, _, _ = demo.ACTION_CASES[case]
    revoked = case in ("revoked", "revoked_action")
    with tempfile.TemporaryDirectory() as folder, demo.Observe(server) as relay:
        policy = Path(folder) / "policy.json"
        policy.write_text(json.dumps(demo.POLICY), encoding="utf-8")
        config = MemoryConfig("retrieval_only", relay.url, recheck.VAULT, recheck.READER,
                              "secret://sample/reader", allow_loopback_fixture=True)
        secret = Secret(server.tokens[recheck.READER], time.time() + 300)

        def fresh():
            return lookup(original, evidence, config, secret, supervisor, endpoint=relay.url,
                          policy=policy, audit=demo.FixtureAudit)

        def barrier():
            nonlocal evidence
            if revoked:
                del server.tokens[recheck.READER]
            elif case != "unchanged":
                evidence = _correct(server, evidence)
            final = fresh()
            check(final.reason == reason and relay.valid)
            if revoked:
                check(final.state == "withheld" and final.request is None)
            else:
                check(final.state == "ready" and final.request is not None)
            return final

        try:
            initial = fresh()
            check(initial.state == "ready" and initial.reason == "ok" and relay.valid)
            # lookup only releases a clean Prepared request. Restore its Brief
            # from that exact delivery, never from the later worker report.
            brief = Brief(Status.OK, dict(initial.request.untrusted)["memory_brief"])
            attempt = run(Prepared(brief, initial.request), behavior, barrier,
                          drop=behavior == "lost")
            check(evidence.review.expires_at > time.time())
            return attempt, None if revoked else evidence.review
        finally:
            secret.clear()


def capture(case) -> tuple[Attempt, Attempt, Optional[Review]]:
    """A disabled control and a guarded treatment, with the same non-memory input."""
    original = assignment(uuid.uuid4().hex, 9, "abstain")
    control = run(Prepared(Brief(Status.DISABLED), original), demo.ACTION_CASES[case][0],
                  lambda: recheck.Selection("withheld", "disabled"))
    service = demo.TeamService()
    service.memory = demo.ScopedMemory()
    with service as server:
        try:
            treatment, review = _treatment(server, replace(original, id=uuid.uuid4().hex), case)
            return control, treatment, review
        finally:
            server.tokens.clear()
