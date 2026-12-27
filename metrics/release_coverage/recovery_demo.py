"""Offline replay of two synthetic 0.2.0 builds and an executable substitution."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from integrations.exograph.preflight.capabilities import Build, Report

from .demo import example, git
from .recovery import Observation, report


def scenario(repo):
    query, (_, release, _), _ = example(repo)
    tags = ["limited", "complete", "substituted"]
    query.update(tags=tags, probe="reconcile-append", platform="Linux-aarch64")

    def build(label):
        content = ("exograph 0.2.0 " + label).encode()
        return Build(sha256(content).hexdigest(), "Linux", "aarch64")

    limited, complete = build("call"), build("call and reconcile-append")
    releases = []
    for tag, published in zip(tags, (limited, complete, limited)):
        git(repo, "tag", tag, release["revision"])
        asset = dict(release["assets"][0], platform=query["platform"],
                     sha256=published.sha256, observed_sha256=published.sha256)
        releases.append(dict(release, tag=tag, assets=[asset]))

    # Same fields as cross_check.run(), including the post-decision observer.
    trials = (
        dict(case="lost_reply", worker="already_recorded", cli="matched",
             decision="already_recorded", sends=1, physical=2, citations=2,
             distinct_line_ids=2, distinct_writes=2),
        dict(case="prior_identical", worker="hold", cli="matched", decision="hold",
             sends=1, physical=2, citations=2, distinct_line_ids=1, distinct_writes=2),
        dict(case="dropped", worker="retry_original", cli="unchanged",
             decision="retry_original", sends=0, physical=1, citations=1,
             distinct_line_ids=1, distinct_writes=1),
    )
    success = Observation(Report("supported", complete, ("call", "reconcile-append")), trials)
    observations = {
        "limited": Observation(Report("unsupported", limited, ("call",), ("reconcile-append",))),
        "complete": success,
        # A passing observation of different bytes cannot verify this release.
        "substituted": success,
    }
    return query, releases, observations


if __name__ == "__main__":
    with TemporaryDirectory() as home:
        repo = Path(home).resolve() / "repo"
        print(json.dumps(report(repo, *scenario(repo)), indent=2))
