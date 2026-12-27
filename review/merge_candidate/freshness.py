"""Compare reviewed test evidence with committed inputs, without running checks."""

from functools import lru_cache
import re

from review.repair_scope.verify import Unavailable, git
from review.route import paths


def validate_id(oid):
    if oid is not None and (not isinstance(oid, str)
                            or not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", oid)):
        raise ValueError("expected full lowercase object ID")


def validate(records, checks, allowed):
    if not isinstance(records, dict) or not records.keys() <= checks:
        raise ValueError("expected evidence by planned check")
    for record in records.values():
        if (not isinstance(record, dict)
                or set(record) - {"revision", "result", "inputs", "lockfiles"}
                or record.get("result") not in (None, "passed", "failed")):
            raise ValueError("invalid test evidence")
        validate_id(record.get("revision"))
        names = []
        for key in ("inputs", "lockfiles"):
            group = record.get(key)
            if group is None:
                continue
            if not isinstance(group, dict):
                raise ValueError("expected recorded blobs by path")
            names.extend(group)
            for blob in group.values():
                validate_id(blob)
        if names and not set(paths({"paths": names})) <= allowed:
            raise ValueError("unauthorized test input")


def identity(repo, revision, path):
    """Read one exact tree entry. A tree reference alone cannot prove blob availability."""
    try:
        # An exact path descends to the named file, including nested locks.
        # Do not recursively enumerate a directory supplied in place of a file.
        raw = git(repo, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", revision, "--", path)
        header, _, name = raw.partition(b"\t")
        if name != path.encode("utf-8") + b"\0":
            return None
        mode, kind, blob = header.decode("ascii").split()
        if kind != "blob" or mode not in ("100644", "100755"):
            return None
        data = git(repo, "cat-file", "blob", blob)
        if b"\0" in data:
            return None
        data.decode("utf-8")
        return dict(blob=blob, mode=mode)
    except (Unavailable, ValueError):
        return None


def freshness(repo, pins, renew, records, allowed, input_paths, problem):
    checks = set(renew["candidate_checks"])
    for names in renew["repair_checks"].values():
        checks.update(names)
    extra = paths({"paths": input_paths}) if input_paths is not None else []
    validate(records, checks, set(allowed).union(extra))

    @lru_cache(maxsize=None)
    def read(side, path):
        if problem:
            return None
        return identity(repo, pins[side], path)

    rows = {}
    for check in sorted(checks):
        record = records.get(check, {})
        revision, result = record.get("revision"), record.get("result")
        gaps = [problem] if problem else []
        if not revision:
            gaps.append("missing_revision")
        elif revision not in (pins["reviewed"], pins["repaired"]):
            gaps.append("wrong_revision")
        if not result:
            gaps.append("missing_result")

        changed, missing, matched = [], [], []
        for group in ("inputs", "lockfiles"):
            entries = record.get(group)
            if not entries:
                gaps.append("missing_" + group)
                continue
            for path, recorded in sorted(entries.items()):
                before, after = read("reviewed", path), read("candidate", path)
                evidence = dict(group=group, path=path, recorded=recorded,
                                reviewed=before, candidate=after)
                incomplete = recorded is None or before is None or after is None
                if incomplete:
                    missing.append(evidence)
                if ((before and after and before != after)
                        or (recorded and any(item and item["blob"] != recorded
                                             for item in (before, after)))):
                    changed.append(evidence)
                elif not incomplete:
                    matched.append(evidence)

        state = "changed" if changed else "unknown" if missing or gaps else "matching"
        rows[check] = dict(revision=revision, result=result, state=state,
                           changed=changed, missing=missing, matched=matched, gaps=gaps)
    passes = [name for name, row in rows.items()
              if row["state"] == "matching" and row["result"] == "passed"]
    return dict(checks=rows, matching_passes=passes, rerun=sorted(checks.difference(passes)))
