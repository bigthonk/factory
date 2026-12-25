"""Send eligible low-risk work to a cheaper route, as a replay of saved answers. Nothing starts a model or pays."""
import heapq
import json
import sys
from pathlib import Path
from time import gmtime, strftime

from providers.budget.ledger import Proposal
from providers.budget.policy import seconds

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "triage"))  # benchmark.py uses top-level imports
import benchmark  # noqa: E402
import rules  # noqa: E402

RUN = "overflow-trial"
UNREADABLE = "unreadable response"  # what benchmark.usable says when there is no answer to judge
SETTINGS = {"paid_overflow": bool, "funding": str, "tasks": dict, "attempt_minutes": int, "max_attempts": int,
            "max_failures": int, "max_cents_per_saved_hour": int}
TASK = {"reviewer": str, "max_cents": int}
WORK = {"case": str, "task": str, "risk": str, "minute": int, "input": dict}
SAVED = {"case": str, "frontier": dict, "attempts": object, "review": object}
FRONTIER = {"minutes": int, "response": object}
ATTEMPT = {"minutes": int, "cents": object, "response": object}
REVIEW = {"by": str, "check_minutes": int, "redo_minutes": int, "blockers": [str], "response": object}
RISKS = ("low", "elevated", "unknown")
OPERATOR, BILLING, FAILURES, BLOCKER = "operator stop", "billing surprise", "repeated failures", "missed blocker"
STOP, REVIEWED, ANSWER, ARRIVE = range(4)  # the order within one minute, so that a rollback comes before new work


def read_settings(row):
    benchmark.fields(row, SETTINGS, "settings")
    for name in ("attempt_minutes", "max_attempts", "max_failures"):
        if row[name] < 1:
            raise ValueError(f"settings {name}: starts at 1")
    if row["max_cents_per_saved_hour"] < 0:
        raise ValueError("settings max_cents_per_saved_hour: must not be negative")
    for task, limits in row["tasks"].items():
        if task not in rules.TASKS:
            raise ValueError(f"settings: unknown task {task}")
        benchmark.fields(limits, TASK, f"settings {task}")
        rules.check_labels([limits["reviewer"]], f"settings {task} reviewer")
        if limits["max_cents"] < 1:
            raise ValueError(f"settings {task} max_cents: starts at 1")
    return row


def read_work(rows):
    """Return the work by case, checked in the same way as benchmark cases."""
    for row in rows:
        benchmark.fields(row, WORK, "work")
        if row["risk"] not in RISKS or row["minute"] < 0:
            raise ValueError(f"{row['case']}: expected a known risk and a nonnegative minute")
    benchmark.read_cases([{name: row[name] for name in benchmark.CASE} for row in rows])
    return {row["case"]: row for row in rows}


def read_tape(rows, work, floors):
    """Return the saved answers by case. A person or frontier model must have given a readable one."""
    tape = {}
    for row in rows:
        benchmark.fields(row, SAVED, "tape")
        key = row["case"]
        if key not in work or key in tape:
            raise ValueError("tape: unknown or repeated case")
        benchmark.fields(row["frontier"], FRONTIER, f"{key} frontier")
        minutes, final = [row["frontier"]["minutes"]], [row["frontier"]["response"]]
        if type(row["attempts"]) is not list:
            raise ValueError(f"{key} attempts: expected a list")
        for attempt in row["attempts"]:
            benchmark.fields(attempt, ATTEMPT, f"{key} attempt")
            benchmark.count(attempt["cents"], f"{key} cents")
            minutes.append(attempt["minutes"])
        if row["review"] is not None:
            review = row["review"]
            benchmark.fields(review, REVIEW, f"{key} review")
            minutes += review["check_minutes"], review["redo_minutes"]
            final.append(review["response"])
        if min(minutes) < 1:
            raise ValueError(f"{key}: minutes start at 1")
        if any(judge(work[key], response, floors)[1] not in (None, benchmark.UNSURE) for response in final):
            raise ValueError(f"{key}: a frontier or reviewer answer is not usable")
        if row["review"] and not set(review["blockers"]) <= (judge(work[key], review["response"], floors)[0] or set()):
            raise ValueError(f"{key}: a reviewer's blockers must be in the reviewer's answer")
        tape[key] = row
    if set(tape) != set(work):
        raise ValueError("tape: every case needs saved answers")
    return tape


def judge(case, response, floors):
    """Return the facts of an answer good enough to check, or None and the reason."""
    return benchmark.usable(response, rules.allowed(case["task"], case["input"]), floors[case["task"]])


class Trial:
    """One run. `results` holds the answer used for each case, and `log` every step with its reason."""

    def __init__(self, settings, budget, work, tape, advice, floors, ledger, start, stop=None):
        self.settings, self.work, self.floors = read_settings(settings), read_work(work), floors
        self.tape = read_tape(tape, self.work, floors)
        self.models = {task: advice[task]["route"] for task in settings["tasks"] if task in advice}
        for task, model in self.models.items():
            if settings["tasks"][task]["reviewer"].casefold() == model.casefold():
                raise ValueError(f"settings {task}: a model cannot review its own answers")
        # The ledger names one route for each model and task, so that each can be closed on its own.
        self.routes = {task: f"{model}/{task}" for task, model in self.models.items()
                       if model not in (benchmark.RULES, benchmark.PEOPLE)}
        self.budget, self.ledger, self.start = budget, ledger, seconds(start)
        self.minute, self.waiting, self.running = 0, [], None
        self.log, self.results, self.stopped = [], {}, {}
        self.keys, self.started = {}, []  # every hold by case, and the holds that became calls
        self.answers = {}  # what the route itself answered, before any review
        self.failed, self.streak = set(), {}
        self.events = [(row["minute"], ARRIVE, number, key) for number, (key, row) in enumerate(self.work.items())]
        if stop is not None:
            self.events.append((stop, STOP, 0, None))
        heapq.heapify(self.events)
        ledger.configure(json.dumps(budget))

    def note(self, case, text):
        self.log.append((self.minute, case, text))

    def later(self, minutes, kind, case):
        heapq.heappush(self.events, (self.minute + minutes, kind, len(self.log), case))

    def run(self):
        while self.events:
            minute, kind, _, case = heapq.heappop(self.events)
            self.minute = minute
            self.ledger.advance(strftime("%Y-%m-%dT%H:%M:%SZ", gmtime(self.start + 60 * self.minute)))
            if kind == STOP:
                self.rollback(self.routes, OPERATOR)
            else:
                {ANSWER: self.answer, REVIEWED: self.reviewed, ARRIVE: self.arrive}[kind](case)
            if not self.events or self.events[0][0] > minute:  # a call starts only once its minute holds no more news
                self.call_next()
        return self

    # Before a call

    def ineligible(self, case):
        """Why this case stays with the frontier model, or None. Funding is a separate question."""
        row = self.work[case]
        task, model = row["task"], self.models.get(row["task"])
        if not self.settings["paid_overflow"]:
            return "not opted in"
        if model is None:
            return "task not in the trial"
        if row["risk"] != "low":
            return f"{row['risk']} risk"
        if model == benchmark.PEOPLE:
            return "no model qualifies"
        if model == benchmark.RULES:
            return "rules suffice"
        return "rolled back" if task in self.stopped else None

    def arrive(self, case):
        reason = self.ineligible(case)
        if reason:
            self.baseline(case, reason)
        else:
            self.propose(case)

    def propose(self, case):
        """Hold the most this attempt may cost. A retry has its own name, so it needs its own hold."""
        task, keys = self.work[case]["task"], self.keys.setdefault(case, [])
        key, most = f"{case}/{len(keys) + 1}", self.settings["tasks"][task]["max_cents"]
        decision = self.ledger.reserve(Proposal(
            key, RUN, self.routes[task], "metered_api", self.settings["funding"], most,
            60 * self.settings["attempt_minutes"]))
        if not decision:
            return self.unfunded(case, decision.reason)
        keys.append(key)
        self.waiting.append(case)
        self.note(case, f"reserved {most} cents for {self.models[task]}, attempt {len(keys)}")

    def unfunded(self, case, reason):
        """No other funding is tried. Work that already failed on the route goes to its reviewer."""
        if case in self.failed:
            self.escalate(case, f"no retry, {reason}")
        else:
            self.baseline(case, reason)

    def call_next(self):
        """Start the oldest held case when no other call is running."""
        while self.waiting and self.running is None:
            case = self.waiting.pop(0)
            key = self.keys[case][-1]
            decision = self.ledger.start(key)
            if decision:
                attempts, number = self.tape[case]["attempts"], len(self.keys[case])
                if number > len(attempts):
                    raise ValueError(f"tape: {case} has no saved attempt {number}")
                self.running = case
                self.started.append(key)
                self.later(min(attempts[number - 1]["minutes"], self.settings["attempt_minutes"]), ANSWER, case)
                self.note(case, "started")
            else:
                self.ledger.cancel(key)
                self.unfunded(case, decision.reason)

    # After a call

    def answer(self, case):
        """The client has stopped. Book its bill first, then decide what its answer is worth."""
        task, saved = self.work[case]["task"], self.tape[case]["attempts"][len(self.keys[case]) - 1]
        self.book(self.keys[case][-1], saved["cents"])
        if case in self.results:
            self.note(case, "answer discarded")
        else:
            late = saved["minutes"] > self.settings["attempt_minutes"]
            response = None if late else saved["response"]
            facts, reason = judge(self.work[case], response, self.floors)
            if reason == UNREADABLE:
                self.failure(case, task, "timed out" if late else reason)
            else:
                self.streak[task] = 0
                self.answers[case] = response
                if reason:
                    self.escalate(case, reason)
                else:
                    self.review(case, "to check")
        self.running = None

    def book(self, key, cents):
        """Release the hold only against a bill. Without one, the whole maximum stays held."""
        self.ledger.finish(key)
        if cents:
            self.ledger.charge(f"bill/{key}", key, self.settings["funding"], cents)
        if self.ledger.attempt(key)["flag"]:  # it cannot settle until a person has looked
            self.rollback(self.routes, BILLING)
        elif cents is not None:
            self.ledger.settle(key, {self.settings["funding"]: cents})

    def failure(self, case, task, reason):
        self.failed.add(case)
        self.streak[task] = self.streak.get(task, 0) + 1
        self.note(case, f"failed, {reason}")
        if self.streak[task] >= self.settings["max_failures"]:
            self.rollback([task], FAILURES)
        elif len(self.keys[case]) < self.settings["max_attempts"]:
            self.propose(case)
        else:
            self.escalate(case, "attempts used up")

    def escalate(self, case, reason):
        self.answers.setdefault(case, None)
        self.review(case, f"escalated ({reason})")

    def review(self, case, why):
        if self.tape[case]["review"] is None:
            raise ValueError(f"tape: {case} has no saved review")
        self.note(case, f"{why}, reviewer {self.settings['tasks'][self.work[case]['task']]['reviewer']}")
        self.later(self.verdict(case)[1], REVIEWED, case)

    def verdict(self, case):
        """Agreement costs the reviewer a check. Anything else costs the check and doing the work again."""
        review = self.tape[case]["review"]
        facts, _ = judge(self.work[case], self.answers[case], self.floors)
        agreed = facts is not None and facts == judge(self.work[case], review["response"], self.floors)[0]
        overlooked = set(review["blockers"]) - facts if facts is not None else set()
        return agreed, review["check_minutes"] + (0 if agreed else review["redo_minutes"]), overlooked

    def reviewed(self, case):
        task, review = self.work[case]["task"], self.tape[case]["review"]
        agreed, minutes, overlooked = self.verdict(case)
        if review["by"] != self.settings["tasks"][task]["reviewer"]:
            return self.baseline(case, "reviewer not authorized", minutes)
        if agreed:
            self.finish(case, "route", "agreed", minutes, self.answers[case])
        else:
            self.finish(case, "reviewer", "redone", minutes, review["response"])
        if overlooked:
            self.rollback([task], BLOCKER)

    # Results

    def finish(self, case, source, reason, minutes, response):
        if case in self.results:
            raise ValueError(f"{case}: already has a result")
        self.results[case] = dict(source=source, reason=reason, minutes=minutes, response=response)
        self.note(case, f"{source}: {reason}, {minutes} frontier minutes")

    def baseline(self, case, reason, spent=0):
        frontier = self.tape[case]["frontier"]
        self.finish(case, "baseline", reason, spent + frontier["minutes"], frontier["response"])

    def rollback(self, tasks, cause):
        """Close the routes in the ledger, then give their unfinished work to the frontier model at once.

        Nothing reopens a route during a run. Reviews already under way finish, since the reviewer decides.
        """
        tasks = [task for task in tasks if task not in self.stopped]
        if not tasks:
            return
        self.stopped.update((task, dict(minute=self.minute, cause=cause)) for task in tasks)
        closed = {self.routes[task] for task in tasks}
        self.budget = dict(self.budget, routes={
            name: route for name, route in self.budget["routes"].items() if name not in closed})
        self.ledger.configure(json.dumps(self.budget))
        self.note(None, f"rolled back {', '.join(tasks)} ({cause})")
        for case in [case for case in self.waiting if self.work[case]["task"] in tasks]:
            self.waiting.remove(case)
            self.ledger.cancel(self.keys[case][-1])
            self.baseline(case, "rolled back")
        if self.running and self.running not in self.results and self.work[self.running]["task"] in tasks:
            self.baseline(self.running, "rolled back")
