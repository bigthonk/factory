"""Compare a project's proposed scopes with a cohort of landed changes."""
import re
from collections import Counter
from dataclasses import dataclass
from itertools import combinations
from typing import Optional

from dispatcher.conflicts.paths import overlap, pattern
from dispatcher.conflicts.preflight import Work, by_issue, declarations, pr_files, rows
from dispatcher.plan import fields, integer, names, scope


def normalize(literal, generated, ignored):
    name = "/".join("".join(component) for component in literal)
    if any(overlap(rule, literal) is not None for rule in generated):
        ignored.add(name)
        return None
    return name


def changed_files(pr, generated, ignored):
    files = pr.get("files")
    complete = pr.get("files_complete", False)
    if type(complete) is not bool:
        raise ValueError("files_complete must be boolean")
    if files is None:
        return set(), False

    changed = set()
    for entry in rows(files, "files"):
        work = Work("pr:" + str(pr["number"]), pr["issue"], [])
        if not pr_files(work, [entry]):
            complete = False  # Rename without the old path.
        for claim, literal in work.scopes:
            if entry.get("status") == "unchanged":
                continue
            if entry.get("status") == "copied" and claim["mode"] == "previous_filename":
                continue
            name = normalize(literal, generated, ignored)
            if name is not None:
                changed.add(name)
    return changed, complete


def suggestion(files):
    # Literal filenames must never become wildcard declarations.
    try:
        scope(sorted(files), "writes")
    except ValueError:
        return None
    return sorted(files)


def known(paths, complete):
    """An incomplete source can prove a hit, but cannot prove an empty list."""
    return sorted(paths) if paths or complete else None


@dataclass
class Evidence:
    proposed: Work
    declared: bool
    files: set
    complete: bool
    reviewed: Optional[set]

    def compare(self, other):
        hard = [hit for hit in self.proposed.overlaps(other.proposed)
                if hit["kind"] == "hard"]
        predicted = [hit["path"] for hit in hard
                     if hit["left"]["mode"] == hit["right"]["mode"] == "writes"]
        shared = self.files & other.files
        declared = self.declared and other.declared
        complete = self.complete and other.complete
        if not (declared and complete):
            result = "unknown"
        elif predicted:
            result = "confirmed" if shared else "over_broad"
        else:
            result = "missed" if shared else "disjoint"

        review_overlap = None
        if self.reviewed is not None and other.reviewed is not None:
            review_overlap = sorted(self.reviewed & other.reviewed)
        return dict(issues=[self.proposed.issue, other.proposed.issue],
                    result=result, predicted_writes=known(set(predicted), declared),
                    hard_conflicts=hard if hard or declared else None,
                    shared_writes=known(shared, complete),
                    review_overlap=review_overlap)


def inspect(issue, task, pr, generated):
    proposed = Work("task:" + issue, issue, [])
    declared = declarations(proposed, task)
    ignored = set()
    files, complete = changed_files(pr, generated, ignored)
    reviewed = None
    if pr.get("review_paths") is not None:
        reviewed = set()
        for path in names(pr["review_paths"], "review_paths"):
            name = normalize(pattern(path, literal=True), generated, ignored)
            if name is not None:
                reviewed.add(name)

    observed = Work("pr:" + str(pr.get("number")), issue, [])
    for name in sorted(files | (reviewed or set())):
        observed.add("writes", name, literal=True)
    writes = {claim["claim"] for claim, _ in proposed.scopes if claim["mode"] == "writes"}
    covered, used, in_scope = set(), set(), set()
    for hit in proposed.overlaps(observed):
        in_scope.add(hit["path"])
        if hit["left"]["mode"] == "writes" and hit["path"] in files:
            covered.add(hit["path"])
            used.add(hit["left"]["claim"])

    evidence = Evidence(proposed, declared, files, complete, reviewed)
    report = dict(issue=issue, pr=pr.get("number"), declaration_complete=declared,
                  files_complete=complete, files=known(files, complete),
                  ignored_generated=sorted(ignored),
                  reviewed=None if reviewed is None else sorted(reviewed),
                  review_outside_scope=(sorted(reviewed - in_scope)
                                        if declared and reviewed is not None else None),
                  declared_writes=sorted(writes) if task.get("writes") is not None else None,
                  outside_writes=known(files - covered, complete) if declared else None,
                  unused_writes=sorted(writes - used) if declared and complete else None,
                  suggested_writes=suggestion(files) if complete else None)
    return evidence, report


def audit(export):
    """Return advisory evidence only. Never read the paths named in the export."""
    fields(export, "export", ["repo", "generated", "tasks"], ["landed_prs"])
    repo = export["repo"]
    if not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+|local", repo.lower(), re.ASCII):
        raise ValueError("expected a repository name")
    generated = names(export["generated"], "generated")
    rules = [pattern(path) for path in generated]
    tasks = by_issue(export["tasks"], "tasks",
                     ["reads", "writes", "priority", "waited", "requires", "estimate"])
    inventory = export.get("landed_prs")
    prs = by_issue([] if inventory is None else inventory, "landed_prs",
                   ["number", "files", "files_complete", "review_paths"])
    numbers = {integer(pr.get("number"), "PR number", 1) for pr in prs.values()}
    if len(numbers) != len(prs):
        raise ValueError("duplicate PR number")

    evidence, issues = [], []
    for issue in sorted(tasks.keys() | prs.keys()):
        item, report = inspect(issue, tasks.get(issue, {}), prs.get(issue, {}), rules)
        evidence.append(item)
        issues.append(report)

    pairs = [left.compare(right) for left, right in combinations(evidence, 2)]
    counts = Counter(pair["result"] for pair in pairs)
    predicted = counts["confirmed"] + counts["over_broad"]
    summary = dict(pairs=len(pairs), scored=len(pairs) - counts["unknown"],
                   unknown=counts["unknown"], confirmed=counts["confirmed"],
                   missed=counts["missed"], over_broad=counts["over_broad"],
                   disjoint=counts["disjoint"],
                   precision=counts["confirmed"] / predicted if predicted else None)
    return dict(advisory=True, repo=repo.lower(), generated=generated,
                summary=summary, issues=issues, pairs=pairs)
