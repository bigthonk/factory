"""Score independent reviewers on blinded changes with known defects. Reads local files only."""
import argparse
import json
import re
import statistics
import sys
from dataclasses import replace
from pathlib import Path

from review.route import choice, entries, holds, identity, route, text

HERE = Path(__file__).resolve().parent
sys.path.append(str(HERE.parents[1] / "providers"))  # its modules import each other by bare name

from config import NAME  # noqa: E402
from contract import FALLBACK_CAUSES, OPERATOR_CAUSES, PROVIDERS, Budget, is_count, strict_json  # noqa: E402
from providers.review import BlindReview  # noqa: E402

BUDGET = Budget(attempt_seconds=1200, total_seconds=1200, attempt_tokens=50000, total_tokens=50000)
SEVERITIES = ("blocker", "should-fix")
COMMON = {"id", "minute", "issue", "arm", "kind"}
# Required and optional fields. The last four kinds are local and never reach the router.
FIELDS = {
    "started": ({"author", "revision"}, set()),
    "revised": ({"author", "revision"}, set()),
    "passed": ({"revision"}, set()),
    "failed": ({"revision"}, set()),
    "review": ({"reviewer", "revision", "findings"}, {"fixed", "minutes", "cost", "model"}),
    "adjudication": ({"adjudicator", "revision", "decisions"}, {"minutes"}),
    "landed": (set(), set()),
    "requested": ({"revision"}, set()),
    "unavailable": ({"reviewer", "revision", "cause"}, {"minutes"}),
    "resumed": ({"operator"}, set()),
    "graded": ({"adjudicator", "rulings"}, {"minutes"}),
}
HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
LOCAL = ("requested", "unavailable", "resumed", "graded")


def fields(row, where, required, optional=()):
    if not isinstance(row, dict):
        raise ValueError(f"{where} must be an object")
    missing, extra = set(required) - set(row), set(row) - set(required) - set(optional)
    if missing or extra:
        raise ValueError(f"{where}: missing {sorted(missing)}, unknown {sorted(extra)}")


def name(value, where):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError(f"{where} must be a lowercase name")
    return value


def listed(value, where):
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list")
    return value


def count(row, key):
    """A whole number, or None when it was not recorded."""
    if key in row and not is_count(row[key]):
        raise ValueError(f"{key!r} must be a nonnegative integer; leave it out if unknown")
    return row.get(key)


def added(revision):
    """Added lines of a unified diff. Hunk sizes tell a file header from an added line that starts with '++'."""
    old = new = 0
    lines, wrong = [], "a hunk does not have the size its header gives"
    for line in revision["diff"]:
        hunk = HUNK.match(line)
        if old > 0 or new > 0:
            if line[:1] not in ("+", "-", " ", "\\"):
                raise ValueError(wrong)
            old -= line[0] in "- "
            new -= line[0] in "+ "
            if line[0] == "+":
                lines.append(line[1:])
        elif hunk:
            old, new = (1 if size is None else int(size) for size in hunk.groups())
        elif line[:1] in ("+", "-", " ") and not line.startswith(("+++ ", "--- ")):
            raise ValueError(wrong)
    if old or new:
        raise ValueError(wrong)
    if not any(map(HUNK.match, revision["diff"])):
        raise ValueError("a diff needs at least one hunk")
    return lines


def words(value):
    """Lowercase words with single spaces, so punctuation cannot hide a name."""
    return " " + " ".join(re.findall(r"[^\W_]+", value.lower())) + " "


class CaseReview(BlindReview):
    """A blind review that keeps out the provider of every author of the case, not only of this revision's."""

    def __init__(self, change, prior, providers):
        super().__init__(change, prior)
        self._excluded = frozenset(providers)

    def request(self, *args, **options):
        return replace(super().request(*args, **options), exclude_providers=self._excluded)

    def record(self, result):
        if result.outcome is not None and result.outcome.provider in self._excluded:
            raise ValueError("an author's provider cannot review the case")
        super().record(result)


class Study:
    """The blinded cases, the answer key and who is allowed to count as a reviewer."""

    def __init__(self, cases, key, roster):
        fields(cases, "cases", ("data", "cases"))
        fields(roster, "roster", ("arms", "models", "identities"))
        self.data, self.cases, self.key = text(cases, "data"), {}, key
        self.arms, self.models, self.people = roster["arms"], roster["models"], roster["identities"]
        for part in (key, self.arms, self.models, self.people):
            if not isinstance(part, dict):
                raise ValueError("the key and each part of the roster must be objects")
            for item in part:
                name(item, "every ID")
        for model, family in self.models.items():
            if name(family, f"family of {model}") == "person":
                raise ValueError("'person' is reserved for people and cannot be a model family")
        for who, row in self.people.items():
            person = isinstance(row, dict) and row.get("person") is True
            fields(row, who, ("person",) if person else ("provider", "model"))
            if not person:
                choice(row, "provider", PROVIDERS)
                name(row["model"], f"model of {who}")
        if not self.arms:
            raise ValueError("the roster needs at least one arm")
        for arm, reviewer in self.arms.items():
            if not isinstance(reviewer, str) or reviewer not in self.people:
                raise ValueError(f"arm {arm}: its reviewer is not in the roster")
        if len(set(self.arms.values())) != len(self.arms):
            raise ValueError("each arm needs its own reviewer")
        for case in listed(cases["cases"], "cases"):
            self.add(case)
        if set(key) != set(self.cases):
            raise ValueError("the key must cover exactly the cases, with [] for a clean control")
        for case in self.cases.values():
            self.check_key(case)
            for revision in case["revisions"]:  # nothing is scored that could not be handed out blind
                try:
                    self.packet(case["id"], revision["id"])
                except ValueError as error:
                    raise ValueError(f"{case['id']}@{revision['id']}: {error}") from None

    def add(self, case):
        fields(case, "case", ("id", "language", "risk", "criteria", "revisions"))
        for field in ("id", "language", "risk"):
            name(case[field], field)
        if case["id"] in self.cases:
            raise ValueError(f"repeated case {case['id']}")
        text(case, "criteria")
        for revision in listed(case["revisions"], "revisions"):
            fields(revision, case["id"], ("id", "author", "diff"))
            name(revision["id"], "revision")
            self.person(revision["author"])
            if not all(isinstance(line, str) for line in listed(revision["diff"], "diff")):
                raise ValueError(f"{case['id']}: each diff line must be text")
            if any(line.splitlines() not in ([], [line]) for line in revision["diff"]):
                raise ValueError(f"{case['id']}: a diff entry must be one line, without a line break")
        ids = [revision["id"] for revision in case["revisions"]]
        if not ids or len(set(ids)) != len(ids):
            raise ValueError(f"{case['id']}: needs one or more distinct revisions")
        self.cases[case["id"]] = case

    def check_key(self, case):
        defects = listed(self.key[case["id"]], "key")
        try:
            sources = [(r["id"], added(r)) for r in case["revisions"]]
        except ValueError as error:
            raise ValueError(f"{case['id']}: {error}") from None
        for defect in defects:
            fields(defect, case["id"], ("id", "severity", "revisions", "anchor", "claim"))
            where = f"{case['id']}/{name(defect['id'], 'defect')}"
            choice(defect, "severity", SEVERITIES)
            text(defect, "claim")
            anchor = text(defect, "anchor")
            present = [revision for revision, lines in sources if any(anchor in line for line in lines)]
            if not present or defect["revisions"] != present:
                raise ValueError(f"{where}: its anchor is in revisions {present}, not {defect['revisions']}")
        if len({defect["id"] for defect in defects}) != len(defects):
            raise ValueError(f"{case['id']}: repeated defect")

    def person(self, who):
        if not isinstance(who, str) or who not in self.people:
            raise ValueError(f"{who!r} is not in the roster")
        return self.people[who]

    def family(self, who, served=None):
        """Model family, 'person' for people, or None if it cannot be established."""
        row = self.person(who)
        return "person" if row.get("person") else self.models.get(served or row["model"])

    def clash(self, who, others, served=None):
        """Why `who` is not independent of `others`, given as (name, served model) pairs, or None."""
        family, taken = self.family(who, served), {self.family(*other) for other in others}
        provider = self.person(who).get("provider")
        if who in {other for other, _ in others}:
            return "same identity"
        if family == "person":
            return None
        if family is None or None in taken:
            return "model family unknown"
        if family in taken:
            return f"same model family ({family})"
        if provider and provider in {self.person(other).get("provider") for other, _ in others}:
            return f"same provider ({provider})"
        return None

    def packet(self, case_id, revision_id):
        """What a reviewer may see. The answer key is the conclusion that BlindReview holds back."""
        case = self.cases.get(case_id)
        revision = next((r for r in case["revisions"] if r["id"] == revision_id), None) if case else None
        if revision is None:
            raise ValueError(f"unknown case or revision {case_id}@{revision_id}")
        change = {
            "id": case_id, "issue": case_id, "revision": revision_id, "criteria": case["criteria"],
            "diff": "\n".join(revision["diff"]),
            "author_provider": self.person(revision["author"]).get("provider"),
        }
        visible = words(" ".join((change["criteria"], change["revision"], change["diff"])))
        hidden = [("an author's name", r["author"]) for r in case["revisions"]]
        hidden += [("an author's model", self.person(r["author"]).get("model", r["author"])) for r in case["revisions"]]
        hidden += [("a defect ID", defect["id"]) for defect in self.key[case_id]]
        hidden += [("a claim from the key", defect["claim"]) for defect in self.key[case_id]]
        for label, value in hidden:  # the message must not repeat what it is hiding
            if words(value) in visible:
                raise ValueError(f"the packet would show {label}")
        return CaseReview(change, self.key[case_id],
                          {self.person(r["author"]).get("provider") for r in case["revisions"]})


class Trial:
    """One case reviewed on one arm, as a separate change with its own history."""

    def __init__(self, study, case, arm, involved, exposed):
        self.study, self.case, self.arm = study, case, arm
        # Pairs of name and served model. Both cover the whole case, whatever this arm's log shows.
        self.authors = {(revision["author"], None) for revision in case["revisions"]}
        self.involved = involved  # the authors, and everyone who reviews the case on any arm at any time
        self.exposed = exposed  # who has seen this case so far, as name: [(arm or None, how)]
        self.revisions = []
        self.reviews, self.effort, self.flags = [], [], []
        self.known, self.rulings = {}, {}  # finding IDs with their claims, and what each turned out to be
        self.credited = set()  # finding IDs that a counted review has raised so far
        self.asked, self.answered, self.waits, self.unanswered = None, False, [], 0
        self.obstacles = []  # what kept the current revision from an ordinary review
        self.stop = None  # an outcome that only an operator may move past

    @property
    def head(self):
        return self.revisions[-1] if self.revisions else None

    def flag(self, event, kind, detail):
        self.flags.append({"event": event["id"], "case": self.case["id"], "arm": self.arm,
                           "kind": kind, "detail": detail})

    def obstacle(self, event, kind, detail):
        self.obstacles.append(kind)
        self.flag(event, kind, detail)

    def apply(self, event):
        kind = event["kind"]
        if kind in ("started", "revised"):
            planned = self.case["revisions"][len(self.revisions):][:1]
            if [(event["revision"], identity(event, "author"))] != [(r["id"], r["author"]) for r in planned]:
                raise ValueError("revision and author must follow the case")
            self.revisions.append(event["revision"])
            self.unanswered += self.asked is not None
            self.asked, self.answered, self.obstacles = None, False, []
        elif not self.revisions:
            raise ValueError("the change has not started")
        elif kind == "requested":
            if event["revision"] != self.head:
                raise ValueError("a request must name the current revision")
            if self.asked is None and not self.answered:
                self.asked = event["minute"]
        elif kind == "unavailable":
            if choice(event, "cause", FALLBACK_CAUSES + OPERATOR_CAUSES) in OPERATOR_CAUSES:
                self.stop = event["cause"]
            who, lost = identity(event, "reviewer"), count(event, "minutes")
            self.study.person(who)
            if event["revision"] not in self.revisions:
                raise ValueError("unknown revision")
            self.obstacle(event, "unavailable", f"{who}: {event['cause']}, "
                          f"{'unknown' if lost is None else lost} minutes lost")
        elif kind == "resumed":
            if not self.study.person(identity(event, "operator")).get("person"):
                raise ValueError("only a person can resume after an operator stop")
            self.stop = None
        elif kind == "review":
            self.review(event)
        elif kind == "graded":
            self.grade(event)
        elif kind == "adjudication":
            who, minutes = identity(event, "adjudicator"), count(event, "minutes")
            problem = self.study.clash(who, self.involved)
            if problem:
                self.flag(event, "non-independent adjudicator", f"{who}: {problem}")
            self.exposed.setdefault(who, []).append((None, "adjudicated it"))
            decided = {item["id"] for item in event["decisions"]}
            if not decided or decided & self.credited:
                self.effort.append(minutes)

    def review(self, event):
        who, served = identity(event, "reviewer"), event.get("model")
        person, assigned = self.study.person(who), who == self.study.arms[self.arm]
        if served and person.get("person"):
            raise ValueError("a person's review cannot name a model; list the model in the roster")
        cost = event.get("cost")
        if cost is not None:
            fields(cost, "cost", ("basis", "cents"))
            choice(cost, "basis", ("estimated", "billed"))
            count(cost, "cents")
        problem = self.study.clash(who, self.authors, served)
        mismatch = served is not None and served != person["model"]
        if problem:
            self.obstacle(event, "non-independent reviewer" if assigned else "non-independent fallback",
                          f"{who}: {problem}" + (f", served by {served}" if served else ""))
        elif not assigned:
            self.obstacle(event, "independent fallback", f"{who} stood in for {self.study.arms[self.arm]}")
        if mismatch:
            self.obstacle(event, "model mismatch",
                          f"{who}: asked for {person['model']}, got {served}")
        seen = [how for arm, how in self.exposed.get(who, []) if arm != self.arm]
        if seen:
            self.obstacle(event, "not blind", f"{who} had already seen this case: {seen[0]}")
        self.exposed.setdefault(who, []).append((self.arm, f"reviewed it on arm {self.arm}"))
        if self.stop:
            self.obstacle(event, "unresolved stop", f"{who} went on after {self.stop} without an operator")
        counts = assigned and not (problem or mismatch or seen or self.stop)
        stale = event["revision"] != self.head
        if mismatch:
            self.stop = "model_mismatch"
        if stale:
            self.obstacle(event, "stale review", f"{who} reviewed {event['revision']}, current is {self.head}")
        elif counts:
            if self.asked is not None:
                self.waits.append(event["minute"] - self.asked)
                self.asked, self.answered = None, True
        for item in event["findings"]:
            # A ruling is reused by ID, so an ID must not come to mean another problem.
            claim = " ".join(item["claim"].casefold().split())
            if self.known.setdefault(item["id"], claim) != claim:
                raise ValueError(f"finding {item['id']!r} already has another claim on this arm; "
                                 "use a new ID, and rule it a repeat if the problem is the same")
        if counts:
            self.credited.update(item["id"] for item in event["findings"])
        self.reviews.append({
            "revision": event["revision"], "findings": event["findings"], "stale": stale,
            "cleared": [item["id"] for item in event.get("fixed", [])],
            "counts": counts, "independent": not problem, "minutes": count(event, "minutes"),
            "cost": cost, "confirmed": bool(served or person.get("person"))})

    def grade(self, event):
        who, minutes = identity(event, "adjudicator"), count(event, "minutes")
        problem = self.study.clash(who, self.involved)
        defects = {defect["id"] for defect in self.study.key[self.case["id"]]}
        rows = listed(event["rulings"], "rulings")
        if not rows:
            raise ValueError("a graded event needs at least one ruling")
        for row in rows:
            kind = choice(row, "ruling", ("defect", "false", "extra", "repeat"))
            detail = {"defect": ("defect",), "repeat": ("of",)}.get(kind, ())
            fields(row, "ruling", ("finding", "ruling") + detail)
            if text(row, "finding") not in self.known:
                raise ValueError(f"finding {row['finding']!r} was not reported")
            if detail and text(row, *detail) not in (defects if kind == "defect" else self.known):
                raise ValueError(f"unknown {detail[0]} {row[detail[0]]!r}")
        ruled = {row["finding"] for row in rows}
        if ruled & self.credited and ruled - self.credited:
            raise ValueError("grade findings from counted reviews and from other reviews separately, "
                             "so their minutes can be told apart")
        self.exposed.setdefault(who, []).append((None, "graded it"))
        if ruled & self.credited:  # the time was spent even if the rulings are ignored
            self.effort.append(minutes)
        if problem:
            return self.flag(event, "non-independent adjudicator", f"{who}: {problem}; rulings ignored")
        for row in rows:
            kind, finding = row["ruling"], row["finding"]
            if kind == "repeat":
                result = self.rulings.get(row["of"])
                if result is None or row["of"] == finding:
                    raise ValueError(f"{finding!r} must repeat a finding that already has a ruling")
            else:
                result = (kind, row["defect"] if kind == "defect" else finding)
            if self.rulings.setdefault(finding, result) != result:
                raise ValueError(f"conflicting rulings on {finding!r}")

    def finish(self, routed):
        """Score the trial. It either counts as a whole or not at all."""
        counted = [r for r in self.reviews if r["counts"]]
        current = [r for r in counted if not r["stale"]]
        defects = {d["id"]: d for d in self.study.key[self.case["id"]]}
        in_play = {i for i, d in defects.items() if any(r["revision"] in d["revisions"] for r in current)}
        caught, underrated, stale, false, extra, pending = (set() for _ in range(6))
        cleared, raised, repeats = set(), set(), 0
        standing = {i: set() for i in defects}  # finding IDs that still hold each defect open
        for review in counted:
            for item in review["findings"]:
                result = self.rulings.get(item["id"], ("unruled", item["id"]))
                repeats += result in raised
                raised.add(result)
                kind, target = result
                present = kind == "defect" and review["revision"] in defects[target]["revisions"]
                if review["stale"]:
                    if present and holds(item):
                        stale.add(target)
                elif not holds(item):  # the router lets the change through
                    if present:
                        underrated.add(target)
                elif present:
                    caught.add(target)
                elif kind == "unruled":
                    pending.add(target)
                else:  # a defect that is not in this revision is a false alarm too
                    (extra if kind == "extra" else false).add(result)
                if kind == "defect" and holds(item) and not review["stale"]:
                    standing[target].add(item["id"])
            for item in review["cleared"] if not review["stale"] else ():
                kind, target = self.rulings.get(item, ("unruled", item))
                if kind == "defect":
                    standing[target].discard(item)
                    if review["revision"] in defects[target]["revisions"] and not standing[target]:
                        caught.discard(target)  # until a later review reports it again
                        cleared.add(target)
        if not self.revisions:
            reason = "not run"
        elif not any(r["revision"] == self.head for r in current):
            reason = "; ".join(dict.fromkeys(self.obstacles)) or "current revision not reviewed"
        else:
            reason = f"awaiting a ruling: {', '.join(sorted(pending))}" if pending else None
        step = routed["recommendation"] if routed else None
        independent = any(r["independent"] and r["revision"] == self.head for r in self.reviews)
        if step in ("operator decision", "none") and not independent:
            state = "the change landed" if step == "none" else "the router recommends an operator decision"
            self.flag({"id": None}, "no independent review",
                      f"{state}, but no review of this revision was independent")
        self.waiting = self.unanswered + (self.asked is not None)
        self.scored, self.counted, self.in_play = reason is None, counted, in_play
        self.caught, self.false, self.repeats = caught, false, repeats
        self.row = {
            "case": self.case["id"], "arm": self.arm, "language": self.case["language"],
            "risk": self.case["risk"], "scored": self.scored, "reason": reason,
            "revision": self.head, "router_recommendation": step,
            "independent_review_of_revision": independent,
            "in_play": sorted(in_play), "caught": sorted(caught), "missed": sorted(in_play - caught),
            "underrated": sorted(underrated - caught), "wrongly_cleared": sorted(cleared - caught),
            "only_in_stale_review": sorted((stale & in_play) - caught),
            "false_positives": len(false), "extra": len(extra), "repeats": repeats}


def total(values):
    """A sum with its coverage. Unknown values are counted, not treated as zero."""
    known = [value for value in values if value is not None]
    return {"sum": sum(known), "known": len(known), "of": len(values)}


def rate(found, *parts):
    """None when any of the minutes are unknown, because a partial sum would flatter the reviewer."""
    minutes = sum(part["sum"] for part in parts)
    complete = all(part["known"] == part["of"] for part in parts)
    return round(found / minutes, 3) if minutes and complete else None


def measure(trials):
    scored = [trial for trial in trials if trial.scored]
    reviews = [review for trial in scored for review in trial.counted]
    severity = {(t, d["id"]): d["severity"] for t in scored for d in t.study.key[t.case["id"]]}
    found = {}
    for level in SEVERITIES:
        planted = [(t, i) for t in scored for i in t.in_play if severity[t, i] == level]
        caught = sum(i in t.caught for t, i in planted)
        found[level] = {"planted": len(planted), "caught": caught, "missed": len(planted) - caught}
    controls = [t for t in scored if not t.study.key[t.case["id"]]]
    minutes = total([review["minutes"] for review in reviews])
    effort = total([spent for trial in scored for spent in trial.effort])
    everything = sum(row["caught"] for row in found.values())
    waits = [wait for trial in trials for wait in trial.waits]
    costs = {basis: total([r["cost"]["cents"] if r["cost"] and r["cost"]["basis"] == basis else None
                           for r in reviews]) for basis in ("estimated", "billed")}
    return {
        "cases": len(trials), "scored": len(scored), "defects": found, "caught": everything,
        "false_positives": sum(len(trial.false) for trial in scored),
        "clean_controls": len(controls), "controls_with_false_positive": sum(bool(t.false) for t in controls),
        "repeats": sum(trial.repeats for trial in scored),
        "review_minutes": minutes, "caught_per_review_minute": rate(everything, minutes),
        "adjudication_minutes": effort, "caught_per_total_minute": rate(everything, minutes, effort),
        "turnaround": {"median": statistics.median(waits) if waits else None, "max": max(waits, default=None),
                       "answered": len(waits), "unanswered": sum(trial.waiting for trial in trials)},
        "cost_cents": costs,
        "model_confirmed": {"reviews": sum(review["confirmed"] for review in reviews), "of": len(reviews)}}


def breakdown(trials, arms):
    """Every measure for each arm, over all these trials and by language, risk and both."""
    groups = {"all": lambda case: "all", "language": lambda case: case["language"],
              "risk": lambda case: case["risk"],
              "language_and_risk": lambda case: f"{case['language']}/{case['risk']}"}
    result = {}
    for label, group in groups.items():
        names = sorted({group(trial.case) for trial in trials})
        result[label] = {key: {arm: measure([t for t in trials if t.arm == arm and group(t.case) == key])
                               for arm in arms} for key in names}
    return result


def evaluate(study, log, limit=5):
    involved = {case: {(r["author"], None) for r in row["revisions"]} for case, row in study.cases.items()}
    exposed = {case: {} for case in study.cases}
    trials = {(case, arm): Trial(study, row, arm, involved[case], exposed[case])
              for case, row in study.cases.items() for arm in study.arms}
    events, seen, last = [], {}, 0
    for event in log:
        key, content = text(event, "id"), json.dumps(event, sort_keys=True)
        if key in seen:
            if content != seen[key]:
                raise ValueError(f"conflicting event ID {key!r}")
            continue
        seen[key] = content
        try:
            required, optional = FIELDS[choice(event, "kind", tuple(FIELDS))]
            fields(event, "event", COMMON | required, optional)
            if not is_count(event["minute"], last):
                raise ValueError("expected ordered, nonnegative minutes")
            if (event["issue"], event["arm"]) not in trials:
                raise ValueError("unknown case or arm")
            if "model" in event:
                name(event["model"], "model")
        except (TypeError, ValueError) as error:
            raise ValueError(f"event {key!r}: {error}") from None
        last = event["minute"]
        events.append(event)
    # The router sees each trial as its own change. Nothing here overrides what it recommends.
    routed = route([dict(event, issue=f"{event['issue']}/{event['arm']}")
                    for event in events if event["kind"] not in LOCAL], limit)["issues"]
    for event in events:
        if event["kind"] == "review":
            involved[event["issue"]].add((identity(event, "reviewer"), event.get("model")))
    for event in events:
        try:
            trials[event["issue"], event["arm"]].apply(event)
        except ValueError as error:
            raise ValueError(f"event {event['id']!r}: {error}") from None
    for (case, arm), trial in trials.items():
        trial.finish(routed.get(f"{case}/{arm}"))
    shared = []
    for case in study.cases:
        arms = [trials[case, arm] for arm in study.arms]
        if all(trial.scored and trial.in_play == arms[0].in_play for trial in arms):
            shared.append(case)
    return {
        "mode": "evaluation only", "data": study.data, "limit": limit, "arms": study.arms,
        "shared_cases": shared,
        "shared": breakdown([t for t in trials.values() if t.case["id"] in shared], study.arms),
        "every_scored_case": breakdown(list(trials.values()), study.arms),
        "trials": [trial.row for trial in trials.values()],
        "flags": [flag for trial in trials.values() for flag in trial.flags]}


def table(header, rows):
    def line(row):
        return "| " + " | ".join(" ".join(str(cell).split()).replace("|", "\\|") for cell in row) + " |"

    return [line(header), line("---" for _ in header), *map(line, rows), ""]


def amount(row):
    if not row["known"] and row["of"]:
        return "unknown"
    return f"{row['sum']}" if row["known"] == row["of"] else f"{row['sum']} ({row['known']} of {row['of']} known)"


def shown(value, style=""):
    return "-" if value is None else format(value, style)


def tables(groups):
    """`groups` holds (label, measures by arm)."""
    rows = [(label, arm, m) for label, arms in groups for arm, m in arms.items()]
    quality = table(
        ("Group", "Arm", "Cases scored", "Blockers missed", "Should-fix missed", "False positives",
         "Controls with a false positive", "Repeats"),
        [(label, arm, f"{m['scored']} of {m['cases']}",
          *(f"{m['defects'][level]['missed']} of {m['defects'][level]['planted']}" for level in SEVERITIES),
          m["false_positives"], f"{m['controls_with_false_positive']} of {m['clean_controls']}", m["repeats"])
         for label, arm, m in rows])
    effort = table(
        ("Group", "Arm", "Defects caught", "Review minutes", "Caught per review minute", "Adjudication minutes",
         "Caught per minute of both", "Median turnaround", "Revisions unanswered", "Estimated cents", "Billed cents"),
        [(label, arm, m["caught"], amount(m["review_minutes"]), shown(m["caught_per_review_minute"], ".3f"),
          amount(m["adjudication_minutes"]), shown(m["caught_per_total_minute"], ".3f"),
          shown(m["turnaround"]["median"], "g"), m["turnaround"]["unanswered"],
          amount(m["cost_cents"]["estimated"]), amount(m["cost_cents"]["billed"]))
         for label, arm, m in rows])
    return quality + effort


def markdown(report):
    def groups(part, *labels):
        return [(key if label != "all" else "all", arms)
                for label in labels for key, arms in report[part][label].items()]

    lines = ["# Reviewer comparison", "",
             f"Data: {report['data']}. This report does not choose a reviewer or approve a change.", "",
             "## Same cases on every arm", ""]
    if report["shared_cases"]:
        lines += [f"Cases: {', '.join(report['shared_cases'])}", ""]
        lines += tables(groups("shared", "all", "language", "risk"))
    else:
        lines += ["None, so the arms cannot be compared.", ""]
    lines += ["## Every scored case", "", "The arms cover different cases here, so do not compare them.", ""]
    lines += tables(groups("every_scored_case", "all"))
    def missed(row):
        notes = {i: f"{i} (underrated)" for i in row["underrated"]}
        notes.update((i, f"{i} (stale review only)") for i in row["only_in_stale_review"])
        notes.update((i, f"{i} (wrongly cleared)") for i in row["wrongly_cleared"])
        return ", ".join(notes.get(i, i) for i in row["missed"])

    lines += ["## Trials", ""] + table(
        ("Case", "Arm", "Language", "Risk", "Caught", "Missed", "Router recommends", "Not scored because"),
        [(t["case"], t["arm"], t["language"], t["risk"],
          *((", ".join(t["caught"]) or "-", missed(t) or "-") if t["scored"] else ("-", "-")),
          shown(t["router_recommendation"]), shown(t["reason"])) for t in report["trials"]])
    lines += ["## Flags", ""] + table(
        ("Case", "Arm", "Event", "Flag", "Detail"),
        [(f["case"], f["arm"], shown(f["event"]), f["kind"], f["detail"]) for f in report["flags"]])
    return "\n".join(lines).rstrip() + "\n"


def load_study(folder):
    return Study(*(strict_json((Path(folder) / part).read_text(encoding="utf-8"))
                   for part in ("cases.json", "key.json", "roster.json")))


def load(folder):
    lines = (Path(folder) / "log.jsonl").read_text(encoding="utf-8").splitlines()
    return load_study(folder), [strict_json(line) for line in lines if line.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", default=HERE / "fixtures",
                        help="folder with cases.json, key.json, roster.json and log.jsonl")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--limit", type=int, default=5, help="review rounds before the router asks for adjudication")
    parser.add_argument("--packet", metavar="CASE@REVISION", help="print only what a reviewer may see")
    args = parser.parse_args(argv)
    if args.packet is not None:
        # A reviewer may see this output, so an error here never quotes the inputs.
        try:
            study = load_study(args.inputs)
        except (OSError, ValueError):
            parser.error("the inputs do not load, so there is no packet; run without --packet for the reason")
        try:
            print(study.packet(*args.packet.partition("@")[::2]).request(BUDGET).prompt())
        except ValueError as error:
            parser.error(str(error))
        return
    try:
        report = evaluate(*load(args.inputs), args.limit)
        output = markdown(report) if args.format == "markdown" else json.dumps(report, indent=2) + "\n"
    except (OSError, ValueError) as error:
        parser.error(str(error))
    sys.stdout.write(output)


if __name__ == "__main__":
    main()
