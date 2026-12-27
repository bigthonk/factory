"""Replay synthetic matrix outcomes against the release coverage example."""
import hashlib
import json
from pathlib import Path
import tempfile

from metrics.release_coverage import report
from metrics.release_coverage.demo import example

from . import collect


FIXTURES = Path(__file__).with_name("fixtures")
CHECKOUT = "b" * 40


def evidence(receipt, matrix, probe):
    """Stand in for two independent records. Never derive real evidence this way."""
    installed = {k: receipt[k] for k in ("project", "repository", "tag", "platform", "sha256")}
    installed.update(binary_sha256="a" * 64, version="0.2.0")
    run = {k: v for k, v in receipt.items() if k not in ("sha256", "passed")}
    run.update(probe=probe, checkout_head=CHECKOUT, checkout_clean=True, binary_sha256="a" * 64,
               matrix_sha256=hashlib.sha256(matrix).hexdigest(), exit_code=1)
    return installed, run


def demo(repo):
    query, releases, receipt = example(repo)
    for filename in ("mixed.json", "codex.json"):
        matrix = (FIXTURES / filename).read_bytes()
        for row in json.loads(matrix)[0]["results"]:
            probe = row["workflow"]
            scoped = dict(query, probe=probe)
            installed, run = evidence(receipt, matrix, probe)
            observed = collect(scoped, installed, run, CHECKOUT, matrix)
            findings = report(repo, scoped, releases, observed)
            yield dict(probe=probe, **next(r for r in findings if r["tag"] == observed["tag"]))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        print(json.dumps(list(demo(Path(home).resolve() / "repo")), indent=2))
