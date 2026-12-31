"""Find repair attempts that repeat a failure with nearly the same patch. Advice only."""
from collections import namedtuple
import hashlib
import json
import re

from review.route import Change, route, text
from review.repair_loops import patches

REASONS = {
    "independent review": "a reported finding, or a failure already warned about, survived another "
                          "near-identical attempt",
    "targeted repro": "the same failure survived a near-identical attempt; reproduce it alone and "
                      "state a new hypothesis before the next attempt",
    "cannot tell": "observations are missing; this is not a sign that the attempts differ",
    "continue": "no failure of the current revision repeats often enough for a warning",
    "none": "landing observed",
}

# Only values that change on every run. Other numbers can be what tells two failures apart.
VOLATILE = [(re.compile(pattern, flags), replacement) for pattern, replacement, flags in (
    (r"\x1b\[[0-9;]*[A-Za-z]", "", 0),
    (r"^[ \t]*\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?\]?", "", re.M),
    (r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", "<uuid>", re.I),
    (r"\bat 0x[0-9a-f]{6,}\b", "at <address>", re.I),
    # Generated names directly inside a system temporary directory. In a project, tmp is just a name.
    (r"(?:(?<=[\s\"'`=:(\[<,])|^)((?:/private)?(?:/tmp|/var/tmp|/var/folders/[^\s/]+/[^\s/]+/T))/"
     r"(?:tmp[a-z0-9_]{8}|tmp\.(?=[a-z]*[A-Z0-9])[A-Za-z0-9]{10}|pytest-of-[^\s/]+/pytest-\d+)(?![\w.])",
     r"\1/<temporary>", 0),
    (r"(File \"[^\"\n]+\", line )\d+", r"\1<line>", 0),
    (r"(\.(?:py|js|jsx|ts|tsx|go|rs|c|cc|cpp|h|java|kt|rb|php|cs|swift|sh)):\d+(?::\d+)?\b",
     r"\1:<line>", 0),
    (r"\b(in|took) \d+\.\d+ ?(?:ms|s|seconds)\b", r"\1 <time>", 0),
    (r"\r\n", "\n", 0),
)]


def normalize(error):
    for pattern, replacement in VOLATILE:
        error = pattern.sub(replacement, error)
    return error.strip("\n")  # other whitespace can be the very thing a test compares


class Failure(namedtuple("Failure", "check test error occurrence", defaults=(1,))):
    """One normalized check failure. Equal only if check, test and error all agree.

    Errors in one result that differ only in what was normalized count up as occurrences.
    """
    kind = "check"

    def describe(self):
        digest = hashlib.sha256(json.dumps(self).encode()).hexdigest()[:12]
        return {"kind": self.kind, "id": digest, **self._asdict()}


def namesake(one, two):
    """Whether two records may be one failure, because just one of them has a test name."""
    return (one.check, one.error) == (two.check, two.error) and (one.test is None) != (two.test is None)


def absent(failure, mine, theirs):
    """Whether `theirs` surely lacks a failure from `mine`."""
    return failure not in theirs and not any(namesake(failure, f) for f in theirs - mine)


class Finding(namedtuple("Finding", "id")):
    kind = "finding"

    def describe(self):
        return {"kind": self.kind, "id": self.id}


def optional(record, key):
    """A missing or null value is unknown. Any other value must be nonempty text."""
    return None if record.get(key) is None else text(record, key)


class Run:
    """One check result for a revision."""

    def __init__(self, event):
        self.event = event["id"]
        self.failures, self.infrastructure, self.unidentified = set(), set(), 0
        listed, complete, seen = event.get("failures"), event.get("complete"), set()
        if listed is not None and not isinstance(listed, list):
            raise ValueError("expected a list in 'failures'")
        if complete is not None and type(complete) is not bool:
            raise ValueError("'complete' must be true or false")
        if event["kind"] == "passed":
            if listed:
                raise ValueError("a passing result lists failures")
            if event.get("complete", True) is not True:
                # The router takes every pass as a full one, so a partial pass must not get that far.
                raise ValueError("a passing result covers every check; do not record a partial pass")
            self.complete = True
            return
        for item in listed or []:
            failure = (text(item, "check"), optional(item, "test"), optional(item, "error"))
            cause = optional(item, "cause")
            if cause not in (None, "infrastructure"):
                raise ValueError("'cause' must be 'infrastructure' or absent")
            if cause:
                self.infrastructure.add(Failure(*failure))
            elif not failure[2] or not normalize(failure[2]).strip():
                self.unidentified += 1
            elif failure not in seen:
                seen.add(failure)
                same = (*failure[:2], normalize(failure[2]))
                self.failures.add(Failure(*same, 1 + sum(f[:3] == same for f in self.failures)))
        self.unidentified += not listed
        # A runner that broke, or a failure without details, may hide others.
        self.complete = complete is True and not self.infrastructure and not self.unidentified


class Attempt:
    """One submitted revision with everything observed about it, whenever that arrived."""

    def __init__(self, event, known):
        self.revision, self.known = event["revision"], known  # known: warnings given before this began
        self.base = optional(event, "base")
        diff = event.get("patch")
        if diff is not None and not isinstance(diff, str):
            raise ValueError("expected text in 'patch'")
        self.patch = None if diff is None else patches.parse(diff)
        self.distances = {}    # later revision -> patches.compare()
        self.runs, self.failures, self.unstable, self.unnamed = [], set(), set(), set()
        self.reported = {}     # finding ID -> events that reported or upheld it on this revision
        self.findings = set()  # reported on this revision and still unresolved
        self.fixed = set()     # unresolved until it was confirmed fixed on this revision
        self.open = set()      # unresolved in the router's view when this revision was replaced
        self.judge()

    def judge(self):
        """Forget earlier conclusions. New results can change them."""
        self.warned, self.reset, self.status, self.unsure = set(), None, "no warning", []

    def observe(self, event, change, unresolved_before):
        if event["kind"] in ("passed", "failed"):
            self.runs.append(Run(event))
            self.sort_failures()
            return
        if event["kind"] == "review":
            confirmed = [item["id"] for item in event.get("findings", [])]
        else:  # the router lists only the decisions it accepted
            confirmed = [item["id"] for decisions in change.adjudications if decisions["event"] == event["id"]
                         for item in decisions["decisions"] if item["decision"] == "uphold"]
        for key in confirmed:
            self.reported.setdefault(key, []).append(event["id"])
        unresolved = {f["id"] for f in change.unresolved()}
        # The router closes findings only on the latest revision, so this never rewrites older attempts.
        closed = unresolved_before - unresolved
        self.findings -= {Finding(key) for key in closed}
        self.findings |= {Finding(key) for key in unresolved.intersection(confirmed)}
        self.fixed |= {key for key in closed if change.findings[key]["status"] == "fixed"}
        self.fixed -= unresolved.intersection(confirmed)

    def sort_failures(self):
        every = {f for run in self.runs for f in run.failures}
        # Unstable means absent from a complete result for the very same revision.
        self.unstable = {f for run in self.runs for f in run.failures if any(
            other.complete and absent(f, run.failures, other.failures) for other in self.runs)}
        # A rerun that lost the test name shows one of the named failures again, not another one.
        self.unnamed = {f for f in every - self.unstable if f.test is None and any(
            namesake(f, g) and not any({f, g} <= run.failures for run in self.runs) for g in every)}
        self.failures = every - self.unstable - self.unnamed

    def signals(self):
        return sorted(self.failures, key=lambda f: (f.check, f.test or "", f[2:])) + sorted(self.findings)

    def evidence(self, signal):
        """The events in which this attempt showed the signal, oldest first."""
        if signal.kind == "finding":
            return self.reported.get(signal.id, [])
        return [run.event for run in self.runs if signal in run.failures]

    def shows(self, signal, beside):
        """Whether this attempt has the signal, or None if that was not observed.

        `beside` holds the failures of the attempt it is compared with.
        """
        if signal in self.failures or signal in self.findings:
            return True
        if signal.kind == "finding":  # an open finding stays open until someone checks it again
            return None if signal.id in self.open - set(self.reported) else False
        if any(run.complete and absent(signal, beside, run.failures) for run in self.runs):
            return False
        return None

    def settled(self):
        """Whether every failure of this attempt is known."""
        return any(run.complete for run in self.runs) and not self.unidentified()

    def clean(self):
        return self.settled() and not self.failures and not self.unstable

    def beats(self, earlier):
        """Whether an earlier attempt surely had a failure that this one lacks."""
        return self.clean() and earlier.unidentified() or any(
            absent(f, earlier.failures, self.failures | self.unstable)
            for f in earlier.failures - self.unnamed)

    def unidentified(self):
        return any(run.unidentified for run in self.runs)

    def distance(self, later):
        if later.revision not in self.distances:
            self.distances[later.revision] = patches.compare(self.patch, later.patch)
        return self.distances[later.revision]

    def missing(self):
        """What was not observed. None of it counts for or against a repeat."""
        gaps = []
        if not self.runs:
            gaps.append("no check result")
        if self.runs and not self.settled() and not self.unidentified():
            gaps.append("no complete result; other failures may be hidden" if self.failures else
                        "no complete result; rerun the check before changing the patch")
        gaps += [f"failure details incomplete in {run.event}" for run in self.runs if run.unidentified]
        if self.base is None:
            gaps.append("base not recorded")
        if self.patch is None:
            gaps.append("patch not recorded")
        elif self.patch.opaque:
            gaps.append("patch has binary content")
        return gaps

    def summary(self):
        failures = [f for f in self.signals() if f.kind == "check"]
        aside = [dict(f.describe(), reason="infrastructure", events=[run.event])
                 for run in self.runs for f in sorted(run.infrastructure, key=repr)]
        aside += [dict(f.describe(), reason="absent from another result for the same revision",
                       events=self.evidence(f))
                  for f in sorted(self.unstable, key=repr)]
        aside += [dict(f.describe(), reason="a rerun without the test name", events=self.evidence(f))
                  for f in sorted(self.unnamed, key=repr)]
        return {
            "revision": self.revision, "base": self.base,
            "paths": None if self.patch is None else sorted(self.patch.paths),
            "results": [run.event for run in self.runs],
            "status": self.status, "restart": self.reset,
            "failures": [dict(f.describe(), events=self.evidence(f)) for f in failures],
            "findings_reported": sorted(f.id for f in self.findings),
            "findings_not_rechecked": sorted(self.open - set(self.reported)),
            "set_aside": aside, "missing": self.missing(), "undecided": self.unsure}


def all_known(*answers):
    """False if any answer is False, else None if any is unknown, else True."""
    return False if False in answers else None if None in answers else True


def repeats(earlier, current, signal):
    """Whether two attempts share a failure, base and patch, with the patch evidence."""
    base = None if None in (earlier.base, current.base) else earlier.base == current.base
    known = all_known(base, earlier.shows(signal, current.failures), current.shows(signal, earlier.failures))
    if known is False or earlier.patch is None or current.patch is None:
        return all_known(known, None), None
    near, distance = earlier.distance(current)
    return all_known(known, near), distance


class History:
    """The attempts at one issue since it last made progress."""

    def __init__(self, threshold):
        self.threshold = threshold
        self.window, self.warnings, self.avoidable = [], [], []
        self.recovered = 0  # attempts in the window up to the last full pass
        self.doubtful = set()  # attempts that may have come before the progress that restarted the window
        self.base, self.unexplained = None, False
        self.failure_sets = []  # last settled result and each incomplete result since then

    def progress(self, attempt):
        """Start over if the attempt made progress, and return the reason."""
        failing, settled = attempt.failures, attempt.settled()
        outstanding, unexplained = set().union(*self.failure_sets), self.unexplained
        gone = {f for f in outstanding - attempt.unnamed
                if absent(f, outstanding, failing | attempt.unstable)}
        rebased = attempt.base is not None and self.base not in (None, attempt.base)
        reasons = []  # (reason, how many attempts surely came before this progress)
        if rebased:
            reasons.append(("the base changed", self.up_to(lambda earlier: earlier.base is not None)))
        # Undoing a step back is not progress. The result must beat every attempt since the last one.
        # An earlier full pass is no rival for a result that fails again.
        rivals = [(i, earlier) for i, earlier in enumerate(self.window)
                  if (attempt.clean() or i >= self.recovered) and not attempt.beats(earlier)]
        if settled and not any(earlier.settled() and not earlier.unstable for _, earlier in rivals):
            before = rivals[0][0] if rivals else len(self.window)
            if attempt.clean() and (gone or unexplained):
                reasons.append(("the checks passed", before))
            # The remaining failures must have appeared together. Combining incomplete
            # results with earlier ones can make a swap look like a partial fix.
            elif gone and any(failing <= previous for previous in self.failure_sets):
                names = ", ".join(sorted(f.describe()["id"] for f in gone))
                reasons.append(("fixed without a new failure: " + names, before))
        if attempt.fixed:
            reasons.append(("finding fixed: " + ", ".join(sorted(attempt.fixed)),
                            self.up_to(lambda earlier: attempt.fixed & set(earlier.reported))))

        self.base = attempt.base or self.base
        if settled or rebased:  # an unstable failure is neither fixed nor confirmed
            self.failure_sets = [failing | outstanding & attempt.unstable]
            self.unexplained = attempt.unidentified() or unexplained and bool(attempt.unstable)
        else:
            self.failure_sets.append(failing)
            self.unexplained = unexplained or attempt.unidentified()
        if reasons:
            dropped = max(before for _, before in reasons)
            self.window, self.recovered = self.window[dropped:], max(0, self.recovered - dropped)
            self.doubtful |= {earlier.revision for earlier in self.window}
        return "; ".join(reason for reason, _ in reasons) or None

    def up_to(self, test):
        """The number of attempts in the window up to the last one that meets a condition."""
        return max((i + 1 for i, earlier in enumerate(self.window) if test(earlier)), default=0)

    def comparable(self, kind):
        """A full pass ends the history of check failures, but not of findings."""
        return self.window[self.recovered:] if kind == "check" else self.window

    def add(self, attempt):
        attempt.judge()
        attempt.reset = self.progress(attempt)
        if attempt.clean():
            self.recovered = len(self.window) + 1  # the attempt itself joins the window below
        # Failures of earlier attempts matter too: an incomplete result may hide them.
        earlier_signals = [s for kind in ("check", "finding") for earlier in self.comparable(kind)
                           for s in earlier.signals() if s.kind == kind]
        for signal in dict.fromkeys(attempt.signals() + earlier_signals):
            answers = [(earlier, *repeats(earlier, attempt, signal))
                       for earlier in self.comparable(signal.kind)]
            hits = [(earlier, distance) for earlier, answer, distance in answers
                    if answer and earlier.revision not in self.doubtful]
            unknown = [earlier.revision for earlier, answer, _ in answers
                       if answer is None or answer and earlier.revision in self.doubtful]
            if len(hits) + 1 >= self.threshold:
                self.warn(attempt, signal, hits)
            elif len(hits) + len(unknown) + 1 >= self.threshold:
                attempt.unsure.append(dict(signal.describe(), compared_with=unknown))
        if attempt.warned:
            attempt.status = "repeat"
        elif attempt.unsure or not attempt.settled() and (attempt.unidentified() or not attempt.failures):
            attempt.status = "cannot tell"
        self.window.append(attempt)

    def warn(self, attempt, signal, hits):
        # Late results still show a loop, but only a warning that was already there could save an attempt.
        before = [earlier.revision for earlier in self.comparable(signal.kind)
                  if earlier.revision not in self.doubtful
                  and signal in earlier.warned and signal in attempt.known[earlier.revision]]
        attempt.warned.add(signal)
        if before and attempt.revision not in self.avoidable:
            self.avoidable.append(attempt.revision)
        rows = [dict(revision=earlier.revision, events=earlier.evidence(signal), **distance)
                for earlier, distance in hits]
        rows.append({"revision": attempt.revision, "events": attempt.evidence(signal)})
        self.warnings.append({
            "revision": attempt.revision,
            "action": "independent review" if before or signal.kind == "finding" else "targeted repro",
            "repeated": signal.describe(), "attempts": rows, "warned_before": before,
            "base": attempt.base, "paths": sorted(attempt.patch.paths),
            "unresolved_findings": sorted(attempt.open)})


def replay(attempts, threshold):
    history = History(threshold)
    for attempt in attempts.values():
        history.add(attempt)
    return history


def analyze(attempts, change, threshold):
    history = replay(attempts, threshold)
    head = attempts[change.head]
    actions = {w["action"] for w in history.warnings if w["revision"] == head.revision}
    if change.landed:
        recommendation = "none"
    elif actions:
        recommendation = "independent review" if "independent review" in actions else "targeted repro"
    else:
        recommendation = "cannot tell" if head.status == "cannot tell" else "continue"
    return {"recommendation": recommendation, "reason": REASONS[recommendation],
            "revision": head.revision, "warnings": history.warnings,
            "potentially_avoidable": history.avoidable,
            "attempts": [attempt.summary() for attempt in attempts.values()]}


def detect(events, threshold=2, limit=5):
    """Analyze review router events. The limit is the router's and decides who may close findings."""
    if type(threshold) is not int or threshold < 2:
        raise ValueError("the number of repeats must be an integer of at least 2")
    events = list(events)
    route(events, limit)  # rejects malformed or unordered input
    changes, attempts, seen = {}, {}, set()
    for event in events:
        if event["id"] in seen:
            continue
        seen.add(event["id"])
        issue, kind = event["issue"], event["kind"]
        before = {f["id"] for f in changes[issue].unresolved()} if issue in changes else set()
        try:
            if kind == "started":
                changes[issue], attempts[issue] = Change(event, limit), {}
            else:
                changes[issue].apply(event)
            if kind in ("started", "revised"):
                replay(attempts[issue], threshold)
                known = {earlier.revision: earlier.warned for earlier in attempts[issue].values()}
                attempts[issue][event["revision"]] = Attempt(event, known)
            elif kind != "landed":
                attempts[issue][event["revision"]].observe(event, changes[issue], before)
        except ValueError as error:
            raise ValueError(f"event {event['id']!r}: {error}") from None
        change = changes[issue]
        attempts[issue][change.head].open = {f["id"] for f in change.unresolved()}
    return {"mode": "advice only", "repeats": threshold,
            "issues": {issue: analyze(attempts[issue], change, threshold)
                       for issue, change in changes.items()}}
