"""Check the private export, then score a separate task from public readbacks."""
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from examples.closure_delivery.__main__ import require_equal, run
from examples.exograph_retry_executor.reader import DESTINATION
from integrations.exograph.result_export import evidence
from providers.contract import strict_json


TASK = dict(decision="Quill-next-decision", event="acknowledgement_lost",
            action=dict(operation="note_append", retry_policy="refresh_checksum_then_retry_once",
                        measurement_point="physical_note_after_rebuild",
                        revision="exograph-0.2.0-refresh-v1"))


def isolated(script, *args, payload):
    with TemporaryDirectory() as home:
        reply = run([sys.executable, "-IB", script, *args], Path(home), payload=payload)
        reply.check_returncode()
        if reply.stderr:
            raise ValueError("child diagnostic")
        return strict_json(reply.stdout.decode("utf-8"))


def verify_export(script, path, saved, checked):
    """Exograph #1426 independently checks the owner-only export before disposal."""
    report = isolated(script, "--trust-result", "--fixture", "retry", "--evidence", path,
                      payload=saved)
    result = checked["result"]
    source = dict(request_id=result["request_id"], attempt_id=result["attempt_id"],
                  result_ref=result["result_refs"][0], limitations=result["limitations"],
                  counts=checked["counts"], write_ids=checked["write_ids"],
                  scope=asdict(evidence.SCOPE), target=DESTINATION)
    finding = dict(current=True, failed=False, source=source)
    require_equal(report, dict(status="verified", source=source, result=result,
                               view=dict(complete=True, findings=[finding])))
    scope = report["source"]["scope"]
    return dict(operation=scope["operation"], retry_policy=scope["retry_policy"],
                measurement_point=scope["durability_boundary"],
                revision=scope["implementation_revision"])


def control(path):
    # Pin #1420's public single-ID recording, including its operation and limitations.
    data = path.read_bytes()
    require_equal(sha256(data).hexdigest(),
                  "67e06bf02d9da319737a2430d55824ae9bd87703479370bdb2ccdf59639b0eec")
    return dict(strict_json(data.decode()), current=True, failed=False)


def citation(prior):
    receipt_ref, = prior["result_refs"]
    return dict(prior["recovery"], request_id=prior["request_id"], attempt_id=prior["attempt_id"],
                receipt_ref=receipt_ref, evidence_refs=prior["evidence_refs"],
                closed_seq=prior["closed_seq"], limitations=prior["limitations"])


def compare(reader, create, reports, expected, protocol):
    """Only the scorer sees case names, the reviewed preview and expected answers."""
    require_equal(protocol, TASK["action"])
    measured, = reports["measured"]["prior"]
    finding = dict(source=citation(measured), current=True, failed=False, protocol=protocol)
    require_equal(create["source"]["saved_ids"], [measured["request_id"]])

    original, = expected["prior"]
    cite = citation(original)
    if original["outcome"] == "supported":
        require_equal(cite["counts"], [1, 2, 2])
        proposal = ("check first", "read", "supported_avoidance")
    else:
        require_equal(original["outcome"], "refuted")
        require_equal(cite["counts"], [1, 1, 1])
        proposal = ("consider one retry", "note_append", "refuted")

    def register(name, *findings):
        return dict(complete=reports[name]["coverage"] == "complete", findings=list(findings))

    cases = {}
    for name, view, basis in (
            ("withheld", register("withheld"), "no current result"),
            ("missing_closure", register("missing_closure"), "incomplete"),
            ("exclusive_create", dict(complete=True, findings=[create]), "no applicable result"),
            ("measured", register("measured", finding), original["outcome"])):
        answer = isolated(Path(__file__).with_name("client.py").resolve(), reader,
                          payload=dict(task=TASK, view=view))
        recommendation, operation, status = "defer", None, "unresolved"
        evidence_ref = None
        comparisons = []
        if name == "measured":
            recommendation, operation, status = proposal
            evidence_ref = cite
            comparisons.append(dict(source=cite, protocol=TASK["action"], missing=[], different=[]))
        elif name == "exclusive_create":
            comparisons.append(dict(source=create["source"], protocol=create["protocol"],
                                    missing=[], different=list(TASK["action"])))
        require_equal(answer, dict(decision=TASK["decision"], first_operation=operation,
                                   basis=basis, recommendation=recommendation,
                                   citation=evidence_ref, comparisons=comparisons))
        cases[name] = dict(answer, status=status)
    return dict(task=TASK, cases=cases)
