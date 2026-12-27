"""Recommend an owner for each failed assertion in an offline job export."""
import argparse
from collections import defaultdict
import json
import re
import sys

from integrations.github.failure_clusters import clusters
from integrations.github.failure_origin.origin import valid_sha


def positive(value):
    return type(value) is int and value > 0


def scope(data):
    repo = data.get("repository")
    workflow = data.get("workflow_id")
    if (isinstance(repo, str) and re.fullmatch(
            r"[A-Za-z0-9-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repo)
            and positive(workflow)):
        return repo, workflow
    return None


def signature(fields):
    """Use the cluster producer's full key, including its ordered suite chain."""
    if not isinstance(fields, dict):
        raise ValueError
    suite = fields.get("suite")
    text = ("project", "test", "assertion", "locator", "file")
    if (not isinstance(suite, (tuple, list)) or not all(isinstance(s, str) for s in suite)
            or set(fields) != {*text, "suite", "expected", "line", "column"}
            or not positive(fields["line"]) or not positive(fields["column"])
            or not isinstance(fields["expected"], str)
            or not all(isinstance(fields[k], str) and fields[k] for k in text)):
        raise ValueError
    return clusters.Signature(**dict(fields, suite=tuple(suite)))


def ownership_index(export, registry):
    """Return a reviewed index or an explicit reason why lookup is unavailable."""
    if registry is None:
        return {}, "missing_registry"
    if not isinstance(registry, dict):
        raise ValueError
    if not scope(export) or not scope(registry):
        return {}, "missing_scope"
    if scope(export) != scope(registry):
        return {}, "scope_mismatch"
    if registry.get("reviewed") is not True:
        return {}, "unreviewed_registry"
    if registry.get("complete") is not True or "mappings" not in registry:
        return {}, "incomplete_registry"
    if not isinstance(registry["mappings"], list):
        raise ValueError
    index = defaultdict(lambda: defaultdict(set))
    for entry in registry["mappings"]:
        if (not isinstance(entry, dict) or set(entry) != {"issue", "revisions", "signature"}
                or not positive(entry["issue"])):
            raise ValueError
        revisions = entry.get("revisions")
        if not isinstance(revisions, list) or not revisions or not all(map(valid_sha, revisions)):
            raise ValueError
        ranges = index[signature(entry.get("signature"))]
        for revision in revisions:
            ranges[revision].add(entry["issue"])
    return index, None


def local(reason):
    return dict(recommendation="investigate_locally", reason=reason, owner=None)


def analyze(export, registry=None):
    report = clusters.analyze(export, show_signatures=True)
    index, unavailable = ownership_index(export, registry)
    states = {} if unavailable else registry.get("issue_states", {})
    if not isinstance(states, dict):
        raise ValueError
    gaps = {unavailable} if unavailable else set()

    def decide(key, revision):
        if unavailable:
            return local(unavailable)
        if key not in index:
            return local("no_mapping")
        owners = index[key].get(revision)
        if not owners:
            return local("outside_reviewed_range")
        if len(owners) != 1:
            gaps.add("conflicting_owners")
            return local("conflicting_owners")
        issue = next(iter(owners))
        state = states.get(str(issue))
        if state not in ("open", "closed"):
            gaps.add("unknown_issue_state")
            return local("unknown_issue_state")
        return dict(recommendation="attach_evidence" if state == "open" else "retire_mapping",
                    reason="owner_" + state, owner=f"{export['repository']}#{issue}")

    for group in report["candidates"] + report["single_revision"]:
        key = signature(group["signature"])
        group["signature"] = key.describe(show_signatures=False)
        for job in group["failed_jobs"]:
            job.update(decide(key, job["revision"]))
    for job in report["aggregate_failures"]:
        job.update(local("aggregate_only"))
    failed = {j["job_id"] for j in export["jobs"] if j.get("conclusion") == "failure"}
    for gap in report["gaps"]:
        gap.update(local(gap["reason"]))
        if gap["job_id"] in failed:
            gap["conclusion"] = "failure"
    report["ownership_gaps"] = sorted(gaps)
    if gaps:
        report["coverage"] = "partial"
    report["required_checks_waived"] = False
    return report


def read(path):
    with open(path, encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=clusters.unique_fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", help="local cluster job export with repository and workflow_id")
    parser.add_argument("registry", nargs="?", help="local reviewed ownership snapshot")
    args = parser.parse_args()
    try:
        result = analyze(read(args.export), read(args.registry) if args.registry else None)
    except (OSError, ValueError, RecursionError):
        print("Cannot read or validate ownership inputs.", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
