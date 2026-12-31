"""Combine approved checks only within one release and one platform build."""

from metrics.handoff_audit.inputs import fields, require

from . import (_artifact, _finding, _label, _validate_port, _validate_query,
               _validate_receipt, _validate_releases)
from .history import inclusion


def _queries(spec):
    fields(spec, ("capability", "project", "platform", "tags", "rows"))
    _label(spec["capability"])
    require(isinstance(spec["rows"], list) and 1 <= len(spec["rows"]) <= 32)
    names, events, queries = set(), {}, {}
    for row in spec["rows"]:
        fields(row, ("name", "required", "acceptance", "revision", "probe"))
        _label(row["name"])
        require(row["name"] not in names and type(row["required"]) is bool)
        names.add(row["name"])
        event = row["acceptance"]
        query = dict(project=spec["project"], platform=spec["platform"], tags=spec["tags"],
                     acceptance=event, revision=row["revision"], probe=row["probe"])
        _validate_query(query)
        require(events.setdefault(event["id"], event) == event)
        key = (event["id"], row["revision"], row["probe"])
        require(key not in queries)
        queries[key] = query
    require(any(row["required"] for row in spec["rows"]))
    require(len({q["acceptance"]["repository"] for q in queries.values()}) == 1)
    require(len({len(q["revision"]) for q in queries.values()}) == 1)
    return queries


def _exports(queries, releases):
    """Share the asset snapshot, but bind backport claims by source revision."""
    require(isinstance(releases, list))
    revisions = {q["revision"] for q in queries.values()}
    common = next(iter(queries.values()))
    exports, ports = [], {}
    for release in releases:
        require(isinstance(release, dict))
        require(isinstance(release.get("tag"), str))
        export = release.copy()
        claims = export.pop("backports", [])
        require(isinstance(claims, list))
        if "backport" in export:
            require("backports" not in release)
            claims = [export.pop("backport")]
        exports.append(export)
        for claim in claims:
            _validate_port(claim, len(common["revision"]))
            require(claim["source"] in revisions)
            key = (export["tag"], claim["source"])
            require(key not in ports)
            ports[key] = claim
    return _validate_releases(common, exports), ports


def _receipts(queries, receipts):
    require(isinstance(receipts, list))
    indexed = {}
    for receipt in receipts:
        require(isinstance(receipt, dict))
        key = tuple(receipt.get(k) for k in ("acceptance_id", "revision", "probe"))
        require(all(isinstance(part, str) for part in key))
        require(key in queries)
        query = queries[key]
        _validate_receipt(query, receipt)
        tag = receipt["tag"]
        require(tag in query["tags"] and (tag, key) not in indexed)
        indexed[tag, key] = receipt
    return indexed


def _verdict(values):
    if False in values:
        return False
    return None if None in values else True


def _evaluate(root, spec, tag, release, ports, receipts):
    platform = spec["platform"]
    artifact = _artifact(release, platform)
    ancestry, missing, failed = {}, {}, {}
    rows = []
    for row in spec["rows"]:
        revision = row["revision"]
        if revision not in ancestry:
            port = ports.get((tag, revision))
            scoped = dict(release, backport=port) if port else release
            ancestry[revision] = inclusion(root, revision, tag, scoped)
        key = (row["acceptance"]["id"], revision, row["probe"])
        receipt = receipts.get((tag, key))
        finding = _finding(tag, platform, ancestry[revision], artifact, receipt)
        name = row["name"]
        checks = [
            ("tag", revision, finding["included_in_tag"], finding["tag_reason"]),
            ("artifact", tag, finding["artifact_verified"], finding["artifact_reason"]),
            ("installed", name, finding["installed_working"], finding["installed_reason"]),
        ]
        if finding["withdrawn"]:
            checks.append(("availability", tag, False, "withdrawn"))
        values = [value for _, _, value, _ in checks]
        rows.append(dict(finding, name=name, required=row["required"], verified=_verdict(values)))
        if not row["required"]:
            continue
        for stage, identity, value, reason in checks:
            # An existing receipt blocked solely on the shared asset needs no second copy.
            if value is True:
                continue
            if reason == "build_unknown":
                if receipt["passed"] is not None:
                    continue
                reason = "result_missing"
            if reason == "tag_revision_mismatch":
                identity = tag
            gaps = failed if value is False else missing
            gap = gaps.setdefault((stage, identity), dict(stage=stage, reason=reason, rows=[]))
            gap["rows"].append(name)

    verified = _verdict([r["verified"] for r in rows if r["required"]])
    return dict(tag=tag, rows=rows, verified=verified,
                missing=list(missing.values()), failed=list(failed.values()))


def report(root, spec, releases, receipts=None):
    """Validate every input before Git reads. Tags are ordered earliest first by the caller."""
    queries = _queries(spec)
    exports, ports = _exports(queries, releases)
    indexed = _receipts(queries, [] if receipts is None else receipts)
    results = [_evaluate(root, spec, tag, exports.get(tag), ports, indexed)
               for tag in spec["tags"]]
    first = next((r["tag"] for r in results if r["verified"]), None)
    closest = min((r for r in results if not r["failed"]),
                  key=lambda r: len(r["missing"]), default=None)
    return dict(capability=spec["capability"], platform=spec["platform"],
                first_verified=first, least_missing_tag=closest and closest["tag"],
                releases=results)
