"""Input validation and native upstream module adapters (offline, read-only)."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from metrics.check_pressure import pressure
from metrics.ci_usage.ci_usage import ExportError
from metrics.review_yield import report as review_yield
from metrics.scorecard import scorecard
from metrics.timeline import timeline
from metrics.verified import report as verified

MINUTE_MS = timeline.MINUTE
STAMP_RE = re.compile(r"2\d{3}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
ISO_UTC_RE = re.compile(r"2\d{3}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|\+00:00)")
OPAQUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/#:-]{0,79}")
SHA_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
DISPOSITIONS = ("in_progress", "abandoned")
MANIFEST_FIELDS = {"cohort_id", "origin", "as_of", "issues", "inputs"}
ISSUE_FIELDS = {
    "issue",
    "repository",
    "github_issue",
    "timeline_issue",
    "review_issue",
    "disposition",
    "abandoned_at",
    "revisions",
}
REVISION_FIELDS = {
    "revision",
    "pr",
    "head_sha",
    "review_issue",
    "span_ids",
    "attempts",
    "changes",
    "triggered_by_review",
}
TRIGGER_FIELDS = {"finding_id", "round", "event"}
INTERVAL_FIELDS = {
    "id",
    "issue",
    "stage",
    "start_ms",
    "end_ms",
    "running",
    "revision",
    "pr",
    "attempt",
    "change",
}


class ConstraintError(ValueError):
    """Static validation error safe to display without echoing untrusted input."""


def require(condition, message):
    if not condition:
        raise ConstraintError(message)


def is_int(value):
    return type(value) is int


def check_opaque(value, field, pattern=OPAQUE_RE):
    require(
        isinstance(value, str)
        and pattern.fullmatch(value) is not None
        and "://" not in value
        and ".." not in value,
        f"invalid opaque identifier in {field}",
    )
    return value


def parse_utc(value, field):
    require(
        isinstance(value, str) and STAMP_RE.fullmatch(value) is not None,
        f"invalid UTC timestamp in {field}",
    )
    try:
        dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ConstraintError(f"invalid calendar timestamp in {field}") from None
    return dt.replace(tzinfo=timezone.utc)


def parse_iso_utc(value, field):
    """Accept Z or +00:00 whole-second UTC timestamps (as emitted by check_pressure)."""
    require(
        isinstance(value, str) and ISO_UTC_RE.fullmatch(value) is not None,
        f"invalid ISO UTC timestamp in {field}",
    )
    normalized = value[:-6] + "Z" if value.endswith("+00:00") else value
    return parse_utc(normalized, field)


def utc_to_ms(stamp, origin_dt, field, *, allow_offset=False):
    dt = parse_iso_utc(stamp, field) if allow_offset else parse_utc(stamp, field)
    delta = dt - origin_dt
    ms = int(delta.total_seconds()) * 1000
    require(ms >= 0, f"timestamp precedes cohort origin in {field}")
    return ms


def ms_to_utc(ms, origin_dt):
    if ms is None or origin_dt is None:
        return None
    seconds, rem = divmod(ms, 1000)
    dt = datetime.fromtimestamp(origin_dt.timestamp() + seconds, tz=timezone.utc)
    if rem:
        return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{rem:03d}Z"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def unique_object_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def load_json(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
        return json.loads(text, object_pairs_hook=unique_object_pairs)
    except ConstraintError:
        raise
    except (OSError, ValueError, RecursionError) as error:
        raise ConstraintError("unreadable or invalid JSON file") from error


def load_jsonl(path):
    rows = []
    try:
        with Path(path).open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    rows.append(json.loads(line, object_pairs_hook=unique_object_pairs))
    except ConstraintError:
        raise
    except (OSError, ValueError, RecursionError) as error:
        raise ConstraintError("unreadable or invalid JSONL file") from error
    return rows


def validate_manifest(data):
    """Validate and normalize a local cohort join manifest."""
    require(isinstance(data, dict), "manifest must be a JSON object")
    require(set(data) <= MANIFEST_FIELDS, "manifest contains unexpected fields")
    cohort_id = check_opaque(data.get("cohort_id"), "cohort_id")
    origin_str = data.get("origin")
    origin_dt = parse_utc(origin_str, "origin")
    as_of_str = data.get("as_of")
    as_of_ms = None
    if as_of_str is not None:
        as_of_ms = utc_to_ms(as_of_str, origin_dt, "as_of")
        require(as_of_ms > 0, "cohort as_of must be after origin")

    raw_issues = data.get("issues")
    require(isinstance(raw_issues, list) and len(raw_issues) > 0, "manifest requires nonempty issues list")

    issues = []
    seen_issues = set()
    seen_github = set()
    seen_timeline = set()
    seen_pr_sha = set()
    seen_reviews = set()
    for item in raw_issues:
        require(isinstance(item, dict), "each cohort issue must be a JSON object")
        require(set(item) <= ISSUE_FIELDS, "cohort issue contains unexpected fields")
        name = check_opaque(item.get("issue"), "issue")
        require(name not in seen_issues, "duplicate issue in cohort manifest")
        seen_issues.add(name)

        repo = item.get("repository")
        if repo is not None:
            check_opaque(repo, "repository")

        gh_issue = item.get("github_issue")
        if gh_issue is not None:
            require(is_int(gh_issue) and gh_issue > 0, "github_issue must be a positive integer")
            require(repo is not None, "github_issue requires repository")
            gh_key = (repo, gh_issue)
            require(gh_key not in seen_github, "duplicate repository/github_issue in cohort manifest")
            seen_github.add(gh_key)

        if "timeline_issue" in item:
            tl_issue = item["timeline_issue"]
            if tl_issue is not None:
                check_opaque(tl_issue, "timeline_issue")
        else:
            tl_issue = name
        if tl_issue is not None:
            require(tl_issue not in seen_timeline, "duplicate timeline_issue in cohort manifest")
            seen_timeline.add(tl_issue)

        if "review_issue" in item:
            ry_issue = item["review_issue"]
            if ry_issue is not None:
                check_opaque(ry_issue, "review_issue")
        else:
            ry_issue = name

        disposition = item.get("disposition")
        if disposition is not None:
            require(disposition in DISPOSITIONS, "invalid issue disposition")

        abandoned_at = item.get("abandoned_at")
        abandoned_ms = None
        if abandoned_at is not None:
            require(disposition == "abandoned", "abandoned_at requires disposition 'abandoned'")
            abandoned_ms = utc_to_ms(abandoned_at, origin_dt, "abandoned_at")
            if as_of_ms is not None:
                require(abandoned_ms <= as_of_ms, "abandoned_at exceeds cohort as_of")

        raw_revs = item.get("revisions", [])
        require(isinstance(raw_revs, list), "revisions must be a list")
        revisions = []
        seen_revs = set()
        seen_spans = set()
        for rev in raw_revs:
            require(isinstance(rev, dict), "each revision must be a JSON object")
            require(set(rev) <= REVISION_FIELDS, "revision contains unexpected fields")
            rev_id = check_opaque(rev.get("revision"), "revision")
            require(rev_id not in seen_revs, "duplicate revision in issue")
            seen_revs.add(rev_id)

            pr = rev.get("pr")
            if pr is not None:
                require(is_int(pr) and pr > 0, "pr must be a positive integer")

            head_sha = rev.get("head_sha")
            if head_sha is not None:
                check_opaque(head_sha, "head_sha", SHA_RE)

            if repo is not None and pr is not None and head_sha is not None:
                pr_sha = (repo, pr, head_sha)
                require(pr_sha not in seen_pr_sha, "duplicate repository/pr/head_sha across revisions")
                seen_pr_sha.add(pr_sha)

            rev_ry_issue = rev.get("review_issue", ry_issue)
            if rev_ry_issue is not None:
                check_opaque(rev_ry_issue, "revision review_issue")
                pair = (rev_ry_issue, rev_id)
                require(pair not in seen_reviews, "duplicate review issue/revision across cohort")
                seen_reviews.add(pair)

            span_ids = rev.get("span_ids", [])
            require(isinstance(span_ids, list), "span_ids must be a list")
            norm_spans = []
            for sid in span_ids:
                check_opaque(sid, "span_id")
                require(sid not in seen_spans, "duplicate span_id across revisions of one issue")
                seen_spans.add(sid)
                norm_spans.append(sid)

            attempts = rev.get("attempts", [])
            require(isinstance(attempts, list), "attempts must be a list")
            norm_attempts = [check_opaque(att, "attempt") for att in attempts]

            changes = rev.get("changes", [])
            require(isinstance(changes, list), "changes must be a list")
            norm_changes = [check_opaque(ch, "change") for ch in changes]

            trigger = rev.get("triggered_by_review")
            norm_trigger = None
            if trigger is not None:
                require(isinstance(trigger, dict), "triggered_by_review must be a JSON object")
                require(set(trigger) <= TRIGGER_FIELDS, "triggered_by_review has unexpected fields")
                fid = check_opaque(trigger.get("finding_id"), "triggered_by_review.finding_id")
                rnd = trigger.get("round")
                require(is_int(rnd) and rnd >= 1, "triggered_by_review.round must be a positive integer")
                evt = trigger.get("event")
                if evt is not None:
                    check_opaque(evt, "triggered_by_review.event")
                norm_trigger = dict(finding_id=fid, round=rnd, event=evt)

            revisions.append(dict(
                revision=rev_id,
                pr=pr,
                head_sha=head_sha,
                review_issue=rev_ry_issue,
                span_ids=norm_spans,
                attempts=norm_attempts,
                changes=norm_changes,
                triggered_by_review=norm_trigger,
            ))

        issues.append(dict(
            issue=name,
            repository=repo,
            github_issue=gh_issue,
            timeline_issue=tl_issue,
            review_issue=ry_issue,
            disposition=disposition,
            abandoned_at=abandoned_at,
            abandoned_ms=abandoned_ms,
            revisions=revisions,
        ))

    return dict(
        cohort_id=cohort_id,
        origin=origin_str,
        origin_dt=origin_dt,
        as_of=as_of_str,
        as_of_ms=as_of_ms,
        issues=issues,
    )


def validate_intervals(rows):
    """Validate explicit pre-extracted intervals."""
    if rows is None:
        return None
    require(isinstance(rows, list), "intervals must be a list")
    normalized = []
    seen_ids = set()
    for row in rows:
        require(isinstance(row, dict), "each interval must be a JSON object")
        require(set(row) <= INTERVAL_FIELDS, "interval contains unexpected fields")
        iid = row.get("id")
        if iid != timeline.FROM_EVENTS:
            check_opaque(iid, "interval.id")
            require(iid not in seen_ids, "duplicate explicit interval id")
            seen_ids.add(iid)
        issue = check_opaque(row.get("issue"), "interval.issue")
        stage = row.get("stage")
        require(isinstance(stage, str) and stage in timeline.STAGES, "invalid interval stage")
        start_ms = row.get("start_ms")
        end_ms = row.get("end_ms")
        require(is_int(start_ms) and is_int(end_ms) and 0 <= start_ms <= end_ms,
                "interval start_ms and end_ms must be ordered nonnegative integers")
        running = row.get("running", False)
        require(type(running) is bool, "interval running must be boolean")
        rev = row.get("revision")
        if rev is not None:
            check_opaque(rev, "interval.revision")
        pr = row.get("pr")
        if pr is not None:
            require(is_int(pr) and pr > 0, "interval pr must be a positive integer")
        att = row.get("attempt")
        if att is not None:
            check_opaque(att, "interval.attempt")
        change = row.get("change")
        if change is not None:
            check_opaque(change, "interval.change")
        normalized.append(dict(
            id=iid,
            issue=issue,
            stage=stage,
            start_ms=start_ms,
            end_ms=end_ms,
            running=running,
            revision=rev,
            pr=pr,
            attempt=att,
            change=change,
        ))
    return normalized


def extract_review_spans_with_changes(tl_events):
    """Mirror scorecard's review wait matching while retaining the change identifier."""
    seen = {}
    requests = {}
    waits = {}
    for event in tl_events:
        eid = event["id"]
        if eid in seen:
            continue
        seen[eid] = event
        issue = event["issue"]
        kind = event["kind"]
        if kind not in ("review_requested", "review"):
            continue
        change = event.get("change")
        key = change if change is not None else issue + " unnamed"
        req = requests.setdefault(issue, {})
        if kind == "review_requested":
            req.setdefault(key, (event["minute"], change))
        elif kind == "review" and key in req:
            start, ch = req.pop(key)
            waits.setdefault(issue, []).append((start, event["minute"], ch))
    result = {}
    for issue in set(requests) | set(waits):
        items = list(waits.get(issue, []))
        for start, ch in requests.get(issue, {}).values():
            items.append((start, None, ch))
        spans = []
        for start, end, ch in items:
            span = dict(id=timeline.FROM_EVENTS, issue=issue, stage="review", start_ms=start * MINUTE_MS)
            if end is not None:
                span["end_ms"] = end * MINUTE_MS
            if ch is not None:
                span["_change"] = ch
            spans.append(span)
        result[issue] = spans
    return result


def extract_timeline_intervals(tl_events, tl_spans, as_of_minute=None):
    """Replay timeline's exact placement logic so intervals reconcile 100% with timeline.build."""
    card = scorecard.build(tl_events, as_of_minute)
    rows, _, _, _, _, _ = scorecard.collect(tl_events)
    spans, offsets = timeline.read_spans(tl_spans)
    review_by_issue = extract_review_spans_with_changes(tl_events)
    by_issue = {name: [] for name in rows}
    for span in spans:
        if span["issue"] in by_issue:
            by_issue[span["issue"]].append(span)

    placed_all = []
    for name in sorted(rows):
        issue_card = card["issues"][name]
        if issue_card["active_time"]["status"] in ("missing", "not_applicable"):
            continue
        accepted = issue_card["accepted_minute"]
        row = rows[name]
        claim = min(a["start"] for a in row["attempts"].values() if a["start"] is not None)
        window = claim * MINUTE_MS, (card["as_of_minute"] if accepted is None else accepted) * MINUTE_MS
        stopped = {key for key, a in row["attempts"].items() if a["stop"] is not None}

        raw_spans = list(by_issue[name]) + review_by_issue.get(name, [])
        for span in raw_spans:
            placed = timeline.place(span, offsets, window, accepted is None, stopped)
            if isinstance(placed, str):
                continue
            placed_all.append(dict(
                id=placed["id"],
                issue=name,
                stage=placed["stage"],
                start_ms=placed["start"],
                end_ms=placed["end"],
                running=placed["running"],
                revision=None,
                pr=None,
                attempt=span.get("attempt"),
                change=span.get("_change"),
            ))
    return placed_all


def extract_review_event_times(ry_events):
    """Map (issue, event_id) -> minute from raw review_yield events."""
    times = {}
    for event in ry_events:
        if isinstance(event, dict) and event.get("kind") == "review":
            issue = event.get("issue")
            eid = event.get("id")
            minute = event.get("minute")
            if isinstance(issue, str) and isinstance(eid, str) and is_int(minute):
                times[(issue, eid)] = minute * MINUTE_MS
    return times


def extract_check_job_times(cp_jobs, cp_checks, origin_dt):
    """Extract job timestamps from raw check_pressure inputs for blocker ordering."""
    heads, _ = pressure.mapping(cp_checks)
    warnings = set()
    jobs = pressure.read_jobs(cp_jobs, heads, warnings)
    times = {}
    for (repo, jid), job in jobs.items():
        def to_ms(dt):
            if dt is None:
                return None
            return int((dt - origin_dt).total_seconds()) * 1000

        times[(repo, jid)] = dict(
            created_ms=to_ms(job.created),
            start_ms=to_ms(job.start),
            end_ms=to_ms(job.end),
        )
    return times


def _validate_native_cutoff(manifest, effective_as_of, as_of_ms, cp_jobs, ry_events, tl_spans):
    """Reject native inputs containing evidence beyond the requested cutoff."""
    if effective_as_of is None:
        return
    as_of_dt = parse_utc(effective_as_of, "as_of")
    as_of_minute = as_of_ms // MINUTE_MS

    if cp_jobs is not None:
        require(isinstance(cp_jobs, dict), "check_pressure jobs export must be a JSON object")
        start_dt = parse_iso_utc(cp_jobs.get("start"), "check_pressure.start")
        require(start_dt == manifest["origin_dt"], "check_pressure export start does not match origin")
        end_dt = parse_iso_utc(cp_jobs.get("end"), "check_pressure.end")
        require(end_dt == as_of_dt, "check_pressure export window end does not match cohort as_of")
        for pr in cp_jobs.get("pull_requests", []):
            if isinstance(pr, dict) and pr.get("merged_at") is not None:
                merged_dt = parse_iso_utc(pr["merged_at"], "check_pressure.pull_requests.merged_at")
                require(merged_dt <= as_of_dt, "check_pressure PR merge exceeds cohort as_of")
        for attempt in cp_jobs.get("attempts", []):
            if not isinstance(attempt, dict):
                continue
            req_dt = parse_iso_utc(attempt.get("requested_at"), "check_pressure.attempts.requested_at")
            require(req_dt <= as_of_dt, "check_pressure attempt exceeds cohort as_of")
            for page in attempt.get("pages", []):
                if not isinstance(page, dict):
                    continue
                for job in page.get("jobs", []):
                    if not isinstance(job, dict):
                        continue
                    for field in ("created_at", "started_at", "completed_at"):
                        val = job.get(field)
                        if val is not None:
                            jdt = parse_iso_utc(val, f"check_pressure.job.{field}")
                            require(jdt <= as_of_dt, f"check_pressure job {field} exceeds cohort as_of")

    if ry_events is not None:
        for event in ry_events:
            if isinstance(event, dict) and is_int(event.get("minute")):
                require(event["minute"] <= as_of_minute, "review_yield event exceeds cohort as_of")

    if tl_spans:
        spans, offsets = timeline.read_spans(tl_spans)
        for span in spans:
            offset = offsets.get(span["clock"]) if "clock" in span else 0
            if offset is None:
                continue
            if "start_ms" in span:
                require(span["start_ms"] - offset <= as_of_ms, "timeline span start exceeds cohort as_of")
            if "end_ms" in span:
                require(span["end_ms"] - offset <= as_of_ms, "timeline span end exceeds cohort as_of")


def build_from_inputs(
    manifest_data,
    *,
    cp_jobs=None,
    cp_checks=None,
    ry_events=None,
    tl_events=None,
    tl_spans=(),
    ver_outcomes=None,
    ver_log=None,
    as_of=None,
    tolerance_ms=MINUTE_MS,
):
    """Run the 4 existing upstream modules on native inputs and join their outputs."""
    from .join import join_outputs

    manifest = validate_manifest(manifest_data)
    effective_as_of = as_of if as_of is not None else manifest["as_of"]
    if effective_as_of is None and isinstance(cp_jobs, dict):
        effective_as_of = parse_iso_utc(cp_jobs.get("end"), "check_pressure.end").strftime("%Y-%m-%dT%H:%M:%SZ")
    ver_out = None
    if ver_outcomes is not None or ver_log is not None:
        require(ver_outcomes is not None and ver_log is not None,
                "verified delivery requires both outcomes and log")
        try:
            ver_out = verified.build(ver_outcomes, ver_log, as_of=effective_as_of)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ConstraintError("invalid verified delivery input") from error

    if effective_as_of is None and ver_out is not None:
        effective_as_of = ver_out["as_of"]
    if effective_as_of is None and tl_events:
        try:
            last = scorecard.build(tl_events)["as_of_minute"]
            effective_as_of = ms_to_utc(last * MINUTE_MS, manifest["origin_dt"])
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError) as error:
            raise ConstraintError("invalid timeline input") from error
    require(not tl_spans or tl_events is not None, "timeline spans require events")
    as_of_ms = None
    as_of_minute = None
    if effective_as_of is not None:
        as_of_ms = utc_to_ms(effective_as_of, manifest["origin_dt"], "as_of")
        require(as_of_ms > 0, "cohort as_of must be after origin")
        require(as_of_ms % MINUTE_MS == 0, "as_of must fall on a whole minute for timeline alignment")
        as_of_minute = as_of_ms // MINUTE_MS

    try:
        _validate_native_cutoff(manifest, effective_as_of, as_of_ms, cp_jobs, ry_events, tl_spans)
    except ConstraintError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ConstraintError("invalid input timestamp or cutoff") from error

    cp_out = None
    job_times = None
    if cp_jobs is not None or cp_checks is not None:
        require(cp_jobs is not None and cp_checks is not None,
                "check_pressure requires both jobs export and checks mapping")
        try:
            cp_out = pressure.report(cp_jobs, cp_checks)
            job_times = extract_check_job_times(cp_jobs, cp_checks, manifest["origin_dt"])
        except (ExportError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise ConstraintError("invalid check_pressure input") from error

    ry_out = None
    review_times = None
    if ry_events is not None:
        try:
            ry_out = review_yield.report(ry_events)
            review_times = extract_review_event_times(ry_events)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ConstraintError("invalid review_yield input") from error

    tl_out = None
    intervals = None
    if tl_events is not None:
        try:
            tl_out = timeline.build(tl_events, tl_spans, as_of=as_of_minute, tolerance_ms=tolerance_ms)
            intervals = extract_timeline_intervals(tl_events, tl_spans, as_of_minute=as_of_minute)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ConstraintError("invalid timeline input") from error

    return join_outputs(
        manifest_data,
        check_pressure=cp_out,
        review_yield=ry_out,
        timeline_report=tl_out,
        verified_report=ver_out,
        intervals=intervals,
        review_event_times=review_times,
        check_job_times=job_times,
        as_of=effective_as_of,
    )
