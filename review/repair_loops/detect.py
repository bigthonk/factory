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
    "continue": "no failure of the current revision repeats across near-identical attempts",
    "none": "landing observed",
}

# Only values that change on every run. Other numbers can be what tells two failures apart.
VOLATILE = [(re.compile(pattern, flags), replacement) for pattern, replacement, flags in (
    (r"\x1b\[[0-9;]*[A-Za-z]", "", 0),
    (r"^\s*\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?\]?", "", re.M),
    (r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", "<uuid>", re.I),
    (r"\bat 0x[0-9a-f]{6,}\b", "at <address>", re.I),
    (r"/(?:tmp[a-z0-9_]{8}|tmp\.[A-Za-z0-9]{6,}|pytest-of-[^\s/]+/pytest-\d+)(?![\w.])", "/<temporary>", 0),
    (r"(File \"[^\"\n]+\", line )\d+", r"\1<line>", 0),
    (r"(\.(?:py|js|jsx|ts|tsx|go|rs|c|cc|cpp|h|java|kt|rb|php|cs|swift|sh)):\d+(?::\d+)?\b",
     r"\1:<line>", 0),
    (r"\b(in|took) \d+\.\d+ ?(?:ms|s|seconds)\b", r"\1 <time>", 0),
    (r"\s+", " ", 0),
)]


def normalize(error):
    for pattern, replacement in VOLATILE:
        error = pattern.sub(replacement, error)
    return error.strip()


class Failure(namedtuple("Failure", "check test error occurrence", defaults=(1,))):
    """One normalized check failure. Equal only if check, test and error all agree.

    Errors in one result that differ only in what was normalized count up as occurrences.
    """
    kind = "check"

    def describe(self):
        digest = hashlib.sha256(json.dumps(self).encode()).hexdigest()[:12]
        return {"kind": self.kind, "id": digest, **self._asdict()}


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
            self.complete = complete is not False
            return
        for item in listed or []:
            failure = (text(item, "check"), optional(item, "test"), optional(item, "error"))
            cause = optional(item, "cause")
            if cause not in (None, "infrastructure"):
                raise ValueError("'cause' must be 'infrastructure' or absent")
            if cause:
                self.infrastructure.add(Failure(*failure))
            elif not failure[2] or not normalize(failure[2]):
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

    def __init__(self, event, order):
        self.revision, self.order = event["revision"], order
        self.base = optional(event, "base")
        diff = event.get("patch")
        if diff is not None and not isinstance(diff, str):
            raise ValueError("expected text in 'patch'")
        self.patch = None if diff is None else patches.parse(diff)
        self.runs = []       # (order, Run)
        self.reported = {}   # finding ID -> [(order, event ID)]
        self.findings = set()  # reported on this revision and still unresolved
        self.fixed = set()     # confirmed fixed on this revision
        self.open = set()      # unresolved in the router's view when this revision was replaced
        self.warned = {}       # signal -> order of the event that completed the warning
        self.reset, self.status, self.unsure = None, "no repeat", []

    def observe(self, event, order, change):
        if event["kind"] in ("passed", "failed"):
            self.runs.append((order, Run(event)))
        elif event["kind"] in ("review", "adjudication"):
            for item in event.get("findings", []):
                if event["kind"] == "review":
                    self.reported.setdefault(item["id"], []).append((order, event["id"]))
            unresolved = {f["id"] for f in change.unresolved()}
            self.findings = {Finding(key) for key in self.reported if key in unresolved}
            self.fixed = {key for key, f in change.findings.items()
                          if f["status"] == "fixed" and f["closed"]["revision"] == self.revision}

    def unstable(self):
        """Failures absent from a complete result for the very same revision."""
        complete = [run.failures for _, run in self.runs if run.complete]
        return {f for _, run in self.runs for f in run.failures
                if any(f not in failures for failures in complete)}

    def signals(self):
        failures = {f for _, run in self.runs for f in run.failures} - self.unstable()
        return sorted(failures, key=lambda f: (f.check, f.test or "", f[2:])) + sorted(self.findings)

    def evidence(self, signal):
        """Where this attempt showed the signal, oldest first, as (order, event ID)."""
        if signal.kind == "finding":
            return self.reported.get(signal.id, [])
        return [(order, run.event) for order, run in self.runs if signal in run.failures]

    def latest(self):
        """(failures now, whether absence means fixed), from the last complete result onward."""
        start = max((i for i, (_, run) in enumerate(self.runs) if run.complete), default=None)
        runs = [run for _, run in self.runs[start or 0:]]
        settled = start is not None and not any(run.unidentified for run in runs)
        return {f for run in runs for f in run.failures}, settled

    def unidentified(self):
        return any(run.unidentified for _, run in self.runs)

    def missing(self):
        """What was not observed. None of it counts for or against a repeat."""
        gaps = []
        if not self.runs:
            gaps.append("no check result")
        if self.runs and not self.signals() and not self.latest()[1] and not self.unidentified():
            gaps.append("no complete result; rerun the check before changing the patch")
        gaps += [f"failure details incomplete in {run.event}" for _, run in self.runs if run.unidentified]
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
                 for _, run in self.runs for f in sorted(run.infrastructure, key=repr)]
        aside += [dict(f.describe(), reason="absent from another result for the same revision",
                       events=[event for _, event in self.evidence(f)])
                  for f in sorted(self.unstable(), key=repr)]
        return {
            "revision": self.revision, "base": self.base,
            "paths": None if self.patch is None else sorted(self.patch.paths),
            "results": [run.event for _, run in self.runs],
            "status": self.status, "restart": self.reset,
            "failures": [dict(f.describe(), events=[e for _, e in self.evidence(f)]) for f in failures],
            "findings_reported": sorted(f.id for f in self.findings),
            "findings_not_rechecked": sorted(self.open - set(self.reported)),
            "set_aside": aside, "missing": self.missing(), "undecided": self.unsure}


def all_known(*answers):
    """False if any answer is False, else None if any is unknown, else True."""
    return False if False in answers else None if None in answers else True


def repeats(earlier, current, signal):
    """Whether two attempts share a failure, base and patch, with the patch evidence."""
    if earlier.evidence(signal) and signal not in earlier.signals():
        shown = False  # unstable, or a finding settled on that revision
    elif signal in earlier.signals():
        shown = True
    elif signal.kind == "finding":
        shown = False  # nobody had reported it, so the attempt was not a failed repair of it
    else:
        shown = None if not earlier.runs or earlier.unidentified() else False
    base = None if None in (earlier.base, current.base) else earlier.base == current.base
    near, distance = None, None
    if shown is not False and base is not False and earlier.patch and current.patch:
        near, distance = patches.compare(earlier.patch, current.patch)
    return all_known(shown, base, near), distance


class History:
    """The attempts at one issue since it last made progress."""

    def __init__(self, threshold):
        self.threshold = threshold
        self.window, self.warnings, self.avoidable = [], [], []
        self.base, self.outstanding, self.unexplained = None, set(), False

    def progress(self, attempt):
        """Why earlier attempts no longer count, if they do not."""
        failing, settled = attempt.latest()
        if attempt.base is not None:
            changed = self.base is not None and attempt.base != self.base
            self.base = attempt.base
            if changed:
                self.outstanding, self.unexplained = failing, attempt.unidentified()
                return "the base changed"
        gone, new = self.outstanding - failing, failing - self.outstanding
        passed = settled and not failing and (gone or self.unexplained)
        if settled:
            self.outstanding, self.unexplained = failing, False
        else:
            self.outstanding |= failing
            self.unexplained |= attempt.unidentified()
        if passed:
            return "the checks passed"
        if settled and gone and not new:
            return "fixed without a new failure: " + ", ".join(sorted(f.describe()["id"] for f in gone))
        if attempt.fixed:
            return "finding fixed: " + ", ".join(sorted(attempt.fixed))
        return None

    def add(self, attempt):
        attempt.reset = self.progress(attempt)
        if attempt.reset:
            self.window = []
        for signal in attempt.signals():
            answers = [(earlier, *repeats(earlier, attempt, signal)) for earlier in self.window]
            hits = [(earlier, distance) for earlier, answer, distance in answers if answer]
            unknown = [earlier.revision for earlier, answer, _ in answers if answer is None]
            if len(hits) + 1 >= self.threshold:
                self.warn(attempt, signal, hits)
            elif len(hits) + len(unknown) + 1 >= self.threshold:
                attempt.unsure.append(dict(signal.describe(), compared_with=unknown))
        if attempt.warned:
            attempt.status = "repeat"
        elif attempt.unsure or not attempt.runs or not attempt.latest()[1] and (
                attempt.unidentified() or not attempt.signals()):
            attempt.status = "cannot tell"
        self.window.append(attempt)

    def warn(self, attempt, signal, hits):
        # Late results still show a loop, but only an earlier warning could have saved an attempt.
        times = sorted(earlier.evidence(signal)[0][0] for earlier, _ in hits)
        attempt.warned[signal] = max(attempt.evidence(signal)[0][0], times[self.threshold - 2])
        warned_before = any(earlier.warned.get(signal, attempt.order) < attempt.order
                            for earlier in self.window)
        if warned_before and attempt.revision not in self.avoidable:
            self.avoidable.append(attempt.revision)
        action = "independent review" if warned_before or signal.kind == "finding" else "targeted repro"
        rows = [dict(revision=earlier.revision, events=[e for _, e in earlier.evidence(signal)], **distance)
                for earlier, distance in hits]
        rows.append({"revision": attempt.revision, "events": [e for _, e in attempt.evidence(signal)]})
        self.warnings.append({
            "revision": attempt.revision, "action": action, "repeated": signal.describe(),
            "attempts": rows, "base": attempt.base, "paths": sorted(attempt.patch.paths),
            "unresolved_findings": sorted(attempt.open)})


def analyze(attempts, change, threshold):
    history = History(threshold)
    for attempt in attempts.values():
        history.add(attempt)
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
    for order, event in enumerate(events):
        if event["id"] in seen:
            continue
        seen.add(event["id"])
        issue, kind = event["issue"], event["kind"]
        try:
            if kind == "started":
                changes[issue], attempts[issue] = Change(event, limit), {}
            else:
                changes[issue].apply(event)
            if kind in ("started", "revised"):
                attempts[issue][event["revision"]] = Attempt(event, order)
            elif kind != "landed":
                attempts[issue][event["revision"]].observe(event, order, changes[issue])
        except ValueError as error:
            raise ValueError(f"event {event['id']!r}: {error}") from None
        change = changes[issue]
        attempts[issue][change.head].open = {f["id"] for f in change.unresolved()}
    return {"mode": "advice only", "repeats": threshold,
            "issues": {issue: analyze(attempts[issue], change, threshold)
                       for issue, change in changes.items()}}
