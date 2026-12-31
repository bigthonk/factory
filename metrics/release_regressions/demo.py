"""Replay a synthetic upgrade, an incompatible platform and a recovery."""
import hashlib
import json
from pathlib import Path
import tempfile

from metrics.release_coverage.capability_demo import scenario
from metrics.release_coverage.demo import git

from . import compare


def history(repo):
    spec, releases, receipts = scenario(repo)
    baseline = releases[-1]
    builds = [baseline]
    checks = [r for r in receipts if r["tag"] == baseline["tag"]]
    for tag in ("v5", "v6", "v7"):
        git(repo, "tag", tag)
        digest = hashlib.sha256(tag.encode("ascii")).hexdigest()
        platform = "linux-x64" if tag == "v6" else spec["platform"]
        asset = dict(baseline["assets"][0], platform=platform,
                     sha256=digest, observed_sha256=digest)
        builds.append(dict(baseline, tag=tag, assets=[asset]))
        for receipt in checks[:2]:
            failed = tag == "v5" and receipt["probe"] == "act"
            checks.append(dict(receipt, tag=tag, platform=platform, sha256=digest,
                               passed=not failed))
    return dict(spec, tags=[b["tag"] for b in builds]), builds, checks


def pair(inputs, before, after):
    spec, releases, receipts = inputs
    tags = [before, after]
    return (dict(spec, tags=tags), [r for r in releases if r["tag"] in tags],
            [r for r in receipts if r["tag"] in tags])


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        root = Path(home).resolve() / "repo"
        inputs = history(root)
        comparisons = [compare(root, *pair(inputs, a, b)) for a, b in
                       (("v4", "v5"), ("v4", "v6"), ("v5", "v7"), ("v4", "v7"))]
        print(json.dumps(comparisons, indent=2))
