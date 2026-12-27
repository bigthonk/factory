"""Report delivery evidence for one acceptance, build platform and client check."""
import re

from metrics.handoff_audit.inputs import fields, require
from metrics.verified.report import validate

from .history import inclusion


def _label(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,95}", value))


def _hex(value, width):
    require(isinstance(value, str) and len(value) == width and re.fullmatch("[0-9a-f]+", value))


def _scope(query, record):
    require(record["project"] == query["project"])
    require(record["repository"] == query["acceptance"]["repository"])


def _tag(tag):
    _label(tag)
    require(".." not in tag and not tag.endswith((".", ".lock")))


def _validate_query(query):
    fields(query, ("project", "acceptance", "revision", "platform", "probe", "tags"))
    accepted = query["acceptance"]
    validate(accepted)
    require(accepted["kind"] == "accepted" and "evidence" in accepted)
    require(isinstance(query["revision"], str))
    width = len(query["revision"])
    require(width in (40, 64))
    _hex(query["revision"], width)
    for key in ("project", "platform", "probe"):
        _label(query[key])
    tags = query["tags"]
    require(isinstance(tags, list) and 1 <= len(tags) <= 32)
    for tag in tags:
        _tag(tag)
    require(len(set(tags)) == len(tags))


def _validate_port(port, width):
    fields(port, ("source", "target"), ("evidence",))
    _hex(port["source"], width)
    _hex(port["target"], width)
    if port.get("evidence") is not None:
        _label(port["evidence"])


def _validate_releases(query, releases):
    width = len(query["revision"])
    require(isinstance(releases, list))
    indexed = {}
    for release in releases:
        fields(release, ("project", "repository", "tag", "revision", "assets"), ("backport",))
        _scope(query, release)
        require(release["tag"] in query["tags"])
        _hex(release["revision"], width)
        require(release["tag"] not in indexed)
        indexed[release["tag"]] = release
        if "backport" in release:
            port = release["backport"]
            _validate_port(port, width)
            require(port["source"] == query["revision"])
        require(isinstance(release["assets"], list))
        platforms = set()
        for build in release["assets"]:
            fields(build, ("platform", "revision", "sha256", "withdrawn"), ("observed_sha256",))
            _label(build["platform"])
            require(build["platform"] not in platforms)
            platforms.add(build["platform"])
            require(type(build["withdrawn"]) is bool)
            _hex(build["revision"], width)
            _hex(build["sha256"], 64)
            if build.get("observed_sha256") is not None:
                _hex(build["observed_sha256"], 64)

    return indexed


def _validate_receipt(query, receipt):
    accepted = query["acceptance"]
    fields(receipt, ("project", "repository", "issue", "acceptance_id", "revision",
                     "probe", "tag", "platform", "sha256", "passed"))
    _scope(query, receipt)
    # An older install is an observation, never an instruction to read another ref.
    _tag(receipt["tag"])
    require(type(receipt["issue"]) is int and receipt["issue"] == accepted["issue"])
    require(receipt["acceptance_id"] == accepted["id"])
    require(receipt["revision"] == query["revision"] and receipt["probe"] == query["probe"])
    _label(receipt["platform"])
    _hex(receipt["sha256"], 64)
    require(type(receipt["passed"]) is bool or receipt["passed"] is None)


def _artifact(release, platform):
    """Keep availability separate from verification of a particular build."""
    if not release:
        return None, None, "release_missing"
    assets = release["assets"]
    build = next((a for a in assets if a["platform"] == platform), None)
    if not build:
        return None, None, "platform_mismatch" if assets else "asset_missing"
    if build["revision"] != release["revision"]:
        return build, False, "build_revision_mismatch"
    if build.get("observed_sha256") is None:
        return build, None, "verification_missing"
    if build["observed_sha256"] != build["sha256"]:
        return build, False, "digest_mismatch"
    return build, True, "digest_match"


def _installed(receipt, tag, platform, build):
    if not receipt:
        return None, "receipt_missing"
    if receipt["tag"] != tag:
        return None, "different_tag"
    if receipt["platform"] != platform:
        return None, "platform_mismatch"
    if not build:
        return None, "build_unknown"
    if receipt["sha256"] != build["sha256"]:
        return None, "different_build"
    if receipt["passed"] is None:
        return None, "result_missing"
    return receipt["passed"], "probe_passed" if receipt["passed"] else "probe_failed"


def _finding(tag, platform, ancestry, artifact, receipt):
    included, why_tag = ancestry
    build, verified, why_asset = artifact
    working, why_client = _installed(receipt, tag, platform, build)
    return dict(tag=tag, included_in_tag=included, tag_reason=why_tag,
                artifact_verified=verified, artifact_reason=why_asset,
                withdrawn=build and build["withdrawn"],
                installed_working=working, installed_reason=why_client)


def report(root, query, releases, receipt=None):
    """Validate the full join before touching Git. Only trusted tag labels leave scope."""
    _validate_query(query)
    indexed = _validate_releases(query, releases)
    if receipt is not None:
        _validate_receipt(query, receipt)
    rows = []
    for tag in query["tags"]:
        release = indexed.get(tag)
        ancestry = inclusion(root, query["revision"], tag, release)
        artifact = _artifact(release, query["platform"])
        rows.append(_finding(tag, query["platform"], ancestry, artifact, receipt))
    return rows
