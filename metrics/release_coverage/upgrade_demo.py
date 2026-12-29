"""Replay four synthetic installations against three builds that share one version."""
from copy import deepcopy
import json

from . import candidate, upgrade
from .candidate_demo import ACCESS, REVISION, digest, retained, scenario


X86, ARM, MAC = "linux-x86_64", "linux-arm64", "darwin-arm64"
OUTPUTS = {"lookup": "found", "batch-recovery": "restored", "export": "written"}
SCOPE = dict(project="sample", repository="example/site")
WORKFLOWS = (("read-brief", ["lookup"]), ("restore-batch", ["lookup", "batch-recovery"]))
# Probe outcome per platform and capability. None leaves that target's receipt missing.
BUILDS = {
    "release": {(X86, "lookup"): "passed", (X86, "batch-recovery"): "failed",
                (ARM, "lookup"): "passed", (ARM, "batch-recovery"): None},
    "rebuild": {(X86, "lookup"): "passed", (X86, "batch-recovery"): "passed"},
    "source": {(X86, "lookup"): "passed", (X86, "batch-recovery"): "passed"},
}


def build(inputs, label, probes, measured=True, withdrawn=False, edit=None):
    """Run the unchanged candidate report for one retained manifest labelled 0.2.0."""
    _, _, checkpoint, selection, workflows = inputs
    scope = dict(SCOPE, tag="v0.2.0", revision=REVISION)
    spec = dict(scope, claims=[
        dict(issue=3, pull=32, capability=capability, platform=platform,
             output=OUTPUTS[capability]) for platform, capability in probes])
    assets = []
    for platform in dict.fromkeys(platform for platform, _ in probes):
        asset = dict(platform=platform, revision=REVISION, withdrawn=withdrawn,
                     sha256=digest(label + " " + platform))
        if measured:
            asset["observed_sha256"] = asset["sha256"]
        assets.append(asset)
    attempts = [retained(spec, claim, label + " " + claim["platform"], claim["platform"],
                         outcome, output=claim["output"])
                for claim, outcome in zip(spec["claims"], probes.values()) if outcome]
    releases = [dict(scope, assets=assets)]
    if edit:
        edit(releases)
    rows = candidate.report(spec, releases, checkpoint, selection, workflows, attempts,
                            access=ACCESS)
    return dict(label=label, spec=spec, releases=releases, rows=rows)


def candidates(inputs):
    # The source build passed its probes, but nobody measured its bytes independently.
    return [build(inputs, label, probes, measured=label != "source")
            for label, probes in BUILDS.items()]


def request(*platforms):
    return dict(SCOPE, workflows=[dict(name=name, platforms=list(platforms),
                                       requires=list(needs)) for name, needs in WORKFLOWS])


def receipts(platform, selected, running, built_for=None):
    """Synthetic selection and reader records. built_for reuses another target's bytes."""
    return [dict(SCOPE, role=role, platform=platform,
                 sha256=digest(label + " " + (built_for or platform)))
            for role, label in (("selected", selected), ("running", running)) if label]


def demo():
    retained_builds = candidates(scenario())
    cases = {
        "same_version": (request(X86), receipts(X86, "release", "release")),
        "stale_image": (request(X86), receipts(X86, "rebuild", "release")),
        "missing_target": (request(ARM, MAC), receipts(ARM, "release", "release")
                           + receipts(MAC, "rebuild", "rebuild", built_for=X86)),
        "complete": (request(X86), receipts(X86, "rebuild", "rebuild")),
    }
    return {name: upgrade.report(asked, deepcopy(retained_builds), held, access=ACCESS)
            for name, (asked, held) in cases.items()}


if __name__ == "__main__":
    print(json.dumps(demo(), indent=2))
