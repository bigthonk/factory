"""Generate a synthetic acceptance and releases in a disposable standalone repo."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

from . import report


def git(repo, *args):
    env = dict(HOME=str(repo.parent), PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="",
               GIT_AUTHOR_DATE="2026-01-02T10:00:00Z", GIT_COMMITTER_DATE="2026-01-02T10:00:00Z")
    return subprocess.check_output(
        ["git", *args], cwd=repo, env=env, timeout=5, stdin=subprocess.DEVNULL
    ).decode("ascii").strip()


def example(repo, algorithm="sha1"):
    repo.mkdir()
    git(repo, "init", "-q", "--template=", "-b", "main", "--object-format=" + algorithm)
    git(repo, "config", "user.name", "fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")

    def commit(name):
        (repo / name).write_text(name, encoding="ascii")
        git(repo, "add", name)
        git(repo, "commit", "-qm", name)
        return git(repo, "rev-parse", "HEAD")

    old = commit("base")
    git(repo, "tag", "v1")
    commit("preparation")
    accepted = commit("feature")
    new = commit("other")
    git(repo, "tag", "-a", "v2", "-m", "second")
    git(repo, "checkout", "-q", "-b", "maintenance", "v1")
    git(repo, "cherry-pick", "-x", accepted)
    port = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "v1.1")
    git(repo, "checkout", "-q", "main")

    # A standing acceptance from the synthetic verified log, plus its local binding.
    log = Path(__file__).resolve().parents[1] / "verified" / "fixtures" / "log.jsonl"
    events = map(json.loads, log.read_text(encoding="utf-8").splitlines())
    event = next(e for e in events if e["id"] == "r03")
    query = dict(project="sample", acceptance=event, revision=accepted, tags=["v1", "v2", "v1.1"],
                 platform="linux-arm64", probe="feature-check")
    scope = dict(project=query["project"], repository=event["repository"])

    def release(tag, revision):
        digest = hashlib.sha256(tag.encode("ascii")).hexdigest()
        build = dict(platform=query["platform"], revision=revision, sha256=digest,
                     observed_sha256=digest, withdrawn=False)
        return dict(scope, tag=tag, revision=revision, assets=[build])

    releases = [release("v1", old), release("v2", new), release("v1.1", port)]
    releases[2]["backport"] = dict(source=accepted, target=port)
    receipt = dict(scope, issue=event["issue"], acceptance_id=event["id"], revision=accepted,
                   tag="v2", platform=query["platform"], sha256=releases[1]["assets"][0]["sha256"],
                   probe=query["probe"], passed=False)
    return query, releases, receipt


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        repo = Path(home).resolve() / "repo"
        print(json.dumps(report(repo, *example(repo)), indent=2))
