"""Read-only adapters from existing Factory modules into pre-PR signal streams."""
import re
import sqlite3
from contextlib import closing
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


def from_leases_db(db_path, *, repo=None, worker="lease-worker", lease_ttl=None):
    """Read a workers.leases SQLite database strictly read-only into lease events.

    Returns (observed_minute, lease_events). Never creates or modifies the database.
    """
    if repo is not None:
        require_repo(repo, "repo")
    ttl = worker_leases.LEASE_MINUTES if lease_ttl is None else lease_ttl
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

    for attempt_id, raw_issue, retry, expires, state in rows:
        issue = _canonical_issue(raw_issue, repo)
        claimed_at = max(0, min(clock_minute, expires - ttl))
        base_worker = f"{worker}-{retry}"
        events.append({
            "id": f"lease-claim-{attempt_id}",
            "issue": issue,
            "minute": claimed_at,
            "kind": "claimed",
            "attempt": attempt_id,
            "worker": base_worker,
            "expires_minute": expires,
        })
        if state in ("expired", "completed", "cancelled"):
            end_minute = min(clock_minute, expires) if state == "expired" else clock_minute
            events.append({
                "id": f"lease-{state}-{attempt_id}",
                "issue": issue,
                "minute": max(claimed_at, end_minute),
                "kind": state,
                "attempt": attempt_id,
                "worker": base_worker,
            })
        elif state != "active":
            raise PrePrError("unexpected attempt state in leases database")
    return clock_minute, events


def from_github_snapshot(snapshot, repo, observed_minute):
    """Consume integrations.github.outcomes.reconstruct into repo-scoped PR and check events."""
    require_repo(repo, "repo")
    if type(observed_minute) is not int or observed_minute < 0:
        raise PrePrError("observed_minute must be a nonnegative integer")
    reconstructed = gh_outcomes.reconstruct(snapshot)
    pr_events = []
    check_events = []

    # Invert issue associations to find each PR's links in this repo.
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

    for pr_num, pr_row in sorted(reconstructed["pulls"].items()):
        state = pr_row["state"]
        kind = "merged" if state == "merged" else ("closed" if state == "closed" else "opened")
        firm_links = pr_links.get(pr_num, [])
        mentions = sorted(set(pr_mentions.get(pr_num, [])))
        event = {
            "id": f"gh-pr-{repo.replace('/', '-')}-{pr_num}-{kind}",
            "repo": repo,
            "pr": pr_num,
            "minute": observed_minute,
            "kind": kind,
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
        if target_issue is not None and verdict in ("passed", "failed", "pending"):
            check_kind = "started" if verdict == "pending" else verdict
            check_events.append({
                "id": f"gh-check-{repo.replace('/', '-')}-{pr_num}-{check_kind}",
                "issue": target_issue,
                "minute": observed_minute,
                "kind": check_kind,
                "name": f"pr-{pr_num}",
                "revision": pr_row["checks"]["revision"],
            })

    return pr_events, check_events


def from_scorecard_events(events, *, repo=None, worker="scorecard-worker"):
    """Translate standard metrics.scorecard events into assignment and check streams.

    Note: scorecard events lack lease heartbeats, pre-PR stages and unlinked PRs, so
    feeding only scorecard events leaves those sources missing rather than inferring health.
    """
    if repo is not None:
        require_repo(repo, "repo")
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
        if kind == "queued":
            assignments.append({"id": f"sc-{event['id']}", "issue": issue, "minute": minute, "kind": "queued"})
        elif kind == "started":
            assignments.append({
                "id": f"sc-{event['id']}", "issue": issue, "minute": minute,
                "kind": "assigned", "attempt": attempt, "worker": worker, "slot": worker,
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
