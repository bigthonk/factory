"""Read-only path preflight for dispatcher proposals and active work."""
import re
from dataclasses import dataclass
from itertools import combinations, product
from typing import Optional

from dispatcher.plan import PATIENCE, fields, integer, names

from .paths import overlap, pattern


@dataclass
class Work:
    source: str
    issue: Optional[str]
    scopes: list

    def add(self, mode, path, *, literal=False):
        self.scopes.append((dict(source=self.source, mode=mode, claim=path),
                            pattern(path, literal=literal)))

    def overlaps(self, other):
        observed = self.source.startswith("pr:") or other.source.startswith("pr:")
        for (left, x), (right, y) in product(self.scopes, other.scopes):
            path = overlap(x, y)
            if path is None:
                continue
            shared = left["mode"] == right["mode"] == "reads"
            glob = any(set(s["claim"]) & set("?*") for s in (left, right))
            yield dict(kind="shared_read" if shared else "hard", path=path,
                       example=glob and not observed, left=left, right=right)


def rows(value, where):
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list")
    return value


def by_issue(items, kind, optional):
    result = {}
    for row in rows(items, kind):
        fields(row, kind, ["issue"], optional)
        issue = names([row["issue"]], kind)[0]
        if issue in result:
            raise ValueError(f"duplicate issue in {kind}")
        result[issue] = row
    return result


def declarations(work, row):
    """Keep known paths even when one side of the declaration is absent."""
    complete = True
    for mode in ("reads", "writes"):
        if row.get(mode) is None:
            complete = False
        else:
            for path in names(row[mode], mode):
                work.add(mode, path)
    return complete and bool(work.scopes)


def pr_files(work, files):
    if files is None:
        return False
    complete = True
    for entry in rows(files, "files"):
        fields(entry, "file", ["filename"], ["status", "previous_filename"])
        status = entry.get("status", "modified")
        if status not in ("added", "modified", "removed", "changed", "copied",
                          "renamed", "unchanged"):
            raise ValueError("unknown file status")
        current = names([entry["filename"]], "filename")[0]
        work.add("writes", current, literal=True)
        if entry.get("previous_filename") is not None:
            previous = names([entry["previous_filename"]], "previous_filename")[0]
            work.add("previous_filename", previous, literal=True)
        elif status == "renamed":
            complete = False
    work.scopes.sort(key=lambda scope: (scope[0]["claim"], scope[0]["mode"]))
    return complete


def active_work(data):
    unknown, stale, active = [], [], []
    if data.get("claims") is None:
        unknown.append("claims")
    else:
        claims = by_issue(data["claims"], "claims", ["reads", "writes", "stale"])
        for issue, row in sorted(claims.items()):
            work = Work("claim:" + issue, issue, [])
            active.append(work)
            if type(row.get("stale", False)) is not bool:
                raise ValueError("stale must be boolean")
            if row.get("stale"):
                stale.append(work.source)
            if not declarations(work, row):
                unknown.append(work.source)

    numbers = set()
    if data.get("active_prs") is None:
        unknown.append("active_prs")
    else:
        for row in rows(data["active_prs"], "active_prs"):
            fields(row, "PR", ["number"], ["issue", "files"])
            number = integer(row["number"], "PR number", 1)
            if number in numbers:
                raise ValueError("duplicate active PR")
            numbers.add(number)
            issue = names([row["issue"]], "PR issue")[0] if "issue" in row else None
            work = Work(f"pr:{number}", issue, [])
            active.append(work)
            if not pr_files(work, row.get("files")):
                unknown.append(work.source)
    return sorted(active, key=lambda w: w.source), sorted(unknown), stale


def inspect(repo, data):
    """Return evidence, runnable candidates and incompatible pairs for one repo."""
    fields(data, "queue", ["tasks"], ["repo", "claims", "active_prs", "assigned",
                                     "patience", "capacity", "budget_remaining", "completed"])
    patience = integer(data.get("patience", PATIENCE), "patience", 1)
    tasks = by_issue(data["tasks"], "tasks",
                     ["reads", "writes", "priority", "waited", "requires", "estimate"])
    proposals = tasks
    if "assigned" in data:
        proposals = by_issue(data["assigned"], "assigned",
                             ["priority", "effective_priority", "estimate"])
    active, unknown, stale = active_work(data)

    # A gap in active work can hide a collision with any candidate in this repo.
    # A gap in a proposal only withholds that proposal.
    held = {issue: set() for issue in sorted(proposals)}
    candidates = []
    priorities = {}
    for issue, reasons in held.items():
        if unknown:
            reasons.add("unknown_active_scope")
        for holder in active:
            if issue == holder.issue:
                reasons.add(holder.source)
        row = tasks.get(issue, {})
        work = Work("task:" + issue, issue, [])
        candidates.append(work)
        if not declarations(work, row):
            reasons.add("missing_declaration")
        waited = integer(row.get("waited", 0), "waited")
        priority = integer(row.get("priority", 0), "priority")
        priorities[issue] = (max(0, priority - waited // patience), -waited, repo, issue)

    collisions = []
    edges = set()
    # Proposals come first so a mixed pair always has the active holder on the right.
    for a, b in combinations(candidates + active, 2):
        for collision in a.overlaps(b):
            collisions.append(collision)
            if collision["kind"] == "shared_read" or not a.source.startswith("task:"):
                continue
            if b.source.startswith("task:"):
                edges.add((a.issue, b.issue))
            else:
                held[a.issue].add(b.source)

    eligible = [priorities[i] for i in held if not held[i]]
    report = dict(repo=repo, unknown_active=unknown, stale_claims=stale,
                  held={i: sorted(v) for i, v in held.items() if v}, collisions=collisions)
    return report, eligible, edges


def preflight(export):
    if not isinstance(export, dict):
        raise ValueError("expected a queue object")
    if "repositories" in export:
        fields(export, "export", ["repositories"])
        queues = rows(export["repositories"], "repositories")
    else:
        queues = [{"repo": "local", **export}]

    reports, eligible, conflicts = {}, [], {}
    for queue in queues:
        if not isinstance(queue, dict) or not isinstance(queue.get("repo"), str):
            raise ValueError("expected a repository name")
        repo = queue["repo"].lower()
        if not re.fullmatch(r"[\w.-]+/[\w.-]+|local", repo, re.ASCII) or repo in reports:
            raise ValueError("invalid or duplicate repository")
        reports[repo], ready, edges = inspect(repo, queue)
        eligible.extend(ready)
        for a, b in edges:
            conflicts.setdefault((repo, a), set()).add((repo, b))
            conflicts.setdefault((repo, b), set()).add((repo, a))

    batches = []
    for _, _, repo, issue in sorted(eligible):
        key = (repo, issue)
        for batch in batches:
            if conflicts.get(key, set()).isdisjoint(batch):
                batch.append(key)
                break
        else:
            batches.append([key])
    proposed = len(eligible) + sum(len(r["held"]) for r in reports.values())
    return dict(dry_run=True, repositories=[reports[r] for r in sorted(reports)],
                batches=[[dict(repo=r, issue=i) for r, i in batch] for batch in batches],
                proposed=proposed, batched=len(eligible), widths=list(map(len, batches)))
