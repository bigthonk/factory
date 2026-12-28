"""Verify one disposable note retry through a separate shared-register reader."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from examples.closure_delivery.__main__ import read, require_equal, run
from integrations.exograph.trial_closure.preview import SAMPLE_DAY
from integrations.exograph.trial_closure.register import Line, reference, statement
from providers.contract import strict_json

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


def verify(checkout, binary):
    step = "setup"
    try:
        exploration = (checkout / "examples/exploration").resolve(strict=True)
        binary = binary.resolve(strict=True)
        step = "scheduled_register"
        reader, records = collect(exploration, binary)
        step = "measurement_and_preview"
        with TemporaryDirectory() as home:
            private = Path(home).resolve()
            payload, audit, mismatch = measure(private, binary, reader, records)
        if private.exists():
            raise ValueError("private state survived")

        # #414 stages only public Markdown and destroys each writer before
        # rebuilding and starting the second reader. Never call its simulator.
        reports = {}
        incomplete = dict(coverage="incomplete", candidates=[], prior=[])
        for step, shared, view, code in (
                ("withheld", {}, pending(), 0),
                ("missing_closure", payload, incomplete, 1),
                ("measured", payload, expected(payload), 0)):
            status, actual = read(exploration, binary, step, shared)
            require_equal(status, code)
            require_equal(actual, view)
            reports[step] = actual
        return dict(status="verified", measurement=audit, mismatched_attempt=mismatch,
                    readers=reports)
    except Incompatible as error:
        return dict(status="unverified", step=str(error))
    except (AttributeError, IndexError, KeyError, OSError, RuntimeError, TypeError,
            ValueError, subprocess.SubprocessError):
        return dict(status="unverified", step=step)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--checkout", type=Path, help="trusted local Exograph checkout")
    parser.add_argument("--binary", type=Path, help="trusted local Exograph 0.2.0 binary")
    args = parser.parse_args()
    response = verify(args.checkout, args.binary)
    print(json.dumps(response, indent=2))
    sys.exit(0 if response["status"] == "verified" else 1)
