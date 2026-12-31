"""Read-only adapters from existing Factory modules into pre-PR signal streams."""
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from integrations.github import outcomes as gh_outcomes
from metrics.scorecard import scorecard
from workers import leases as worker_leases

from .inputs import ISSUE_RE, PrePrError, require_repo


def _canonical_issue(raw_issue, repo):
    if isinstance(raw_issue, str) and ISSUE_RE.fullmatch(raw_issue):
        issue_repo = raw_issue.split("#", 1)[0]
        if repo is not None and issue_repo != repo:
            raise PrePrError("issue belongs to a different repository than requested boundary")
        return raw_issue
    if repo is not None and isinstance(raw_issue, str) and re.fullmatch(r"[1-9][0-9]*", raw_issue):
        return f"{repo}#{raw_issue}"
    if repo is not None and type(raw_issue) is int and raw_issue >= 1:
        return f"{repo}#{raw_issue}"
    raise PrePrError("cannot map issue to canonical owner/repo#number")


def _default_worker(attempt_id):
    return f"attempt-{attempt_id}"


def _parse_iso(value):
    if not isinstance(value, str):
        raise PrePrError("expected ISO-8601 timestamp")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise PrePrError("invalid ISO-8601 timestamp") from exc
    if dt.tzinfo is None:
        raise PrePrError("ISO-8601 timestamp requires timezone")
    return dt.astimezone(timezone.utc)


def _safe_check_name(pr_num, suite_id, raw_name):
    """Escape each unsafe character, including the escape delimiter itself."""
    cleaned = re.sub(r"[^A-Za-z0-9._/#-]", lambda m: f":{ord(m[0]):x}:", raw_name)
    return f"pr-{pr_num}:s{suite_id}:{cleaned}"


def from_leases_db(db_path, *, repo=None, worker_map=None, lease_ttl=None, _after_clock_hook=None):
    """Read a workers.leases SQLite database strictly read-only inside one read transaction.

    SQLite stores only the latest deadline (`expires`) and state, never the initial claim
    timestamp or the completion/cancellation minute. Active rows emit `heartbeat` (liveness
    only, not useful work), `expired` rows emit exact `expires`, and `completed`/`cancelled`
    rows emit `time_known: False` so no synthetic terminal duration is invented.

    Returns (observed_minute, lease_events). Never creates or modifies the database.
    """
    if repo is not None:
        require_repo(repo, "repo")
    ttl = worker_leases.LEASE_MINUTES if lease_ttl is None else lease_ttl
    if type(ttl) is not int or ttl < 1:
        raise PrePrError("lease_ttl must be a positive integer")
    workers = dict(worker_map or {})
    path = Path(db_path).resolve()
    if not path.is_file():
        raise PrePrError("leases database does not exist")
    uri = f"file:{quote(str(path), safe='/')}?mode=ro"
    events = []
    try:
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
            db.execute("BEGIN")
            try:
                clock_row = db.execute("SELECT minute FROM clock WHERE singleton = 1").fetchone()
                if clock_row is None or type(clock_row[0]) is not int or clock_row[0] < 0:
                    raise PrePrError("invalid clock row in leases database")
                clock_minute = clock_row[0]
                if _after_clock_hook is not None:
                    _after_clock_hook()
                rows = db.execute(
                    "SELECT attempt_id, issue, retry, expires, state FROM attempts ORDER BY issue, retry"
                ).fetchall()
            finally:
                db.execute("ROLLBACK")
    except sqlite3.Error as exc:
        raise PrePrError("unable to read leases database") from exc

    for attempt_id, raw_issue, _retry, expires, state in rows:
        issue = _canonical_issue(raw_issue, repo)
        worker = workers.get(attempt_id, _default_worker(attempt_id))
        last_renew = max(0, min(clock_minute, expires - ttl))
        events.append({
            "id": f"lease-hb-{attempt_id}",
            "issue": issue,
            "minute": last_renew,
            "kind": "heartbeat",
            "attempt": attempt_id,
            "worker": worker,
            "expires_minute": max(last_renew, expires),
        })
        if state == "expired":
            end_minute = min(clock_minute, expires)
            events.append({
                "id": f"lease-expired-{attempt_id}",
                "issue": issue,
                "minute": max(last_renew, end_minute),
                "kind": "expired",
                "attempt": attempt_id,
                "worker": worker,
                "time_known": True,
            })
        elif state in ("completed", "cancelled"):
            events.append({
                "id": f"lease-{state}-{attempt_id}",
                "issue": issue,
                "minute": clock_minute,
                "kind": state,
                "attempt": attempt_id,
                "worker": worker,
                "time_known": False,
            })
        elif state != "active":
            raise PrePrError("unexpected attempt state in leases database")
    return clock_minute, events


def from_github_snapshot(snapshot, repo, observed_minute, *, epoch_iso=None):
    """Consume integrations.github.outcomes.reconstruct into repo-scoped PR and check streams.

    Preserves snapshot completeness, mixed associations, unresolved references, suite-scoped
    check runs, and reopened issues:
    - Incomplete pull/issue/event pages yield `prs = None` and `observed_prs = None`.
    - Unknown or incomplete check-run pages yield `checks = None` and `observed_checks = None`.
    - Individual latest head check runs preserve suite identity so concurrent suites never
      cancel each other and a failing check never hides a running check (B1, B6).
    - Uncertain mentions on a PR that also firmly closes another issue are preserved (B5).
    - Unresolved `closes`/`mentions` issue references from `unresolved_references` are kept
      in `mentions` so missing issue pages never drop PR evidence (B5).
    - Issues with `unidentified_links > 0` or `unidentified_commits` emit explicit
      `unidentified_link` PR records so reclaim is suppressed (B8).
    - Earlier merged PRs on issues with `status == "reopened"` are emitted as historical
      `"closed"` PRs so they cannot hide reopened work (S7).
    - Closed unmerged PRs never reuse `created_at` as a closing timestamp (S9).
    """
    require_repo(repo, "repo")
    if type(observed_minute) is not int or observed_minute < 0:
        raise PrePrError("observed_minute must be a nonnegative integer")
    epoch = _parse_iso(epoch_iso) if epoch_iso is not None else None

    def mapped_minute(timestamp):
        if epoch is not None and timestamp is not None:
            minute = int((_parse_iso(timestamp) - epoch).total_seconds() // 60)
            if 0 <= minute <= observed_minute:
                return minute
        return None

    incomplete = []
    for key in ("pulls", "issues", "issues/events"):
        entry = snapshot.get(key)
        if not isinstance(entry, dict) or entry.get("complete") is not True:
            incomplete.append(key)
    if incomplete:
        return {
            "prs": None,
            "checks": None,
            "observed_prs": None,
            "observed_checks": None,
            "prs_complete": False,
            "checks_complete": False,
            "incomplete_sources": sorted(set(incomplete)),
            "unidentified_links": {},
            "reopened_issues": [],
            "unresolved_references": {},
        }
    prs_complete = True

    reconstructed = gh_outcomes.reconstruct(snapshot)
    raw_pulls = {pull["number"]: pull for pull in snapshot["pulls"]["items"].values()}

    pr_links = {}
    pr_mentions = {}
    unidentified_links = {}
    reopened_issues = []
    unresolved_refs = {}
    pr_events = []
    check_events = []
    checks_complete = True
    repo_slug = repo.replace("/", "-")

    for issue_num, row in sorted(reconstructed["issues"].items()):
        issue_id = f"{repo}#{issue_num}"
        if row["status"] == "reopened":
            reopened_issues.append(issue_id)
        for tie in row["associations"]:
            pr_num = tie["pull"]
            strength = tie["strength"]
            if strength in ("confirmed", "stated"):
                pr_links.setdefault(pr_num, []).append((issue_id, strength))
            else:
                pr_mentions.setdefault(pr_num, []).append(issue_id)
        if row["unidentified_links"] > 0 or row["unidentified_commits"]:
            unidentified_links[issue_id] = {
                "unidentified_links": row["unidentified_links"],
                "unidentified_commits": list(row["unidentified_commits"]),
            }
            pr_events.append({
                "id": f"gh-unid-{repo_slug}-{issue_num}",
                "repo": repo,
                "pr": None,
                "minute": observed_minute,
                "kind": "unidentified_link",
                "issue": issue_id,
                "link_strength": "uncertain",
                "time_known": False,
            })

    reopened_set = set(reopened_issues)

    for pr_num, pr_row in sorted(reconstructed["pulls"].items()):
        state = pr_row["state"]
        firm_links = pr_links.get(pr_num, [])
        mentions = sorted(set(pr_mentions.get(pr_num, [])))
        raw = raw_pulls.get(pr_num, {})

        # Preserve unresolved closes/mentions issue references (B5) without inventing
        # phantom issues in the PR's primary `issue` field.
        raw_issue_refs = set(raw.get("closes", ())) | set(raw.get("mentions", ()))
        pr_unresolved = sorted(
            f"{repo}#{ref}"
            for ref in pr_row.get("unresolved_references", ())
            if type(ref) is int and ref >= 1 and ref in raw_issue_refs
        )
        if pr_unresolved:
            unresolved_refs[pr_num] = pr_unresolved

        if state == "merged" and firm_links and all(i in reopened_set for i, _ in firm_links):
            kind = "closed"
        elif state == "merged":
            kind = "merged"
        elif state == "closed":
            kind = "closed"
        else:
            kind = "opened"

        if kind == "merged":
            ts_str = raw.get("merged_at")
        elif kind == "opened":
            ts_str = raw.get("created_at")
        else:
            ts_str = raw.get("closed_at")

        event_minute = mapped_minute(ts_str)
        event = {
            "id": f"gh-pr-{repo_slug}-{pr_num}-{kind}",
            "repo": repo,
            "pr": pr_num,
            "minute": event_minute if event_minute is not None else observed_minute,
            "kind": kind,
            "time_known": event_minute is not None,
        }
        associated_issues = []
        if len(firm_links) == 1:
            event["issue"], event["link_strength"] = firm_links[0]
            associated_issues.append(firm_links[0][0])
            extra_mentions = sorted(
                (set(mentions) | set(pr_unresolved)) - {firm_links[0][0]}
            )
            if extra_mentions:
                event["mentions"] = extra_mentions
                associated_issues.extend(m for m in mentions if m != firm_links[0][0])
        elif len(firm_links) > 1:
            event["issue"] = None
            event["link_strength"] = "missing"
            all_targets = sorted({i for i, _ in firm_links} | set(mentions) | set(pr_unresolved))
            event["mentions"] = all_targets
            associated_issues.extend({i for i, _ in firm_links} | set(mentions))
        elif len(mentions) == 1 and not pr_unresolved:
            event["issue"] = mentions[0]
            event["link_strength"] = "uncertain"
            associated_issues.append(mentions[0])
        else:
            event["issue"] = None
            event["link_strength"] = "missing"
            combined = sorted(set(mentions) | set(pr_unresolved))
            if combined:
                event["mentions"] = combined
                associated_issues.extend(mentions)
        # Retain creation separately from the terminal event, even for a single snapshot.
        if kind == "merged" or state == "closed":
            opened = mapped_minute(raw.get("created_at"))
            if opened is not None and opened <= event["minute"]:
                pr_events.append(dict(event, id=f"gh-pr-{repo_slug}-{pr_num}-opened",
                                      kind="opened", minute=opened, time_known=True))
        pr_events.append(event)

        # Inspect individual head check runs directly, keyed by (suite, name) so concurrent
        # suites never cancel each other and a failing check never hides a running one.
        head_sha = pr_row["checks"]["revision"]
        verdict = pr_row["checks"]["verdict"]
        check_entry = snapshot.get(f"commits/{quote(head_sha, safe='')}/check-runs")
        if verdict == "unknown" or not isinstance(check_entry, dict) or check_entry.get("complete") is not True:
            checks_complete = False
            incomplete.append(f"pulls/{pr_num}/checks")
            continue

        latest_runs = {}
        for run in sorted(check_entry["items"].values(), key=lambda r: r["id"]):
            if run["revision"] != head_sha:
                continue
            latest_runs[(run["suite"], run["name"])] = run

        # Emit running checks for unresolved refs too (prevents reclaiming active closed PRs).
        check_targets_all = sorted(set(associated_issues))
        check_targets_running = sorted(set(associated_issues) | set(pr_unresolved))
        for (suite_id, run_name), run in sorted(latest_runs.items()):
            if run["status"] != "completed":
                check_kind = "started"
                targets = check_targets_running
            elif run["conclusion"] in gh_outcomes.ACCEPTABLE:
                check_kind = "passed"
                targets = check_targets_all
            else:
                check_kind = "failed"
                targets = check_targets_all
            for issue_id in targets:
                issue_slug = issue_id.split("#", 1)[1]
                check_events.append({
                    "id": f"gh-check-{repo_slug}-{pr_num}-{issue_slug}-{suite_id}-{run['id']}",
                    "issue": issue_id,
                    "minute": observed_minute,
                    "kind": check_kind,
                    "name": _safe_check_name(pr_num, suite_id, run_name),
                    "revision": head_sha,
                    "time_known": False,
                })

    return {
        "prs": pr_events if prs_complete else None,
        "checks": check_events if checks_complete else None,
        "observed_prs": observed_minute if prs_complete else None,
        "observed_checks": observed_minute if checks_complete else None,
        "prs_complete": prs_complete,
        "checks_complete": checks_complete,
        "incomplete_sources": sorted(set(incomplete)),
        "unidentified_links": unidentified_links,
        "reopened_issues": reopened_issues,
        "unresolved_references": unresolved_refs,
    }


def from_scorecard_events(events, *, repo=None, worker_map=None, slot_map=None):
    """Translate standard metrics.scorecard events into `(assignments, checks)`.

    Materializes iterable inputs once so one-shot iterators are never silently consumed.
    Uses `scorecard.collect` and `scorecard.score_issue` so completion is emitted only
    when an issue has a verified, un-reopened acceptance whose changes reached the default
    branch. Reopened issues emit `"reopened"`, and `stopped` events without a preceding
    `started` preserve missing-start status cleanly in the analyzer.

    Defaults to attempt-scoped workers and repository-scoped slots so
    unrelated starts never collide on one shared slot and `from_leases_db` composes cleanly
    on matching attempt IDs. Callers must supply `leases`, `progress`, and `prs` (or `null`
    when unavailable) separately when assembling an export.
    """
    if repo is not None:
        require_repo(repo, "repo")
    events = list(events)
    workers = dict(worker_map or {})
    slots = dict(slot_map or {})

    raw_issues, _, landed, reached, last_minute, _ = scorecard.collect(events)
    accepted_by_issue = {}
    for raw_name, row in raw_issues.items():
        scored = scorecard.score_issue(row, landed, reached, last_minute)
        if scored["accepted_minute"] is not None:
            accepted_by_issue[raw_name] = scored["accepted_minute"]

    assignments = []
    checks = []
    seen = {}
    for event in events:
        if event["id"] in seen:
            continue
        seen[event["id"]] = event
        issue = _canonical_issue(event["issue"], repo)
        issue_repo = issue.split("#", 1)[0]
        event_id = f"sc-{issue_repo}:{event['id']}"
        minute, kind = event["minute"], event["kind"]
        attempt = event.get("attempt", f"{issue.replace('/', '-').replace('#', '-')}-1")
        worker = workers.get(attempt, _default_worker(attempt))
        slot = slots.get(attempt, f"slot-{issue_repo}:{attempt}")
        if kind == "queued":
            assignments.append({"id": event_id, "issue": issue, "minute": minute, "kind": "queued"})
        elif kind == "reopened":
            assignments.append({"id": event_id, "issue": issue, "minute": minute, "kind": "reopened"})
        elif kind == "started":
            assignments.append({
                "id": event_id, "issue": issue, "minute": minute,
                "kind": "assigned", "attempt": attempt, "worker": worker, "slot": slot,
            })
        elif kind == "stopped":
            assignments.append({
                "id": event_id, "issue": issue, "minute": minute,
                "kind": "released", "attempt": attempt, "reason": "abandoned",
            })
        elif kind in ("passed", "failed"):
            checks.append({
                "id": event_id, "issue": issue, "minute": minute,
                "kind": kind, "name": event.get("change", "default"),
            })

    for raw_name, accepted_minute in sorted(accepted_by_issue.items()):
        issue = _canonical_issue(raw_name, repo)
        assignments.append({
            "id": f"sc-completed:{issue}",
            "issue": issue,
            "minute": accepted_minute,
            "kind": "completed",
        })

    return assignments, checks
