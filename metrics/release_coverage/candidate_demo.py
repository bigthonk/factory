"""Replay retained synthetic launch evidence against the rapid-merge fixture."""
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from examples import verified_binary
from workers.build_isolation import Artifact, Evidence

from . import candidate


FIXTURES = Path(__file__).resolve().parents[1] / "check_pressure" / "fixtures"
REVISION = "b" * 40
ACCESS = "public-synthetic"


def digest(flavor):
    return sha256(("probe 1.0 " + flavor).encode()).hexdigest()


def scenario():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        subprocess.run([sys.executable, "integrations/github/run.py",
                        "--fixture", FIXTURES / "rapid_merges.json", "--state", path],
                       check=True, capture_output=True)
        checkpoint = json.loads(path.read_text(encoding="utf-8"))
    selection = json.loads((FIXTURES / "landing_claims.json").read_text(encoding="utf-8"))
    workflow = json.loads((FIXTURES / "cancelled_pushes.json").read_text(encoding="utf-8"))
    scope = dict(project="sample", repository="example/site", tag="v1.0", revision=REVISION)
    claims = [dict(issue=3, pull=32, platform=platform, capability="search", output="found")
              for platform in ("linux-x86_64", "linux-arm64")]
    spec = dict(scope, claims=claims)
    assets = [dict(platform=c["platform"], revision=REVISION, sha256=digest("alpha"),
                   observed_sha256=digest("alpha"), withdrawn=False) for c in claims]
    return spec, [dict(scope, assets=assets)], checkpoint, selection, [workflow]


def retained(spec, claim, flavor="alpha", target="linux-x86_64", outcome="passed",
             revision=REVISION, job=(7, 102, 2, 15), output="found", time="00:03:00"):
    # Simulate a frozen #402 attempt. Only this fixture constructs its own exit evidence.
    artifact = Artifact(digest(flavor), target, revision)
    plan = verified_binary.TestPlan(candidate.run_id(spec, claim, *job), artifact, output)
    stamp = "2026-01-03T" + time + "Z"
    attempt = verified_binary.Attempt(plan, Evidence(artifact, outcome, "exit"), stamp, stamp)
    return replace(attempt, record=verified_binary._record(artifact, attempt, outcome))


def demo():
    inputs = scenario()
    spec, _, _, _, workflows = inputs
    x86, arm = spec["claims"]
    wrong_target = retained(spec, arm)
    results = {}
    for flavor in ("bravo", "alpha"):
        attempts = [retained(spec, x86, flavor), wrong_target]
        results[flavor] = candidate.report(*inputs, attempts, access=ACCESS)
    workflows[0]["jobs"] = [j for j in workflows[0]["jobs"] if j["job_id"] != 15]
    results["without_rerun"] = candidate.report(*inputs, attempts, access=ACCESS)
    return results


if __name__ == "__main__":
    print(json.dumps(demo(), indent=2))
