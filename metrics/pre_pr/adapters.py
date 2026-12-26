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


def _default_slot(attempt_id):
    return f"slot-{attempt_id}"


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


def from_leases_db(db_path, *, repo=None, worker_map=None, lease_ttl=None):
    """Read a workers.leases SQLite database strictly read-only into lease events.

    SQLite stores only the latest deadline (`expires`) and state, never the initial claim
    timestamp. Active leases therefore emit `heartbeat` (liveness only, not useful work)
    so renewed leases without progress cannot look freshly active.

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
        with closing(sqlite3.connect(uri, uri=True)) as db:
            clock_row = db.execute("SELECT minute FROM clock WHERE singleton = 1").fetchone()
            if clock_row is None or type(clock_row[0]) is not int or clock_row[0] < 0:
                raise PrePrError("invalid clock row in leases database")
            clock_minute = clock_row[0]
            rows = db.execute(
                "SELECT attempt_id, issue, retry, expires, state FROM attempts ORDER BY issue, retry"
            ).fetchall()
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
        if state in ("expired", "completed", "cancelled"):
            end_minute = min(clock_minute, expires) if state == "expired" else clock_minute
            events.append({
                "id": f"lease-{state}-{attempt_id}",
                "issue": issue,
                "minute": max(last_renew, end_minute),
                "kind": state,
                "attempt": attempt_id,
                "worker": worker,
            })
        elif state != "active":
            raise PrePrError("unexpected attempt state in leases database")
    return clock_minute, events


def from_github_snapshot(snapshot, repo, observed_minute, *, epoch_iso=None):
    """Consume integrations.github.outcomes.reconstruct into repo-scoped PR and check streams.

    Preserves snapshot completeness explicitly: incomplete pull/issue/event pages yield
    `prs = None` and `observed_prs = None` rather than a verified empty list, and unknown
    check verdicts yield `checks = None` and `observed_checks = None`.

    When `epoch_iso` is omitted (or for check runs, which have no timestamps in GitHub
    snapshots), events carry `time_known: False` so repeated polls do not reset useful-work age.
    """
    require_repo(repo, "repo")
    if type(observed_minute) is not int or observed_minute < 0:
        raise PrePrError("observed_minute must be a nonnegative integer")
    epoch = _parse_iso(epoch_iso) if epoch_iso is not None else None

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
        }
    prs_complete = True

    reconstructed = gh_outcomes.reconstruct(snapshot)
    raw_pulls = {pull["number"]: pull for pull in snapshot["pulls"]["items"].values()}

    pr_links = {}
    pr_mentions = {}
    for issue_num, row in sorted(reconstructed["issues"].items()):
        issue_id = f"{repo}#{issue_num}"
        for tie in row["associations"]:
            pr_num = tie["pull"]
            strength = tie["strength"]
            if strength in ("confirmed", "stated"):
                pr_links.setdefault(pr_num, []).append((issue_id, strength))
            else:
                pr_mentions.setdefault(pr_num, []).append(issue_id)

    pr_events = []
    check_events = []
    checks_complete = prs_complete

    for pr_num, pr_row in sorted(reconstructed["pulls"].items()):
        state = pr_row["state"]
        kind = "merged" if state == "merged" else ("closed" if state == "closed" else "opened")
        firm_links = pr_links.get(pr_num, [])
        mentions = sorted(set(pr_mentions.get(pr_num, [])))

        raw = raw_pulls.get(pr_num, {})
        ts_str = raw.get("merged_at") if kind == "merged" else raw.get("created_at")
        if epoch is not None and ts_str is not None:
            delta_min = int((_parse_iso(ts_str) - epoch).total_seconds() // 60)
            if 0 <= delta_min <= observed_minute:
                event_minute = delta_min
                time_known = True
            else:
                event_minute = observed_minute
                time_known = False
        else:
            event_minute = observed_minute
            time_known = False

        event = {
            "id": f"gh-pr-{repo.replace('/', '-')}-{pr_num}-{kind}",
            "repo": repo,
            "pr": pr_num,
            "minute": event_minute,
            "kind": kind,
            "time_known": time_known,
        }
        if len(firm_links) == 1:
            event["issue"], event["link_strength"] = firm_links[0]
            target_issue = firm_links[0][0]
        elif len(firm_links) > 1:
            event["issue"] = None
            event["link_strength"] = "missing"
            event["mentions"] = sorted({i for i, _ in firm_links} | set(mentions))
            target_issue = None
        elif len(mentions) == 1:
            event["issue"] = mentions[0]
            event["link_strength"] = "uncertain"
            target_issue = mentions[0]
        else:
            event["issue"] = None
            event["link_strength"] = "missing"
            if mentions:
                event["mentions"] = mentions
            target_issue = None
        pr_events.append(event)

        verdict = pr_row["checks"]["verdict"]
        if verdict == "unknown":
            checks_complete = False
            incomplete.append(f"pulls/{pr_num}/checks")
        elif target_issue is not None and verdict in ("passed", "failed", "pending"):
            check_kind = "started" if verdict == "pending" else verdict
            check_events.append({
                "id": f"gh-check-{repo.replace('/', '-')}-{pr_num}-{check_kind}",
                "issue": target_issue,
                "minute": observed_minute,
                "kind": check_kind,
                "name": f"pr-{pr_num}",
                "revision": pr_row["checks"]["revision"],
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
    }


def from_scorecard_events(events, *, repo=None, worker_map=None, slot_map=None):
    """Translate standard metrics.scorecard events into assignment and check streams.

    Defaults to attempt-scoped worker and slot IDs (`attempt-<id>`, `slot-<id>`) so
    unrelated starts never falsely collide on one shared slot and `from_leases_db`
    composes cleanly on the same attempt ID.

    Note: scorecard events lack lease heartbeats, pre-PR stages and unlinked PRs, so
    feeding only scorecard events leaves those sources missing rather than inferring health.
    """
    if repo is not None:
        require_repo(repo, "repo")
    workers = dict(worker_map or {})
    slots = dict(slot_map or {})
    assignments = []
    checks = []
    seen = {}
    for event in events:
        scorecard.validate(event)
        if event["id"] in seen:
            if seen[event["id"]] != event:
                raise PrePrError("conflicting scorecard event ID")
            continue
        seen[event["id"]] = event
        issue = _canonical_issue(event["issue"], repo)
        minute, kind = event["minute"], event["kind"]
        attempt = event.get("attempt", f"{issue.replace('/', '-').replace('#', '-')}-1")
        worker = workers.get(attempt, _default_worker(attempt))
        slot = slots.get(attempt, _default_slot(attempt))
        if kind == "queued":
            assignments.append({"id": f"sc-{event['id']}", "issue": issue, "minute": minute, "kind": "queued"})
        elif kind == "started":
            assignments.append({
                "id": f"sc-{event['id']}", "issue": issue, "minute": minute,
                "kind": "assigned", "attempt": attempt, "worker": worker, "slot": slot,
            })
        elif kind == "stopped":
            assignments.append({
                "id": f"sc-{event['id']}", "issue": issue, "minute": minute,
                "kind": "released", "attempt": attempt, "reason": "abandoned",
            })
        elif kind == "accepted":
            assignments.append({"id": f"sc-{event['id']}", "issue": issue, "minute": minute, "kind": "completed"})
        elif kind in ("passed", "failed"):
            checks.append({
                "id": f"sc-{event['id']}", "issue": issue, "minute": minute,
                "kind": kind, "name": event.get("change", "default"),
            })
    return assignments, checks
