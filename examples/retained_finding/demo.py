"""Build a disposable history and query each successive tip offline."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

from metrics.retention_window.demo import SCOPE, sample

from . import follow


class Example:
    def __init__(self, home, algorithm="sha1"):
        self.repo = home / algorithm
        self.repo.mkdir()
        self.env = dict(HOME=str(home), PATH=os.defpath, PYTHONNOUSERSITE="1",
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL="")
        self.git("init", "-q", "--template=", "-b", "main", "--object-format=" + algorithm)
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.commit("small")
        self.git("switch", "-qc", "proposal")
        self.proposal = self.commit("large")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "--signoff", "-m", "accept", "proposal")
        accepted = self.head()
        self.git("revert", "--no-edit", "--signoff", "-m", "1", accepted)
        reverted = self.head()
        self.git("revert", "--no-edit", "--signoff", reverted)
        repaired = self.head()
        superseded = self.commit("medium")
        self.revisions = [accepted, reverted, repaired, superseded]

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env,
                                       timeout=5).decode("ascii").strip()

    def head(self):
        return self.git("rev-parse", "HEAD")

    def commit(self, pool):
        data = {"pool": pool, "other": "private-fixture"}
        (self.repo / "pool.json").write_text(json.dumps(data), encoding="ascii")
        self.git("add", "pool.json")
        self.git("commit", "--allow-empty", "-qsm", "fixture")
        return self.head()


def inputs(revisions):
    """Synthetic attestations only. Real snapshots must come from each issue."""
    plan = dict(writer="author", revisions=revisions, rules={})
    snapshots = {}
    for n, revision in enumerate(revisions, 11):
        data = sample(n, None)["outcome"]
        data["landing"]["revision"] = data["acceptance"]["revision"] = revision
        check = data["trials"][0].pop("check")
        del check["observed"]
        check["revision"] = revision
        plan["rules"][revision] = dict(**SCOPE, **check, issue=data["issue"],
                                       change=data["landing"]["change"], expected="large",
                                       path="pool.json", field="pool", op="equals", value="large")
        snapshots[revision] = data
    if len(revisions) >= 4:
        decision = dict(**SCOPE, writer="author", evidence="limit-r2", artifact="pool-choice",
                        expected="large", original=revisions[0], revision=revisions[3],
                        correction="limit-r3", authorized=True, value="corrected")
        plan["replacement"] = dict(target="medium", decision=decision)
    return plan, snapshots


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        example = Example(Path(directory).resolve())
        states = ("retained", "reversal", "restoration", "replacement")
        for end, expected in enumerate(states, 1):
            result = follow(example.repo, *inputs(example.revisions[:end]), **SCOPE)
            review = dict(claim=1, slot=2) if end == 2 else None
            if result["current"] != expected or result["review_request"] != review:
                raise SystemExit("Unexpected synthetic result")
            print(json.dumps(result))
