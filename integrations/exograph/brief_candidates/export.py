"""Export approved briefing proposals into a revision-bound launcher manifest.

Preview is the default and writes nothing. Writing requires an explicit opt-in
and only updates the target local manifest file atomically with 0600 mode.
No note prose, raw reviewer identities, raw service endpoints or live
configuration files are written or modified.
"""
import argparse
import json
import os
import re
import stat
import sys
import tempfile
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Optional

from integrations.exograph import policy
from integrations.exograph.audit_export import check_project, opaque
from integrations.exograph.brief_candidates import Access, Review, Scope, Support, propose
from integrations.exograph.reconciliation.reader import located
from integrations.exograph.worker_write.record import APPROVAL, build, canonical, sha256
from integrations.exograph.worker_write.settings import SLUG
from integrations.exograph.worker_write.task import COMMIT, ISSUE, decode

MANIFEST_KIND = "brief-manifest-v1"
ENTRY_KIND = "brief-entry-v1"
REQUEST_KIND = "brief-export-request-v1"
HANDOFF_REF = re.compile(r"handoff:[1-9][0-9]{0,17}")
MANIFEST_KEYS = {"kind", "version", "project", "repository", "service_digest", "vault", "entries"}
ENTRY_KEYS = {"id", "kind", "project", "audience", "references", "revision", "expires", "review"}
AUDIENCE_KEYS = {"repository", "topic", "requires", "issue", "capability"}
REFERENCE_KEYS = {"service_digest", "vault", "handoff", "evidence", "record_digest"}
REVIEW_KEYS = {
    "decision", "reviewer_digest", "proposal_digest", "export_digest",
    "assessment", "accepted_issue", "attempt",
}


@dataclass(frozen=True)
class ExportResult:
    """Outcome of a preview diff or explicit local manifest write."""
    status: str
    reason: str
    manifest: Optional[dict] = None
    diff: Optional[dict] = None
    outcomes: tuple = ()
    wrote: bool = False
    permissions: tuple = field(default=(), init=False)

    def to_dict(self):
        return dict(
            status=self.status,
            reason=self.reason,
            wrote=self.wrote,
            outcomes=[dict(status=s, reason=r) for s, r in self.outcomes],
            diff=self.diff,
            manifest=self.manifest,
        )


def _is_digest(value):
    return type(value) is str and re.fullmatch(policy.DIGEST, value) is not None


def _is_repo(value):
    return type(value) is str and re.fullmatch(SLUG + "/" + SLUG, value) is not None


def _is_expires(value):
    return type(value) is int and 0 < value <= policy.MAX_INT


def _clean_token(value):
    """Reject secret-like, private-like or hash-like strings in tags or vaults."""
    return (type(value) is str
            and not policy._secret(value)
            and not policy._private(value)
            and not policy.HASH.search(value))


def _valid_tag(value):
    return policy.FIELDS["topic"](value) and _clean_token(value)


def _valid_vault(value):
    return policy.FIELDS["vault"](value) and _clean_token(value)


def entry_id(project, service_digest, vault, repository, evidence):
    """Stable opaque manifest key bound to one project, target and evidence item."""
    return "brief-" + sha256([project, service_digest, vault, repository, evidence])[:32]


def _check_access(access):
    if type(access) is not Access or type(access.authorized) is not bool:
        return ExportResult("unknown", "access_unknown")
    if access.authorized is not True:
        return ExportResult("withheld", "denied")
    if access.project == "p0":
        return ExportResult("withheld", "fixture")
    if type(access.repository) is str and not _is_repo(access.repository):
        return ExportResult("withheld", "invalid_repository")
    try:
        check_project(access.project)
    except ValueError:
        return ExportResult("unknown", "unavailable")
    if (type(access.repository) is not str
            or type(access.server) is not str or not access.server.strip()
            or type(access.vault) is not str or not access.vault.strip()):
        return ExportResult("unknown", "unavailable")
    if not _valid_vault(access.vault):
        return ExportResult("withheld", "invalid_vault")
    return None


def _check_narrowing(approved, target):
    """Validate that `target` equals or strictly narrows `approved`.

    Returns None when valid, or an error reason string when ambiguous/widened.
    """
    if type(target) is not Scope:
        return "ambiguous_scope"
    if target.issue is not None and target.capability is not None:
        return "ambiguous_scope"
    if (not target.valid()
            or not all(_valid_tag(tag) for tag in target.requires)
            or (target.capability is not None and not _valid_tag(target.capability))):
        return "ambiguous_scope"
    if not set(approved.requires).issubset(set(target.requires)):
        return "widened_scope"
    if target.expires > approved.expires:
        return "widened_scope"
    if approved.issue is not None and target.issue != approved.issue:
        return "ambiguous_scope" if target.capability is not None else "widened_scope"
    if approved.capability is not None and target.capability != approved.capability:
        return "ambiguous_scope" if target.issue is not None else "widened_scope"
    return None


def _validate_narrow_map(rules, narrow):
    if narrow is None:
        return None
    if type(narrow) is not dict:
        return ExportResult("withheld", "ambiguous_scope")
    if type(rules) is not dict:
        return ExportResult("unknown", "unavailable")
    for topic, target in narrow.items():
        if not _valid_tag(topic) or topic not in rules:
            return ExportResult("withheld", "ambiguous_scope")
        if (type(target) is not Scope
                or (target.issue is not None and target.capability is not None)
                or not target.valid()
                or not all(_valid_tag(tag) for tag in target.requires)
                or (target.capability is not None and not _valid_tag(target.capability))):
            return ExportResult("withheld", "ambiguous_scope")
        approved = rules[topic]
        if type(approved) is not Scope or not approved.valid():
            continue
        problem = _check_narrowing(approved, target)
        if problem is not None:
            return ExportResult("withheld", problem)
    return None


def _validate_entry(entry, boundary):
    """Validate one manifest entry against schema and access boundary.

    Returns ("ok", None), ("mismatch", "manifest_scope_mismatch"), or ("invalid", "invalid_manifest").
    """
    if type(entry) is not dict or entry.keys() != ENTRY_KEYS:
        return "invalid", "invalid_manifest"
    if entry["kind"] != ENTRY_KIND:
        return "invalid", "invalid_manifest"
    audience = entry["audience"]
    references = entry["references"]
    review = entry["review"]
    if (type(audience) is not dict or audience.keys() != AUDIENCE_KEYS
            or type(references) is not dict or references.keys() != REFERENCE_KEYS
            or type(review) is not dict or review.keys() != REVIEW_KEYS):
        return "invalid", "invalid_manifest"

    try:
        check_project(entry["project"])
    except ValueError:
        return "invalid", "invalid_manifest"
    if (not _is_repo(audience["repository"])
            or not _is_digest(references["service_digest"])
            or not _valid_vault(references["vault"])):
        return "invalid", "invalid_manifest"

    entry_boundary = (
        entry["project"],
        audience["repository"],
        references["service_digest"],
        references["vault"],
    )
    if entry_boundary != boundary:
        return "mismatch", "manifest_scope_mismatch"

    requires = audience["requires"]
    issue = audience["issue"]
    capability = audience["capability"]
    if (not _valid_tag(audience["topic"])
            or type(requires) is not list or not (1 <= len(requires) <= 8)
            or not all(_valid_tag(tag) for tag in requires)
            or len(set(requires)) != len(requires)
            or requires != sorted(requires)
            or (issue is not None and (type(issue) is not str or not ISSUE.fullmatch(issue)))
            or (capability is not None and not _valid_tag(capability))
            or (issue is not None and capability is not None)):
        return "invalid", "invalid_manifest"

    if (type(references["handoff"]) is not str
            or not HANDOFF_REF.fullmatch(references["handoff"])
            or not _is_digest(references["evidence"])
            or not _is_digest(references["record_digest"])):
        return "invalid", "invalid_manifest"

    expected_id = entry_id(
        entry["project"], references["service_digest"], references["vault"],
        audience["repository"], references["evidence"],
    )
    if entry["id"] != expected_id:
        return "invalid", "invalid_manifest"

    if (type(entry["revision"]) is not str or not COMMIT.fullmatch(entry["revision"])
            or not _is_expires(entry["expires"])):
        return "invalid", "invalid_manifest"

    if (review["decision"] != "approve"
            or not all(_is_digest(review[k]) for k in (
                "reviewer_digest", "proposal_digest", "export_digest",
                "assessment", "accepted_issue", "attempt"))):
        return "invalid", "invalid_manifest"

    return "ok", None


def validate_manifest(data, access):
    """Validate a decoded manifest dict against schema and `access` boundary.

    Returns (entries_by_id, error_result).
    """
    if type(data) is not dict or data.keys() != MANIFEST_KEYS:
        return None, ExportResult("unknown", "invalid_manifest")
    if data["kind"] != MANIFEST_KIND or type(data["version"]) is not int or data["version"] != 1:
        return None, ExportResult("unknown", "invalid_manifest")
    try:
        check_project(data["project"])
    except ValueError:
        return None, ExportResult("unknown", "invalid_manifest")
    if (not _is_repo(data["repository"])
            or not _is_digest(data["service_digest"])
            or not _valid_vault(data["vault"])
            or type(data["entries"]) is not list):
        return None, ExportResult("unknown", "invalid_manifest")

    boundary = (access.project, access.repository, sha256(access.server), access.vault)
    manifest_boundary = (data["project"], data["repository"], data["service_digest"], data["vault"])
    if manifest_boundary != boundary:
        return None, ExportResult("withheld", "manifest_scope_mismatch")

    by_id, seen_evidence, seen_handoff, seen_topics = {}, set(), set(), set()
    for entry in data["entries"]:
        state, reason = _validate_entry(entry, boundary)
        if state == "mismatch":
            return None, ExportResult("withheld", reason)
        if state != "ok":
            return None, ExportResult("unknown", reason)
        eid = entry["id"]
        evidence = entry["references"]["evidence"]
        handoff = entry["references"]["handoff"]
        topic = entry["audience"]["topic"]
        if (eid in by_id or evidence in seen_evidence
                or handoff in seen_handoff or topic in seen_topics):
            return None, ExportResult("unknown", "invalid_manifest")
        by_id[eid] = entry
        seen_evidence.add(evidence)
        seen_handoff.add(handoff)
        seen_topics.add(topic)
    return by_id, None


def _load_existing(existing, access):
    """Load and validate an existing manifest from a path or dict.

    Returns (state, entries_by_id, error_result) where state is "absent" or "present".
    """
    if existing is None:
        return "absent", {}, None
    if isinstance(existing, (str, Path)):
        path = Path(existing)
        if path.is_symlink():
            return None, None, ExportResult("unknown", "invalid_manifest")
        try:
            with open(path, encoding="utf-8") as stream:
                mode = os.fstat(stream.fileno()).st_mode
                if not stat.S_ISREG(mode):
                    return None, None, ExportResult("unknown", "invalid_manifest")
                data = decode(stream.read())
        except FileNotFoundError:
            return "absent", {}, None
        except (OSError, ValueError):
            return None, None, ExportResult("unknown", "invalid_manifest")
    elif type(existing) is dict:
        data = existing
    else:
        return None, None, ExportResult("unknown", "invalid_manifest")

    entries, error = validate_manifest(data, access)
    if error is not None:
        return None, None, error
    return "present", entries, None


def _build_entry(result, access, decisions, narrow, now):
    """Turn one approved `propose` result into a minimal revision-bound entry.

    Returns (state, payload):
    - ("entry", entry_dict)
    - ("expired", evidence_id)
    - ("withheld", reason)
    - ("unknown", reason)
    """
    try:
        preview = decode(result.preview)
    except (TypeError, ValueError):
        return "unknown", "invalid_proposal"
    if (type(preview) is not dict
            or not _is_digest(result.digest)
            or sha256(preview) != result.digest
            or preview.get("kind") != "brief-proposal-v1"):
        return "unknown", "invalid_proposal"

    service_digest = sha256(access.server)
    if (preview.get("project") != access.project
            or preview.get("repository") != access.repository
            or preview.get("service_digest") != service_digest
            or preview.get("vault") != access.vault):
        return "withheld", "scope_mismatch"

    evidence = preview.get("evidence")
    handoff = preview.get("handoff")
    revision = preview.get("revision")
    record_digest = preview.get("record_digest")
    export_digest = preview.get("export_digest")
    assessment = preview.get("assessment")
    accepted_issue = preview.get("accepted_issue")
    attempt = preview.get("attempt")
    if (not all(_is_digest(v) for v in (
            evidence, record_digest, export_digest, assessment, accepted_issue, attempt))
            or type(handoff) is not str or not HANDOFF_REF.fullmatch(handoff)
            or type(revision) is not str or not COMMIT.fullmatch(revision)):
        return "withheld", "non_opaque_reference"

    content = preview.get("content")
    topic = content.get("topic") if type(content) is dict else None
    if not _valid_tag(topic):
        return "withheld", "ambiguous_scope"

    raw_scope = preview.get("scope")
    if (type(raw_scope) is not dict
            or raw_scope.keys() != {"requires", "expires", "issue", "capability"}
            or type(raw_scope["requires"]) is not list):
        return "withheld", "ambiguous_scope"
    approved_scope = Scope(
        tuple(raw_scope["requires"]),
        raw_scope["expires"],
        raw_scope["issue"],
        raw_scope["capability"],
    )
    if (not approved_scope.valid()
            or not all(_valid_tag(tag) for tag in approved_scope.requires)
            or (approved_scope.capability is not None
                and not _valid_tag(approved_scope.capability))):
        return "withheld", "ambiguous_scope"

    effective = approved_scope
    if narrow is not None and topic in narrow:
        problem = _check_narrowing(approved_scope, narrow[topic])
        if problem is not None:
            return "withheld", problem
        effective = narrow[topic]

    if now >= effective.expires:
        return "expired", evidence

    review = decisions.get(evidence)
    if (type(review) is not Review
            or review.decision != "approve"
            or review.digest != result.digest
            or type(review.reviewer) is not str):
        return "withheld", "invalid_review"
    try:
        reviewer_digest = opaque(access.project, review.reviewer)
    except ValueError:
        return "withheld", "invalid_review"

    entry = dict(
        id=entry_id(access.project, service_digest, access.vault, access.repository, evidence),
        kind=ENTRY_KIND,
        project=access.project,
        audience=dict(
            repository=access.repository,
            topic=topic,
            requires=sorted(effective.requires),
            issue=effective.issue,
            capability=effective.capability,
        ),
        references=dict(
            service_digest=service_digest,
            vault=access.vault,
            handoff=handoff,
            evidence=evidence,
            record_digest=record_digest,
        ),
        revision=revision,
        expires=effective.expires,
        review=dict(
            decision="approve",
            reviewer_digest=reviewer_digest,
            proposal_digest=result.digest,
            export_digest=export_digest,
            assessment=assessment,
            accepted_issue=accepted_issue,
            attempt=attempt,
        ),
    )
    return "entry", entry


def _summary_for_diff(entry):
    return dict(
        audience=entry["audience"],
        revision=entry["revision"],
        expires=entry["expires"],
        proposal_digest=entry["review"]["proposal_digest"],
        record_digest=entry["references"]["record_digest"],
    )


def _removal_reason(entry, *, now, pending_by_evidence, expired_evidence, decisions,
                    withheld_reasons):
    evidence = entry["references"]["evidence"]
    if now >= entry["expires"] or evidence in expired_evidence:
        return "expired"
    if evidence in pending_by_evidence:
        reasons = pending_by_evidence[evidence]
        if reasons == {"review_required"} and evidence not in decisions:
            return "withdrawn"
        if len(reasons) == 1:
            return next(iter(reasons))
        return "review_mismatch"
    if len(withheld_reasons) == 1:
        return next(iter(withheld_reasons))
    if withheld_reasons:
        return "withheld"
    if evidence not in decisions:
        return "withdrawn"
    return "not_eligible"


def _build_diff(existing_state, existing_by_id, proposed_by_id, *, now,
                pending_by_evidence, expired_evidence, decisions, withheld_reasons):
    added, updated, removed, unchanged = [], [], [], []
    for eid in sorted(proposed_by_id):
        entry = proposed_by_id[eid]
        if eid not in existing_by_id:
            added.append(dict(
                id=eid,
                topic=entry["audience"]["topic"],
                handoff=entry["references"]["handoff"],
                revision=entry["revision"],
                expires=entry["expires"],
                audience=entry["audience"],
            ))
        elif existing_by_id[eid] == entry:
            unchanged.append(eid)
        else:
            old = existing_by_id[eid]
            changed_fields = [k for k in sorted(ENTRY_KEYS) if old[k] != entry[k]]
            updated.append(dict(
                id=eid,
                topic=entry["audience"]["topic"],
                handoff=entry["references"]["handoff"],
                changed_fields=changed_fields,
                before=_summary_for_diff(old),
                after=_summary_for_diff(entry),
            ))
    for eid in sorted(existing_by_id):
        if eid in proposed_by_id:
            continue
        old = existing_by_id[eid]
        removed.append(dict(
            id=eid,
            topic=old["audience"]["topic"],
            handoff=old["references"]["handoff"],
            revision=old["revision"],
            expires=old["expires"],
            reason=_removal_reason(
                old, now=now, pending_by_evidence=pending_by_evidence,
                expired_evidence=expired_evidence, decisions=decisions,
                withheld_reasons=withheld_reasons,
            ),
        ))
    return dict(
        existing_manifest=existing_state,
        changed=bool(added or updated or removed),
        added=added,
        updated=updated,
        removed=removed,
        unchanged=unchanged,
    )


def _write_private(path, manifest):
    """Write canonical ASCII JSON atomically with owner-only 0600 permissions."""
    target = Path(path)
    if target.is_symlink():
        raise OSError("refusing to replace symlink")
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(manifest, sort_keys=True, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".brief-manifest-", suffix=".tmp", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def export_briefings(path, *, access, now, records, support, rules, decisions,
                     existing=None, narrow=None, write_to=None):
    """Build a revision-bound manifest and preview diff from `propose` results.

    Preserves access boundaries by validating `access` before reading any file.
    Distinguishes missing data (`unknown`) from negative results (`withheld`).
    Writes nothing unless `write_to` is explicitly provided and status is `ok`.
    """
    access_error = _check_access(access)
    if access_error is not None:
        return access_error
    if any(value is None for value in (records, support, rules, decisions)):
        return ExportResult("unknown", "inventory_missing")
    if type(now) is not int or not (0 < now <= policy.MAX_INT):
        return ExportResult("unknown", "unavailable")

    narrow_error = _validate_narrow_map(rules, narrow)
    if narrow_error is not None:
        return narrow_error

    # Always validate both the diff baseline and any distinct write target before
    # reading the audit export or modifying disk state.
    baseline = existing
    if baseline is None and write_to is not None:
        baseline = Path(write_to)

    existing_state, existing_by_id, existing_error = _load_existing(baseline, access)
    if existing_error is not None:
        return existing_error

    target_state = existing_state
    if write_to is not None and (
            not isinstance(baseline, (str, Path)) or Path(write_to) != Path(baseline)):
        target_state, _, target_error = _load_existing(Path(write_to), access)
        if target_error is not None:
            return target_error

    results = propose(
        path, access=access, now=now, records=records,
        support=support, rules=rules, decisions=decisions,
    )
    global_unknowns = {
        "access_unknown", "inventory_missing", "unavailable", "no_linked_handoffs",
    }
    global_withheld = {"denied", "fixture", "invalid_repository"}
    if len(results) == 1:
        only = results[0]
        if only.status == "unknown" and only.reason in global_unknowns:
            return ExportResult("unknown", only.reason, outcomes=((only.status, only.reason),))
        if only.status == "withheld" and only.reason in global_withheld:
            return ExportResult("withheld", only.reason, outcomes=((only.status, only.reason),))

    proposed_by_id = {}
    seen_evidence, seen_handoff, seen_topics = set(), set(), set()
    pending_by_evidence, expired_evidence = {}, set()
    withheld_reasons, unknown_reasons, outcomes = set(), [], []

    for res in results:
        if res.status == "approved":
            state, payload = _build_entry(res, access, decisions, narrow, now)
            if state == "entry":
                entry = payload
                eid = entry["id"]
                evidence = entry["references"]["evidence"]
                handoff = entry["references"]["handoff"]
                topic = entry["audience"]["topic"]
                if (eid in proposed_by_id or evidence in seen_evidence
                        or handoff in seen_handoff or topic in seen_topics):
                    return ExportResult(
                        "withheld", "ambiguous_scope",
                        outcomes=tuple(outcomes + [("withheld", "ambiguous_scope")]),
                    )
                proposed_by_id[eid] = entry
                seen_evidence.add(evidence)
                seen_handoff.add(handoff)
                seen_topics.add(topic)
                outcomes.append(("approved", "exported"))
            elif state == "expired":
                expired_evidence.add(payload)
                withheld_reasons.add("expired")
                outcomes.append(("withheld", "expired"))
            elif state == "withheld":
                return ExportResult(
                    "withheld", payload,
                    outcomes=tuple(outcomes + [("withheld", payload)]),
                )
            else:
                unknown_reasons.append(payload)
                outcomes.append(("unknown", payload))
        elif res.status == "pending":
            outcomes.append((res.status, res.reason))
            try:
                preview = decode(res.preview)
                ev = preview.get("evidence")
                if _is_digest(ev):
                    pending_by_evidence.setdefault(ev, set()).add(res.reason)
            except (TypeError, ValueError):
                pass
        elif res.status == "withheld":
            withheld_reasons.add(res.reason)
            outcomes.append((res.status, res.reason))
        else:
            unknown_reasons.append(res.reason)
            outcomes.append((res.status, res.reason))

    # Missing data must never masquerade as a negative removal or empty manifest.
    if unknown_reasons:
        if not proposed_by_id and not existing_by_id:
            return ExportResult("unknown", unknown_reasons[0], outcomes=tuple(outcomes))
        if not proposed_by_id and not pending_by_evidence and not withheld_reasons:
            return ExportResult("unknown", unknown_reasons[0], outcomes=tuple(outcomes))
        for eid, old in existing_by_id.items():
            if eid in proposed_by_id:
                continue
            ev = old["references"]["evidence"]
            explained = (
                now >= old["expires"]
                or ev in expired_evidence
                or ev in pending_by_evidence
            )
            if not explained:
                return ExportResult("unknown", unknown_reasons[0], outcomes=tuple(outcomes))

    manifest = dict(
        kind=MANIFEST_KIND,
        version=1,
        project=access.project,
        repository=access.repository,
        service_digest=sha256(access.server),
        vault=access.vault,
        entries=[proposed_by_id[eid] for eid in sorted(proposed_by_id)],
    )
    diff = _build_diff(
        existing_state, existing_by_id, proposed_by_id,
        now=now, pending_by_evidence=pending_by_evidence,
        expired_evidence=expired_evidence, decisions=decisions,
        withheld_reasons=withheld_reasons,
    )

    wrote = False
    if write_to is not None:
        if diff["changed"] or target_state == "absent":
            try:
                _write_private(write_to, manifest)
                wrote = True
            except OSError:
                return ExportResult("unknown", "write_failed", outcomes=tuple(outcomes))

    reason = "exported" if proposed_by_id else "no_eligible_entries"
    return ExportResult("ok", reason, manifest=manifest, diff=diff,
                        outcomes=tuple(outcomes), wrote=wrote)


# Request serialization/deserialization for the local CLI command.

def _parse_scope(raw):
    if type(raw) is not dict or raw.keys() != {"requires", "expires", "issue", "capability"}:
        raise ValueError("invalid scope")
    if type(raw["requires"]) is not list:
        raise ValueError("invalid scope")
    return Scope(tuple(raw["requires"]), raw["expires"], raw["issue"], raw["capability"])


def _parse_context(raw):
    if raw is None:
        return None
    keys = {
        "repository", "issue", "run", "attempt", "revision", "actor",
        "vault", "directory", "owners", "approvers", "sources",
    }
    if type(raw) is not dict or raw.keys() != keys:
        return None
    if (type(raw["owners"]) is not list or type(raw["approvers"]) is not list
            or type(raw["sources"]) is not dict):
        return None
    sources = {}
    source_keys = {
        "origin", "author", "repository", "digest",
        "shared", "conversation", "revision", "decision",
    }
    for name, src in raw["sources"].items():
        if type(name) is not str or type(src) is not dict or src.keys() != source_keys:
            return None
        try:
            sources[name] = policy.Source(**src)
        except (TypeError, ValueError):
            return None
    try:
        return policy.Context(
            raw["repository"], raw["issue"], raw["run"], raw["attempt"],
            raw["revision"], raw["actor"], raw["vault"], raw["directory"],
            frozenset(raw["owners"]), frozenset(raw["approvers"]), sources,
        )
    except (TypeError, ValueError):
        return None


def serialize_request(*, export_path, access, now, records, support, rules, decisions, narrow=None):
    """Serialize launcher inputs into a local private JSON export request."""
    def dump_scope(scope):
        return dict(requires=list(scope.requires), expires=scope.expires,
                    issue=scope.issue, capability=scope.capability)

    def dump_record(saved):
        approval = json.loads(saved.record.content)["approval"]
        return dict(server=saved.server, approval=approval, candidate=saved.candidate)

    def dump_context(ctx):
        if ctx is None:
            return None
        return dict(
            repository=ctx.repository, issue=ctx.issue, run=ctx.run, attempt=ctx.attempt,
            revision=ctx.revision, actor=ctx.actor, vault=ctx.vault, directory=ctx.directory,
            owners=sorted(ctx.owners), approvers=sorted(ctx.approvers),
            sources={k: asdict(v) for k, v in ctx.sources.items()},
        )

    def dump_support(facts):
        if type(facts) is not Support:
            return None
        return dict(
            at_use=facts.at_use,
            control=facts.control,
            current=facts.current,
            conflicted=facts.conflicted,
            context=dump_context(facts.context),
        )

    def dump_review(rev):
        return dict(reviewer=rev.reviewer, decision=rev.decision, digest=rev.digest)

    data = dict(
        kind=REQUEST_KIND,
        version=1,
        export_path=str(export_path),
        now=now,
        access=dict(
            authorized=access.authorized, project=access.project,
            repository=access.repository, server=access.server, vault=access.vault,
        ),
        records=None if records is None else [dump_record(s) for s in records],
        support=None if support is None else {k: dump_support(v) for k, v in support.items()},
        rules=None if rules is None else {k: dump_scope(v) for k, v in rules.items()},
        decisions=None if decisions is None else {
            k: dump_review(v) for k, v in decisions.items()
        },
    )
    if narrow is not None:
        data["narrow"] = {k: dump_scope(v) for k, v in narrow.items()}
    return data


def _load_request(request_path):
    """Load and decode a local JSON export request without touching other files."""
    path = Path(request_path)
    try:
        with open(path, encoding="utf-8") as stream:
            data = decode(stream.read())
    except (OSError, ValueError):
        return None, ExportResult("unknown", "invalid_request")

    required = {
        "kind", "version", "export_path", "now", "access",
        "records", "support", "rules", "decisions",
    }
    if (type(data) is not dict
            or not (required <= data.keys() <= required | {"narrow"})
            or data["kind"] != REQUEST_KIND
            or type(data["version"]) is not int or data["version"] != 1
            or type(data["export_path"]) is not str or not data["export_path"]):
        return None, ExportResult("unknown", "invalid_request")

    raw_access = data["access"]
    access_keys = {"authorized", "project", "repository", "server", "vault"}
    if type(raw_access) is not dict or raw_access.keys() != access_keys:
        return None, ExportResult("unknown", "access_unknown")
    access = Access(
        raw_access["authorized"], raw_access["project"], raw_access["repository"],
        raw_access["server"], raw_access["vault"],
    )
    access_error = _check_access(access)
    if access_error is not None:
        return None, access_error

    export_path = Path(data["export_path"])
    if not export_path.is_absolute():
        export_path = path.parent / export_path

    if any(data[k] is None for k in ("records", "support", "rules", "decisions")):
        return None, ExportResult("unknown", "inventory_missing")

    try:
        if (type(data["records"]) is not list or type(data["support"]) is not dict
                or type(data["rules"]) is not dict or type(data["decisions"]) is not dict):
            raise ValueError("invalid collection")

        records = []
        for item in data["records"]:
            if type(item) is not dict or "server" not in item or "candidate" not in item:
                raise ValueError("invalid record")
            if item.keys() == {"server", "digest", "candidate"}:
                if not _is_digest(item["digest"]):
                    raise ValueError("invalid digest")
                digest = item["digest"]
            elif item.keys() == {"server", "approval", "candidate"}:
                if type(item["approval"]) is not str or not APPROVAL.fullmatch(item["approval"]):
                    raise ValueError("invalid approval")
                digest = item["approval"][9:] + "0" * 32
            else:
                raise ValueError("invalid record")
            if type(item["server"]) is not str or type(item["candidate"]) is not dict:
                raise ValueError("invalid record")
            records.append(located(build(item["candidate"], digest), item["server"]))

        support = {}
        support_keys = {"at_use", "control", "current", "conflicted", "context"}
        for name, item in data["support"].items():
            if type(name) is not str:
                raise ValueError("invalid support key")
            if type(item) is not dict or item.keys() != support_keys:
                support[name] = item
                continue
            support[name] = Support(
                item["at_use"], _parse_context(item["context"]),
                item["control"], item["current"], item["conflicted"],
            )

        rules = {}
        for topic, raw_scope in data["rules"].items():
            if type(topic) is not str:
                raise ValueError("invalid rule topic")
            rules[topic] = _parse_scope(raw_scope)

        decisions = {}
        for name, raw_rev in data["decisions"].items():
            if type(name) is not str:
                raise ValueError("invalid decision key")
            if (type(raw_rev) is not dict
                    or raw_rev.keys() != {"reviewer", "decision", "digest"}):
                decisions[name] = raw_rev
                continue
            decisions[name] = Review(raw_rev["reviewer"], raw_rev["decision"], raw_rev["digest"])

        narrow = None
        if "narrow" in data and data["narrow"] is not None:
            if type(data["narrow"]) is not dict:
                return None, ExportResult("withheld", "ambiguous_scope")
            narrow = {}
            for topic, raw_scope in data["narrow"].items():
                if type(topic) is not str:
                    return None, ExportResult("withheld", "ambiguous_scope")
                try:
                    narrow[topic] = _parse_scope(raw_scope)
                except ValueError:
                    return None, ExportResult("withheld", "ambiguous_scope")
    except (KeyError, TypeError, ValueError):
        return None, ExportResult("unknown", "invalid_request")

    return dict(
        path=export_path, access=access, now=data["now"],
        records=tuple(records), support=support, rules=rules,
        decisions=decisions, narrow=narrow,
    ), None


def _apply_cli_narrow(args, parsed):
    """Overlay explicit CLI narrowing flags onto the parsed request."""
    has_flag = any((
        args.narrow_topic is not None,
        bool(args.require),
        args.capability is not None,
        args.issue is not None,
        args.expires is not None,
    ))
    if not has_flag:
        return parsed["narrow"], None
    if not args.narrow_topic or args.narrow_topic not in parsed["rules"]:
        return None, ExportResult("withheld", "ambiguous_scope")
    base = parsed["rules"][args.narrow_topic]
    if args.narrow_topic in (parsed["narrow"] or {}):
        base = parsed["narrow"][args.narrow_topic]
    if args.capability is not None and args.issue is not None:
        return None, ExportResult("withheld", "ambiguous_scope")
    requires = tuple(args.require) if args.require else base.requires
    expires = args.expires if args.expires is not None else base.expires
    issue = args.issue if args.issue is not None else (
        None if args.capability is not None else base.issue)
    capability = args.capability if args.capability is not None else (
        None if args.issue is not None else base.capability)
    narrow = dict(parsed["narrow"] or {})
    narrow[args.narrow_topic] = Scope(requires, expires, issue=issue, capability=capability)
    return narrow, None


def demo(folder):
    """Run an offline synthetic round trip through review, export, diff and removal."""
    from integrations.exograph.brief_candidates.__main__ import ACCESS, example

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path, args = example(folder)
    name = next(iter(args["support"]))
    pending, = propose(path, **args)
    args["decisions"][name] = Review("reviewer", "approve", pending.digest)
    manifest_path = folder / "manifest.json"

    def show(case, res):
        summary = dict(
            case=case, status=res.status, reason=res.reason, wrote=res.wrote,
            entries=len(res.manifest["entries"]) if res.manifest else None,
            changed=res.diff["changed"] if res.diff else None,
        )
        print(json.dumps(summary))
        return res

    show("preview_initial", export_briefings(path, **args, existing=manifest_path))
    show("write_initial", export_briefings(path, **args, existing=manifest_path,
                                           write_to=manifest_path))
    show("replay_idempotent", export_briefings(path, **args, existing=manifest_path))

    narrow = {"buffer": Scope(("batch-export", "nested"), expires=15, capability="streaming")}
    show("narrower_audience", export_briefings(path, **args, existing=manifest_path,
                                               narrow=narrow))

    widened = {"buffer": Scope(("batch-export",), expires=20, capability=None)}
    show("widened_rejected", export_briefings(path, **args, existing=manifest_path,
                                              narrow=widened))

    moved_facts = replace(
        args["support"][name],
        context=replace(args["support"][name].context, revision="cd" * 20),
    )
    show("changed_revision", export_briefings(
        path, **dict(args, support={name: moved_facts}), existing=manifest_path))

    show("withdrawn_approval", export_briefings(
        path, **dict(args, decisions={}), existing=manifest_path))

    show("expired_approval", export_briefings(
        path, **dict(args, now=20), existing=manifest_path))

    show("cross_project_denied", export_briefings(
        path, **dict(args, access=replace(ACCESS, project="p2")), existing=manifest_path))


def _add_common_args(parser, *, require_manifest=False):
    parser.add_argument("--input", required=True, help="local private JSON export request")
    parser.add_argument("--manifest", required=require_manifest,
                        help="local manifest JSON path to diff against (and write with 'write')")
    parser.add_argument("--narrow-topic", default=None, help="topic to narrow at export time")
    parser.add_argument("--require", action="append", default=[],
                        help="required applicability tag (repeatable)")
    parser.add_argument("--capability", default=None, help="narrow audience to one capability tag")
    parser.add_argument("--issue", default=None, help="narrow audience to one decimal issue")
    parser.add_argument("--expires", type=int, default=None, help="earlier exclusive expiry minute")


def main(arguments=None):
    parser = argparse.ArgumentParser(
        prog="python3 -m integrations.exograph.brief_candidates.export",
        description="Preview or write a revision-bound briefing manifest.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    _add_common_args(commands.add_parser("preview", help="idempotent read-only preview diff"),
                     require_manifest=False)
    _add_common_args(commands.add_parser("write", help="explicitly write local manifest file"),
                     require_manifest=True)
    commands.add_parser("demo", help="run offline synthetic round-trip demo in a temp directory")

    args = parser.parse_args(arguments)
    if args.command == "demo":
        with tempfile.TemporaryDirectory() as directory:
            demo(Path(directory))
        return 0

    parsed, error = _load_request(args.input)
    if error is None:
        narrow, error = _apply_cli_narrow(args, parsed)
    if error is None:
        manifest_path = Path(args.manifest) if args.manifest else None
        result = export_briefings(
            parsed["path"],
            access=parsed["access"],
            now=parsed["now"],
            records=parsed["records"],
            support=parsed["support"],
            rules=parsed["rules"],
            decisions=parsed["decisions"],
            existing=manifest_path,
            narrow=narrow,
            write_to=manifest_path if args.command == "write" else None,
        )
    else:
        result = error

    print(json.dumps(result.to_dict(), sort_keys=True))
    if result.status == "ok":
        return 0
    return 1 if result.status == "withheld" else 2


if __name__ == "__main__":
    sys.exit(main())
