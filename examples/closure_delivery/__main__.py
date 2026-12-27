"""Check the dated retry preview through a caller-selected Exograph reader."""

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from experiments.proposal_intake.__main__ import OFFER
from integrations.exograph.trial_closure.preview import FINDINGS, preview
from integrations.exograph.trial_closure.sample import sample
from providers.contract import strict_json

from .stage import PROJECTS, REQUEST_REF


# Exact public line IDs for the two measurements in the dated fixture.
MEASUREMENTS = {
    "supported": ([1, 2, 2], "18089827b231", "e581f86fc94a"),
    "refuted": ([1, 1, 1], "0fd1f53f2158", "883ca3c31be3"),
}
CASES = (*MEASUREMENTS, "missing_closure", "relocated_receipt", "denied_destination")


def require_equal(actual, expected):
    # Python equality alone would accept True or 1.0 for a count of 1.
    if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError("fixture mismatch")


def prepare(case):
    """Return only shareable payloads, and an independent expected reader view."""
    if case not in CASES:
        raise ValueError("unknown control")
    outcome = "refuted" if case == "refuted" else "supported"
    counts, receipt_id, closed_id = MEASUREMENTS[outcome]
    request = json.loads(OFFER)["request"]
    request["evidence_refs"] = list(FINDINGS)
    prior = dict(test_id=request["test_id"], request_id=request["id"],
                 evidence_refs=sorted(FINDINGS), outcome="pending")
    view = dict(coverage="complete", candidates=[], prior=[prior])
    with sample(fault="idempotent" if outcome == "refuted" else None) as args:
        if case == "denied_destination":
            args["current"] = replace(args["current"], destination="Atlas")
            require_equal(preview(**args), {"status": "withheld"})
            return {}, view
        proposed = preview(**args)

    require_equal(proposed["status"], "preview")
    payload = {key: proposed[key] for key in ("request", "receipt", "closed")}
    attempt = dict(id="a" * 32, ref="b" * 32, error=None, counts=counts)
    receipt_ref = f"org/exploration/Quill.md#^{receipt_id}"
    result = dict(version=1, request_id=request["id"], attempt_id=attempt["id"],
                  result_refs=[attempt["ref"]], outcome=outcome,
                  limitations=["Synthetic local note and discarded reply only."])
    require_equal(payload, dict(request=request, receipt=dict(request_ref=REQUEST_REF, attempt=attempt),
                                closed=dict(closed_seq=9, receipt_ref=receipt_ref, result=result)))
    if case not in MEASUREMENTS:
        return payload, dict(coverage="incomplete", candidates=[], prior=[])
    prior.update(outcome=outcome, closed_seq=9, attempt_id=attempt["id"],
                 limitations=result["limitations"], result_refs=[receipt_ref],
                 recovery=dict(request_ref=REQUEST_REF, result_ref=attempt["ref"], counts=counts,
                               closed_ref=f"org/exploration/history.md#^{closed_id}"))
    return payload, view


def damage_copy(notes, case):
    """Alter only the transferred synthetic notes, keeping all citations unchanged."""
    if case not in ("missing_closure", "relocated_receipt"):
        return
    missing = case == "missing_closure"
    source = notes / ("history.md" if missing else "Quill.md")
    lines = source.read_text(encoding="utf-8").splitlines(keepends=True)
    last = lines.pop()
    if not last.startswith("- [closed] " if missing else "- [receipt] "):
        raise ValueError("missing control input")
    source.write_text("".join(lines), encoding="utf-8")
    if not missing:
        with (notes / "Atlas.md").open("a", encoding="utf-8") as stream:
            stream.write(last)


def run(command, home, *, payload=None):
    env = dict(HOME=str(home), XDG_CONFIG_HOME=str(home), TMPDIR=str(home), PATH=os.defpath)
    return subprocess.run(command, cwd=home, env=env, capture_output=True, timeout=60,
                          input=json.dumps(payload).encode() if payload is not None else None,
                          stdin=subprocess.DEVNULL if payload is None else None)


def read(exploration, binary, case, payload):
    with TemporaryDirectory() as fresh:
        root = Path(fresh).resolve()
        reader = root / "reader"
        with TemporaryDirectory() as original:
            writer = Path(original).resolve()
            stage = Path(__file__).with_name("stage.py").resolve()
            run([sys.executable, "-I", "-B", stage, exploration, root],
                writer, payload=payload).check_returncode()
        if writer.exists() or (reader / "index").exists():
            raise ValueError("expected fresh reader")
        damage_copy(reader / "vaults/org/exploration", case)
        run([binary, "sync", "--root", reader, "--no-fetch"], reader).check_returncode()
        command = [sys.executable, "-I", "-B", exploration / "collect.py",
                   "--binary", binary, "--root", reader, "--as", "person:bob",
                   "--vault", "org", "--allow-cross-project", "--minutes", "10",
                   "--topic", "writes", "--topic", "search"]
        for project in PROJECTS:
            command.extend(["--project", project])
        reply = run(command, reader)
        if reply.stderr:
            raise ValueError("reader diagnostic")
        return reply.returncode, strict_json(reply.stdout.decode("utf-8"))


def verify(checkout, binary):
    if checkout is None or binary is None:
        return {"status": "unverified", "reason": "supply both --checkout and --binary"}
    step = "reader_setup"
    try:
        exploration = (checkout / "examples/exploration").resolve(strict=True)
        binary = binary.resolve(strict=True)
        reports = {}
        for step in CASES:
            payload, expected = prepare(step)
            code, report = read(exploration, binary, step, payload)
            require_equal(code, 0 if expected["coverage"] == "complete" else 1)
            require_equal(report, expected)
            status = "verified" if step in MEASUREMENTS else (
                "withheld" if step == "denied_destination" else "unverified")
            reports[step] = dict(delivery=status, reader=report)
        return {"status": "passed", "cases": reports}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        # Keep paths, unexpected reader data and child diagnostics out of output.
        return {"status": "unverified", "step": step}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--checkout", type=Path, help="trusted Exograph checkout root")
    parser.add_argument("--binary", type=Path, help="trusted portable Exograph executable")
    options = parser.parse_args()
    result = verify(options.checkout, options.binary)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["status"] == "passed" else 1)
