"""A split change with a partial backport and two builds of the complete code."""
import hashlib
import json
from pathlib import Path
import tempfile

from .capability import report
from .demo import example, git


def scenario(repo, algorithm="sha1"):
    query, (_, observer_only, partial), _ = example(repo, algorithm)
    partial["backport"]["evidence"] = "observer-comparison"
    (repo / "worker").write_text("use observation", encoding="ascii")
    git(repo, "add", "worker")
    git(repo, "commit", "-qm", "worker")
    worker = git(repo, "rev-parse", "HEAD")
    releases = [partial, observer_only]
    for tag in ("v3", "v4"):
        git(repo, "tag", tag)
        digest = hashlib.sha256(tag.encode("ascii")).hexdigest()
        build = dict(platform=query["platform"], revision=worker, sha256=digest,
                     observed_sha256="0" * 64 if tag == "v3" else digest, withdrawn=False)
        releases.append(dict(observer_only, tag=tag, revision=worker, assets=[build]))

    log = Path(__file__).resolve().parents[1] / "verified" / "fixtures" / "log.jsonl"
    events = {e["id"]: e for e in map(json.loads, log.read_text(encoding="utf-8").splitlines())}
    rows = [
        dict(name="observer", required=True, acceptance=query["acceptance"],
             revision=query["revision"], probe="observe"),
        dict(name="worker", required=True, acceptance=events["r07"],
             revision=worker, probe="act"),
        dict(name="summary", required=False, acceptance=events["r09"],
             revision=observer_only["revision"], probe="summarize"),
    ]
    spec = dict(project=query["project"], platform=query["platform"], capability="act-on-evidence",
                rows=rows, tags=[release["tag"] for release in releases])
    receipts = []
    for release in releases:
        for row in rows[:2]:
            event = row["acceptance"]
            receipts.append(dict(project=query["project"], repository=event["repository"],
                                 issue=event["issue"], acceptance_id=event["id"],
                                 revision=row["revision"], probe=row["probe"], tag=release["tag"],
                                 platform=query["platform"], sha256=release["assets"][0]["sha256"],
                                 passed=row["name"] == "observer" or release["revision"] == worker))
    return spec, releases, receipts


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        repo = Path(home).resolve() / "repo"
        print(json.dumps(report(repo, *scenario(repo)), indent=2))
