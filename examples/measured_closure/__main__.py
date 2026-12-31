"""Verify one disposable note retry through a separate shared-register reader."""
import argparse
from functools import partial
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from examples.closure_delivery.__main__ import read, require_equal, run
from examples.exograph_retry_executor import executor
from integrations.exograph.trial_closure.preview import SAMPLE_DAY
from integrations.exograph.trial_closure.register import Line, reference, statement
from providers.contract import strict_json

from . import followup
from .measurement import Incompatible, measure, pending


def collect(exploration, binary):
    with TemporaryDirectory() as home:
        script = Path(__file__).resolve().with_name("snapshot.py")
        reply = run([sys.executable, "-I", "-B", script, exploration, binary], Path(home))
        reply.check_returncode()
        if reply.stderr:
            raise ValueError("collector diagnostic")
        data = strict_json(reply.stdout.decode())
        return data["reader"], tuple(Line(**row) for row in data["records"])


def expected(payload):
    closed = payload["closed"]
    result = closed["result"]
    receipt = payload["receipt"]
    view = pending()
    view["prior"][0].update(
        attempt_id=result["attempt_id"], outcome=result["outcome"],
        closed_seq=closed["closed_seq"], limitations=result["limitations"],
        result_refs=[closed["receipt_ref"]],
        recovery=dict(request_ref=receipt["request_ref"], result_ref=receipt["attempt"]["ref"],
                      counts=receipt["attempt"]["counts"],
                      closed_ref=reference("org", "history", statement("closed", closed, SAMPLE_DAY))))
    return view


def verify(checkout, binary, *, follow_up=False):
    step = "setup"
    try:
        exploration = (checkout / "examples/exploration").resolve(strict=True)
        binary = binary.resolve(strict=True)
        verifier = None
        if follow_up:
            script = (checkout / "examples/executor-evidence/verify.py").resolve(strict=True)
            handoff = checkout / "eval/exploration_handoff"
            client_reader = (handoff / "reader.py").resolve(strict=True)
            create = followup.control(handoff / "create.json")
            verifier = partial(followup.verify_export, script)
        step = "scheduled_register"
        reader, records = collect(exploration, binary)
        step = "measurement_and_preview"
        with TemporaryDirectory() as home:
            private = Path(home).resolve()
            payload, audit, mismatch = measure(private, binary, reader, records, verifier=verifier)
        if private.exists():
            raise ValueError("private state survived")

        # #414 stages only public Markdown and destroys each writer before
        # rebuilding and starting the second reader. Never call its simulator.
        with patch.object(executor, "run", side_effect=ValueError("repeat launch")) as starts:
            reports = {}
            incomplete = dict(coverage="incomplete", candidates=[], prior=[])
            reviewed = expected(payload)
            for step, shared, view, code in (
                    ("withheld", {}, pending(), 0),
                    ("missing_closure", payload, incomplete, 1),
                    ("measured", payload, reviewed, 0)):
                status, actual = read(exploration, binary, step, shared)
                require_equal(status, code)
                require_equal(actual, view)
                reports[step] = actual
            result = dict(status="verified", measurement=audit, mismatched_attempt=mismatch,
                          readers=reports)
            if follow_up:
                step = "follow_up"
                comparison = followup.compare(client_reader, create, reports, reviewed,
                                              audit["verified_protocol"])
                require_equal(starts.call_count, 0)
                result["follow_up"] = dict(comparison, executor_starts=starts.call_count)
        return result
    except Incompatible as error:
        return dict(status="unverified", step=str(error))
    except (AttributeError, IndexError, KeyError, OSError, RuntimeError, TypeError,
            ValueError, subprocess.SubprocessError):
        return dict(status="unverified", step=step)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--checkout", type=Path, help="trusted local Exograph checkout")
    parser.add_argument("--binary", type=Path, help="trusted local Exograph 0.2.0 binary")
    parser.add_argument("--follow-up", action="store_true",
                        help="compare first operations for a new lost acknowledgement")
    args = parser.parse_args()
    response = verify(args.checkout, args.binary, follow_up=args.follow_up)
    print(json.dumps(response, indent=2))
    sys.exit(0 if response["status"] == "verified" else 1)
