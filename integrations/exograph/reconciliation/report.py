"""Report which handoffs were used, whether their origin survived, and what is not known.

`Trace` collects what happened, in the formats of the scorecard and of `metrics.memory`.
`build` joins it with the records that a separate client read back. The result holds counts,
fixed words and labels. Names, text, commits and locators stay in the trace.
"""
import json

from integrations.exograph.reconciliation.corrections import VERDICTS
from integrations.exograph.reconciliation.reader import disputes, locator, record_id
from integrations.exograph.policy import KINDS
from integrations.exograph.reconciliation.save import unbound
from integrations.exograph.worker_write.task import load_task
from metrics.memory import report as reuse
from metrics.scorecard import scorecard
from metrics.scorecard.scorecard import table

SCHEMA = "handoff-reuse/0-draft"
LOOKUPS = {"ok": "ok", "no_hits": "no_hits", "stale": "stale", "partial": "degraded",
           "timeout": "timeout", "denied": "denied", "credentials": "denied"}
# The only words from outside that may enter the report, all of them fixed.
UNSAVED = ("denied", "unavailable", "unresolved")  # Of `worker_write`. Memory was in the way.
SAVES = (*UNSAVED, "saved", "no_record", "needs_approval", "approved", "rejected", "duplicate",
         "not_attempted", "disabled")
CHECKS = ("passed", "failed")
LANDINGS = ("landed", "replaced, landed", "landed, reversed", "replaced, landed, reversed")
STAGES = ("retrieved", "read", "cited", "verified")


class Trace:
    """Telemetry of one run. It is written to local files at most, never to shared memory."""

    def __init__(self):
        self.job, self.memory, self.runs = [], [], []
        self.minute = 0
        self.checks = []    # (attempt, revision, result) of each check, in order
        self.heads = {}     # attempt -> last revision that an event or a check was about
        self.saves = {}     # attempt -> last status of its handoff
        self.handoffs = []  # one entry for each saved record, in order
        self.routine = 0    # results and outcomes that held nothing new for memory
        self.reads = []     # whether each read of GitHub was whole

    def add(self, log, kind, issue, **fields):
        rows = getattr(self, log)
        rows.append(dict(id="%s%d" % (log[0], len(rows) + 1), minute=self.minute, issue=issue,
                         kind=kind, **fields))

    def observe(self, event):
        """Take over one v1 event. The scorecard calls a pull request a change."""
        self.runs.append(event)
        self.minute = max(self.minute, event["event_ms"] // 60000)
        kind, issue = event["kind"], event["issue"]
        if "revision" in event:
            self.heads[event["attempt"]] = event["revision"]
        if kind == "started":
            self.add("job", kind, issue, attempt=event["attempt"])
        else:
            change = "pull-" + self.pulls()[event["attempt"]]
            self.add("job", kind, issue, change=change)
            if kind == "passed":
                self.checks.append((event["attempt"], event["revision"], kind))
                self.add("job", "review_requested", issue, change=change)

    def failed(self, issue, attempt, revision):
        """Record a failed check. V1 events have no kind for it."""
        self.heads[attempt] = revision
        self.checks.append((attempt, revision, "failed"))
        self.add("job", "failed", issue, change="pull-" + self.pulls()[attempt])

    def pulls(self):
        return {event["attempt"]: event["x_pull"] for event in self.runs if event["kind"] == "started"}

    def lookup(self, issue, attempt, available, result):
        """Record one preflight. Loopback times mean nothing, so `ms` is left as missing. The
        tokens are the upper bound that the preflight charges, one for each byte."""
        status = LOOKUPS.get(result["reason"], "unavailable")
        usable = status in ("ok", "stale", "degraded")
        self.add("memory", "available", issue, attempt=attempt, evidence=available)
        self.add("memory", "lookup", issue, attempt=attempt, status=status, ms=None,
                 evidence=[row["source"] for row in result["found"]] if usable else [],
                 tokens=len(result["brief"]) if usable or status == "no_hits" else None)

    def saved(self, issue, attempt, saved, task, corrects=None):
        """Record a write that landed. The memory log knows only attempts of the job, so a
        correction goes under the latest attempt of its writer. The report tells them apart."""
        self.add("memory", "wrote", issue, attempt=attempt, record=saved.key, evidence=locator(saved))
        self.handoffs.append(dict(saved=saved, task=task, corrects=corrects, outcome=None))

    def settle(self, number, decision, landing):
        for entry in self.handoffs:
            if record_id(entry["saved"]) == number:
                entry["outcome"] = (decision, landing)


def _labels(names, prefix):
    return {name: "%s-%d" % (prefix, n) for n, name in enumerate(dict.fromkeys(names), 1)}


def _word(value, allowed):
    """Pass on a fixed word. Anything else could be a name or a text."""
    if value is not None and value not in allowed:
        raise ValueError("unexpected word in the trace")
    return value


def _used(attempts, source):
    """How many other workers got this far with the record, by the rules of the memory report.
    A check by the worker or by a writer of the evidence is no verification there."""
    return {stage: len({row["worker"] for row in attempts if source in (row["stages"][stage] or ())
                        and row["relation"][source] == "other"}) for stage in STAGES}


def _one_worker(trace, stored, workers):
    """The memory log with one name for all identities that may be the same worker, and the
    number of handoffs with more than one.

    The memory report takes the author of a record from the assignment of the attempt. If the
    record or the service names somebody else, nobody can say which is right, so nothing
    between these identities may count as reuse or as an independent check.
    """
    names = {}  # locator -> everyone who may have written that record
    for entry in trace.handoffs:
        found = names.setdefault(locator(entry["saved"]), {})
        found.update({entry["task"]["attempt"]["actor"]: 1, entry["saved"].record.author: 1})
        if entry["corrects"] is None:
            found[workers.get(entry["saved"].candidate["attempt"])] = 1
    for saved in stored:
        names.setdefault(locator(saved), {})[saved.record.author] = 1
    for row in trace.memory:
        if row["kind"] == "wrote" and row["evidence"] in names:
            names[row["evidence"]][workers.get(row["attempt"])] = 1

    same = {}

    def first(name):
        while name in same:
            name = same[name]
        return name

    conflicts = 0
    for found in names.values():
        known = [name for name in found if name is not None]
        conflicts += len(known) > 1
        for name in known[1:]:
            if first(name) != first(known[0]):
                same[first(name)] = first(known[0])
    return [dict(row, **{field: first(row[field]) for field in ("worker", "by") if field in row})
            for row in trace.memory], conflicts


def _handoffs(trace, stored, log, workers, labels):
    ran = {(row["issue"], row["attempt"]) for row in trace.job if row["kind"] == "started"}
    attempts = reuse.collect(list(enumerate(log, 1)), ran).attempts.values()
    found = {}
    for saved in stored:
        found.setdefault(record_id(saved), []).append(saved)
    for entry in trace.handoffs:
        want, source = entry["saved"], locator(entry["saved"])
        copies = found.pop(record_id(want), [])
        # The approved record also knows its service, which is no part of the content.
        kept = [(copy.key, copy.candidate, copy.record) for copy in copies] == [
            (want.key, want.candidate, want.record)]
        have = copies[0] if kept else None
        # What the launcher vouched for, against what a reader finds in memory now.
        task = load_task(entry["task"]) if entry["corrects"] is None else unbound(entry["task"])[1]
        vouched = {(known.origin, known.author, known.digest) for known in task.sources.values()}
        cited = {(row["origin"], row["author"], row["digest"])
                 for row in want.candidate["citations"]}
        still = {(row["origin"], row["author"], row["digest"])
                 for row in have.candidate["citations"]} if have else set()
        author = entry["task"]["attempt"]["actor"]
        decision, landing = entry["outcome"] or (None, None)
        old = entry["corrects"]
        origin, assigned = "reconciliation", author
        if old is None:
            attempt = want.candidate["attempt"]
            origin, assigned = labels["attempt"].get(attempt), workers.get(attempt)
        same = bool(have) and have.record.author == author
        yield dict(
            handoff=labels["evidence"][source], issue=labels["issue"][want.candidate["issue"]],
            kind=_word(want.candidate["kind"], KINDS), recorded_by=labels["worker"][author],
            made_in=origin, stored_as_approved=kept,
            # None means that nobody recorded who was assigned.
            author_kept=None if same and assigned is None else same and author == assigned,
            citations=len(cited), citations_kept=len(cited & vouched & still),
            other_workers=_used(attempts, source),
            review=_word(decision, VERDICTS), landing=_word(landing, LANDINGS),
            corrects=None if old is None else labels["evidence"]["handoff:%d" % old],
            link_kept=None if old is None else bool(have) and (
                old in disputes(have.candidate)
                and any(origin == "handoff:%d" % old for origin, _, _ in still)))
    if found:
        raise ValueError("memory holds a record that nobody approved here")


def _review(events, author, head):
    """What others decided about one revision, by the rules of `outcomes`. A single rejection
    counts, whatever came later. None without a decision. Without an author nobody can tell
    whether a decision was independent, so it is unknown."""
    claimed = [(event["x_reviewer"], event["x_decision"]) for event in events
               if event["kind"] == "review" and event["revision"] == head
               and event.get("x_independent") == "true" and "x_finding" in event
               and event.get("x_decision") in ("accepted", "rejected") and event.get("x_reviewer")]
    if claimed and not author:
        return "unknown"
    found = {decision for reviewer, decision in claimed if reviewer.lower() != author.lower()}
    return "disputed" if len(found) > 1 else found.pop() if found else None


def _attempts(trace, workers, labels):
    for start in trace.runs:
        if start["kind"] != "started":
            continue
        name = start["attempt"]
        events = [event for event in trace.runs if event["attempt"] == name]
        head = trace.heads.get(name)
        checks = [(revision, _word(result, CHECKS))
                  for attempt, revision, result in trace.checks if attempt == name]
        last = next((result for revision, result in reversed(checks) if revision == head), None)
        looks = [row["status"] for row in trace.memory
                 if row["kind"] == "lookup" and row["attempt"] == name]
        save = _word(trace.saves.get(name), SAVES)
        review = _review(events, start.get("x_author"), head)
        landed = any(event["kind"] == "landed" for event in events)
        # None means that the log does not say, which is neither a success nor a failure.
        memory_failed = (True if any(look in reuse.DEGRADED for look in looks) or save in UNSAVED
                         else False if looks and save else None)
        job_failed = (True if last == "failed" or review in ("rejected", "disputed") or not landed
                      else False if last and review != "unknown" else None)
        yield dict(
            attempt=labels["attempt"][name], issue=labels["issue"][start["issue"]],
            worker=labels["worker"].get(workers.get(name)), lookup=looks[-1] if looks else None, save=save,
            checks=[result for _, result in checks], last_check=last, review=review, landed=landed,
            memory_failed=memory_failed, job_failed=job_failed)


def build(trace, stored):
    """Join a trace with the records that a separate client read back from memory."""
    workers = {row["attempt"]: row["worker"] for row in trace.memory if row["kind"] == "assigned"}
    labels = dict(
        issue=_labels((*(row["issue"] for row in (*trace.job, *trace.runs)),
                       *(entry["saved"].candidate["issue"] for entry in trace.handoffs)), "issue"),
        attempt=_labels((e["attempt"] for e in trace.runs if e["kind"] == "started"), "attempt"),
        # An author who was never assigned still gets a label, and is reported as a mismatch.
        worker=_labels((*workers.values(), *(entry["task"]["attempt"]["actor"]
                                             for entry in trace.handoffs)), "worker"),
        # The same order of first mention as in the memory report, then what it did not log.
        evidence=_labels((
            *(name for row in trace.memory for name in (
                [row["evidence"]] if row["kind"] == "wrote" else row.get("evidence", ()))),
            *(name for entry in trace.handoffs for name in (locator(entry["saved"]), *(
                [] if entry["corrects"] is None else ["handoff:%d" % entry["corrects"]])))),
            "evidence"))
    log, conflicts = _one_worker(trace, stored, workers)
    memory = reuse.build(list(enumerate(trace.job, 1)), list(enumerate(log, 1)))
    card = scorecard.build(trace.job)
    attempts = list(_attempts(trace, workers, labels))
    handoffs = list(_handoffs(trace, stored, log, workers, labels))
    quadrants = {name: sum((row["memory_failed"], row["job_failed"]) == pair for row in attempts)
                 for name, pair in dict(neither=(False, False), memory_only=(True, False),
                                        job_only=(False, True), both=(True, True)).items()}
    quadrants["unknown"] = len(attempts) - sum(quadrants.values())
    tokens = {row["attempt"]: row["tokens"] for row in trace.memory if row["kind"] == "usage"}
    costs = []
    for name, label in labels["issue"].items():
        if name not in card["issues"]:
            continue
        own = [e["attempt"] for e in trace.runs if e["kind"] == "started" and e["issue"] == name]
        known = [tokens[a] for a in own if a in tokens]
        actual = card["issues"][name]["cost"]["actual"]
        costs.append(dict(issue=label, attempts=len(own), tokens=sum(known) if known else None,
                          tokens_covered=len(known), actual_usd=actual["usd"],
                          usd_covered=actual["attempts_covered"]))
    ran = len(attempts)
    gaps = [
        ("worker assignments", sum(row["worker"] is None for row in attempts), ran, "attempts"),
        ("lookups", sum(row["lookup"] is None for row in attempts), ran, "attempts"),
        ("handoff results", sum(row["save"] is None for row in attempts), ran, "attempts"),
        ("check of the last revision", sum(row["last_check"] is None for row in attempts), ran,
         "attempts"),
        ("reviews", sum(row["review"] == "unknown" for row in attempts), ran, "attempts"),
        ("handoff authors", conflicts, len(handoffs), "handoffs"),
        ("lookup latency", memory["lookups"]["ms"]["missing"], memory["lookups"]["count"], "lookups"),
        ("lookup tokens", memory["lookups"]["tokens"]["missing"], memory["lookups"]["count"], "lookups"),
        ("attempt tokens", ran - sum(c["tokens_covered"] for c in costs), ran, "attempts"),
        ("actual cost", ran - sum(c["usd_covered"] for c in costs), ran, "attempts"),
        ("failures", sum(row["missing"] for row in memory["failures"].values()), ran, "attempts"),
        *(("evidence " + stage, row["missing"], row["issues"], "issues")
          for stage, row in memory["stages"].items()),
        ("landed outcomes", trace.reads.count(False), len(trace.reads), "reads of GitHub"),
        ("comparison with memory off", memory["comparison"]["issues"] - memory["comparison"]["compared"],
         memory["comparison"]["issues"], "issues"),
    ]
    return dict(
        schema=SCHEMA, simulated=True, as_of_minute=memory["as_of_minute"],
        handoffs=handoffs, attempts=attempts,
        failures=quadrants, costs=costs,
        unavailable=[dict(measure=name, missing=missing, of=of, unit=unit)
                     for name, missing, of, unit in gaps if missing],
        outcomes=dict(landed=card["summary"]["outcomes"]["landed"],
                      accepted=card["summary"]["outcomes"]["accepted"],
                      reopened=card["summary"]["outcomes"]["reopened"], issues=len(costs)),
        writes=dict(approved=len(handoffs), found=len(stored),
                    as_approved=sum(row["stored_as_approved"] for row in handoffs),
                    routine_not_saved=trace.routine,
                    telemetry_events_kept_local=len(trace.job) + len(trace.memory) + len(trace.runs)),
        memory=memory)


def to_json(report):
    return json.dumps(report, indent=2, sort_keys=True) + "\n"


def _say(value):
    if value is None:
        return "-"
    return {True: "yes", False: "no"}[value] if type(value) is bool else str(value).replace("_", " ")


def _known(value):
    return "unknown" if value is None else value


def to_markdown(report):
    memory, outcomes, writes = report["memory"], report["outcomes"], report["writes"]
    stages, missed, repeats = memory["stages"], memory["missed"], memory["failures"]
    used, split = memory["reuse"], report["failures"]
    lines = [
        "# Handoff reuse report", "",
        "**Simulated.** Two synthetic workers, observed through minute %d. Labels stand for names. "
        "Definitions are in the README." % report["as_of_minute"], "",
        "Issues landed: %d of %d. Reopened after that: %d. Accepted at the end: %d."
        % (outcomes["landed"], outcomes["issues"], outcomes["reopened"], outcomes["accepted"]), "",
        "## Origin of each handoff", "",
        "Compared with what a separate client read back from memory. A reconciliation is no attempt of a "
        "worker. It saves a correction after reading what landed.", "",
    ]
    lines += table(["Handoff", "Issue", "Made in", "Kind", "Recorded by", "Stored as approved", "Author kept",
                    "Evidence kept", "Corrects", "Link kept"], [
        [row["handoff"], row["issue"], _say(_known(row["made_in"])), row["kind"], row["recorded_by"],
         _say(row["stored_as_approved"]),
         _say(_known(row["author_kept"])), "%d of %d" % (row["citations_kept"], row["citations"]),
         _say(row["corrects"]), _say(row["link_kept"])] for row in report["handoffs"]])
    lines += [
        "## Handoffs actually used", "",
        "How many **other** workers got how far with each one, then what became of the work it came from.", "",
    ]
    lines += table(["Handoff", "Retrieved", "Read", "Cited", "Verified", "Review", "Landing"], [
        [row["handoff"], *(row["other_workers"][stage] for stage in STAGES), _say(row["review"]),
         _say(row["landing"])] for row in report["handoffs"]])
    lines += [
        "Verified uses between workers: %d, in %d accepted issues. Observed in %d of %d issues."
        % (used["pairs"], used["in_accepted_issues"], used["observed"], used["issues"]), "",
        "Missed: %d of %d handoffs from another worker were available and never read. %s" % (
            missed["missed"], missed["available"], " ".join(
                "%s on %s (%s)." % (row["evidence"], row["issue"], reuse.REASONS[row["reason"]])
                for row in missed["handoffs"])), "",
        "## Memory failures and job failures", "",
        "A memory failure is a lookup or a save that did not work. A job failure is a failed check or "
        "a rejection of the last revision, or no landing. Neither is counted as the other.", "",
    ]
    lines += table(["Attempt", "Issue", "Worker", "Lookup", "Save", "Memory failed", "Checks", "Review",
                    "Landed", "Job failed"], [
        [row["attempt"], row["issue"], _say(_known(row["worker"])), _say(row["lookup"]),
         _say(row["save"]),
         _say(_known(row["memory_failed"])), ", ".join(row["checks"]) or "-", _say(row["review"]),
         _say(row["landed"]), _say(_known(row["job_failed"]))] for row in report["attempts"]])
    lines += [
        "Only memory failed: %d. Only the job failed: %d. Both: %d. Neither: %d. "
        "Not known: %d." % tuple(split[name] for name in (
            "memory_only", "job_only", "both", "neither", "unknown")), "",
        "Repeat failures: %d of %d recorded failures had already happened in an earlier attempt."
        % (sum(row["repeated"] for row in repeats.values()),
           sum(row["failures"] for row in repeats.values())), "",
        "## Costs", "",
    ]
    lines += table(["Issue", "Attempts", "Tokens", "Actual USD"], [
        [row["issue"], row["attempts"], "%s (%d of %d)" % (
            _say(row["tokens"]), row["tokens_covered"], row["attempts"]),
         "%s (%d of %d)" % (_say(row["actual_usd"]), row["usd_covered"], row["attempts"])]
        for row in report["costs"]])
    lines += [
        "The brackets show how many attempts have a figure. The %d lookups with a figure returned at most "
        "%s tokens together." % (memory["lookups"]["tokens"]["recorded"],
                                 _say(memory["lookups"]["tokens"]["total"])), "",
        "## Unavailable measurements", "",
    ]
    lines += table(["Measure", "Missing"], [
        [row["measure"].capitalize(), "%d of %d %s" % (row["missing"], row["of"], row["unit"])]
        for row in report["unavailable"]])
    lines += [
        "## Writes to memory", "",
        "%d approved records were written. A reader found %d, and %d of the approved ones unchanged "
        "and once. %d results and outcomes held nothing new and were not saved. All %d "
        "telemetry events stayed in local files." % (
            writes["approved"], writes["found"], writes["as_approved"], writes["routine_not_saved"], writes["telemetry_events_kept_local"]), "",
        "Evidence available on %d of %d issues with memory. This is one invented story. It shows that the "
        "measures work and says nothing about how much memory helps." % (
            stages["available"]["observed"], stages["available"]["issues"]), "",
    ]
    return "\n".join(lines)
