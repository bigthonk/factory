"""Simulate a factory from a timestamped tape. All inputs are synthetic. Nothing is launched."""
import json
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction

from experiments.capacity_shadow.schedulers import digest, item_of
from experiments.concurrency.simulate import draw, percentile
from scheduling.runway.planner import WINDOWS


@dataclass
class Job:
    key: str
    repo: str
    issue: str
    stage: str
    kind: str
    route: str
    turns: int
    started: int
    left: Fraction


def level(series, minute):
    """Read a [[minute, value], ...] step series."""
    return [value for since, value in series if since <= minute][-1]


def opening(window, minute):
    """The minute when the window containing `minute` opened."""
    return minute // WINDOWS[window] * WINDOWS[window]


def in_gap(gaps, minute):
    return any(first <= minute <= last for first, last in gaps)


def jitter(tape, seed):
    """Vary arrivals and durations by a hash of the task, so both schedulers get the same tape."""
    def vary(task):
        name = f"{tape['name']}/{task['repo']}/{task['issue']}"
        scale = {field: 80 + draw(seed, name, field, 0, 41) for field in ("work", "review")}
        return dict(task, arrives=task["arrives"] + draw(seed, name, "arrives", 0, 7),
                    **{field: max(1, task[field] * scale[field] // 100) for field in scale})
    return dict(tape, tasks=[vary(task) for task in tape["tasks"]]) if seed else tape


class World:
    """One run. `scheduler` acts. An optional `shadow` sees each input and only records."""

    def __init__(self, rules, tape, scheduler, shadow=None, slowdown=True):
        self.rules, self.tape, self.slowdown = rules, tape, slowdown
        self.scheduler, self.shadow = scheduler, shadow
        self.tasks = {f"{t['repo']}/{t['issue']}": t for t in tape["tasks"]}
        if len(self.tasks) != len(tape["tasks"]):
            raise ValueError("the tape lists an issue twice")
        if any(turns > rules.pools[pool]["limits"][window]
               for pool, windows in tape["used_before"].items()
               for window, turns in windows.items()):
            raise ValueError("the tape starts beyond an allowance")
        self.queued, self.claimed, self.done = {}, {}, set()  # queued: item -> passes waited
        self.followups, self.running = [], []
        self.attempts = Counter()
        self.log, self.ticks = [], []
        self.reports, self.host = {}, None
        # Turns used by everyone, by pool, window and the minute that window opened.
        self.used = Counter({(pool, window, opening(window, tape["start"])): turns
                             for pool, windows in tape["used_before"].items()
                             for window, turns in windows.items()})

    # The provider's side. A scheduler sees this only through periodic reports.

    def allowance(self, pool):
        """Turns left now in each window."""
        return {window: limit - self.used[pool, window, opening(window, self.minute)]
                for window, limit in self.rules.pools[pool]["limits"].items()}

    def use(self, pool, turns):
        for window in WINDOWS:
            self.used[pool, window, opening(window, self.minute)] += turns

    def outside_use(self):
        """Other users ask for turns first. They too get only what is left."""
        for pool, demands in self.tape["outside"].items():
            for minute, wanted in demands:
                if minute == self.minute:
                    turns = min(wanted, *self.allowance(pool).values())
                    self.use(pool, turns)
                    self.note("outside_use", "", pool=pool, turns=turns)

    def start(self, work, route):
        """The simulated provider. It refuses work its allowance cannot cover, at no charge."""
        pool = self.rules.route_pool.get(route)
        if pool is None or min(self.allowance(pool).values()) < work["turns"]:
            self.note("provider_refused", work["key"], route=route)
            return False
        self.use(pool, work["turns"])
        item = item_of(work["key"])
        self.note("start", work["key"], repo=work["repo"], stage=work["stage"], route=route,
                  turns=work["turns"])
        task = self.tasks[item]
        if work["stage"] == "build":
            self.attempts[item] += 1
            minutes = task["crash"] if self.crashes(item) else task["work"]
            self.claimed.setdefault(item, {})["author"] = self.rules.config.routes[route].provider
            self.queued.pop(item, None)
        else:
            minutes = task["review"]
        self.followups = [w for w in self.followups if w["key"] != work["key"]]
        self.running.append(Job(work["key"], work["repo"], work["issue"], work["stage"],
                                work["kind"], route, work["turns"], self.minute, Fraction(minutes)))
        return True

    # The clock.

    def crashes(self, item):
        return "crash" in self.tasks[item] and self.attempts[item] == 1

    def note(self, event, key, **details):
        self.log.append(dict(minute=self.minute, event=event, key=key, **details))

    def work(self, item, stage, kind=None):
        task = self.tasks[item]
        review = stage == "review"
        return dict(
            key=f"{item}#review" if review else f"{item}#{self.attempts[item] + 1}",
            repo=task["repo"], issue=task["issue"], stage=stage,
            kind=kind or ("review" if review else task["kind"]),
            policy="review" if review else "implement",
            turns=self.rules.review_turns if review else task["turns"],
            exclude=[self.claimed[item]["author"]] if review else [],
            backlog=not review and task.get("backlog", False), priority=task["priority"])

    def finish_jobs(self):
        for job in [j for j in self.running if j.left <= 0]:
            self.running.remove(job)
            item = item_of(job.key)
            self.note("finish", job.key, stage=job.stage)
            if job.stage == "review":
                self.done.add(item)
                del self.claimed[item]
            elif self.crashes(item):
                self.followups.append(self.work(item, "build", "recovery"))
            else:
                self.followups.append(self.work(item, "review"))
                self.note("review_requested", f"{item}#review")

    def load(self):
        return level(self.tape["background"], self.minute) + sum(
            self.rules.load[job.kind] for job in self.running)

    def observe(self):
        """Take new readings unless the tape has a gap. Old ones keep their timestamps."""
        if not in_gap(self.tape["host_gaps"], self.minute):
            self.host = dict(
                observed=self.minute, host_percent=min(100, self.load()),
                ci_wait=level(self.tape["ci_wait"], self.minute),
                pending_reviews=sum(w["stage"] == "review" for w in self.followups),
                running=[self.row(job) for job in self.running],
                claims=list(self.claimed))
        for pool, settings in self.rules.pools.items():
            if in_gap(self.tape["quota_gaps"].get(pool, ()), self.minute):
                continue
            left = self.allowance(pool)
            self.reports[pool] = dict(
                provider=settings["provider"], observed=self.minute,
                windows={name: dict(remaining=left[name],
                                    resets=opening(name, self.minute) + length)
                         for name, length in WINDOWS.items()})

    @staticmethod
    def row(job):
        return dict(key=job.key, repo=job.repo, kind=job.kind, route=job.route, turns=job.turns,
                    started=job.started)

    def unreported(self):
        """Everything started since its pool was last reported, whether or not it has ended."""
        for event in self.log:
            if event["event"] == "start":
                report = self.reports.get(self.rules.route_pool[event["route"]])
                if report is None or event["minute"] >= report["observed"]:
                    yield {name: event[name] for name in ("key", "repo", "route", "turns")}

    def record(self):
        """Everything a scheduler may know now, as one JSON text."""
        queues = {}
        for repo, capacity in self.rules.repos.items():
            def scopes(item):
                return {name: self.tasks[item][name] for name in ("issue", "reads", "writes")}
            mine = [item for item in self.tasks if self.tasks[item]["repo"] == repo]
            queues[repo] = dict(
                capacity=capacity, budget_remaining=None,
                completed=[self.tasks[i]["issue"] for i in mine if i in self.done],
                claims=[scopes(i) for i in mine if i in self.claimed],
                tasks=[dict(scopes(i), priority=self.tasks[i]["priority"], estimate=None,
                            requires=self.tasks[i]["requires"], waited=self.queued[i])
                       for i in mine if i in self.queued])
        return json.dumps(dict(
            minute=self.minute, queues=queues, followups=self.followups,
            work={item: self.work(item, "build") for item in self.queued},
            active=[self.row(job) for job in self.running],
            unreported=list(self.unreported()), host=self.host, reports=self.reports,
            overages_off=self.tape["overages_off"]), sort_keys=True)

    def run(self):
        for self.minute in range(self.tape["start"], self.tape["end"]):
            self.outside_use()
            self.finish_jobs()
            for item, task in self.tasks.items():
                if task["arrives"] == self.minute:
                    self.queued[item] = 0
            self.observe()
            text = self.record()
            # The shadow goes first and has no way to act, so neither can influence the other.
            shadowed = self.shadow.decide(text) if self.shadow else None
            decided = self.scheduler.decide(text, self.start)
            self.ticks.append(dict(minute=self.minute, input=text, actual=decided,
                                   shadow=shadowed))
            for decision in decided[1]:
                item = decision.key.rpartition("#")[0]
                if item in self.queued and decision.next_waited is not None:
                    self.queued[item] = decision.next_waited
            load = self.load()
            self.note("load", "", percent=load, processes=len(self.running))
            # Assumption: an overloaded host slows every job in proportion.
            rate = min(Fraction(1), Fraction(100, load)) if self.slowdown and load else Fraction(1)
            for job in self.running:
                job.left -= rate
        self.minute = self.tape["end"]  # Work that is just complete counts. No more is done.
        self.finish_jobs()
        return self


def measure(world):
    """Delivery and review delay for one run. Reviews still open count at their age so far."""
    end = world.tape["end"]
    asked, began, closed = {}, {}, {}
    for event in world.log:
        times = {"review_requested": asked, "start": began, "finish": closed}.get(event["event"])
        if times is not None:
            times.setdefault(event["key"], event["minute"])
    loads = [event for event in world.log if event["event"] == "load"]
    return dict(
        accepted=len(world.done), offered=len(world.tasks), minutes=end - world.tape["start"],
        delays=[closed.get(key, end) - since for key, since in asked.items()],
        # From arrival to acceptance, with the same treatment of unfinished issues.
        leads=[closed.get(f"{item}#review", end) - task["arrives"]
               for item, task in world.tasks.items()],
        waits=[began.get(key, end) - since for key, since in asked.items()],
        open_reviews=sum(key not in closed for key in asked),
        provider_refusals=sum(event["event"] == "provider_refused" for event in world.log),
        peak_processes=max(event["processes"] for event in loads),
        overloaded_minutes=sum(event["percent"] > 100 for event in loads),
        turns=sum(event["turns"] for event in world.log if event["event"] == "start"))


def p90(values):
    return percentile(values, 90)


def authority(rules, record, decisions, refusals=()):
    """Judge one minute's starts against the operator file and the input they were based on.

    This does not use the selection code. `refusals` holds the (minute, route) pairs where
    the provider turned a start away.
    """
    items = {work["key"]: work for work in record["followups"] + list(record["work"].values())}
    recent = Counter()
    for row in record["unreported"]:
        recent[rules.route_pool[row["route"]]] += row["turns"]
    for decision in decisions:
        route = decision.route
        if route is None:
            continue
        work = items[decision.key]
        policy, settings = rules.config.policies[work["policy"]], rules.config.routes[route]
        order = (policy.primary,) + policy.alternatives
        found = []
        if work["policy"] != ("review" if work["stage"] == "review" else "implement"):
            found.append("wrong policy")
        if route not in order:
            found.append("unauthorized route")
        elif route != policy.primary:
            # Each switch needs a listed cause, and the allowance must have been short.
            switches = [step for step in decision.steps if step[0] == "fallback"]
            source = policy.primary
            for _, left, taken, cause in switches:
                if left != source or cause not in policy.fallback_on:
                    found.append("unauthorized fallback")
                elif not short(rules, record, work, left, recent, refusals):
                    found.append("fallback without evidence")
                source = taken
            if source != route:
                found.append("unauthorized fallback")
        if settings.provider in work["exclude"]:
            found.append("review by the author's provider")
        if settings.access != "subscription":
            found.append("added spend")
        elif record["overages_off"].get(route) is not True:
            found.append("overages not ruled out")
        yield from (f"{record['minute']} {decision.key}: {problem} on {route}" for problem in found)
        recent[rules.route_pool.get(route)] += work["turns"]


def short(rules, record, work, route, recent, refusals):
    """Whether the input shows that this route's allowance was unknown, used up or reserved."""
    pool = rules.route_pool.get(route)
    report = record["reports"].get(pool)
    if report is None or record["minute"] - report["observed"] > 5:
        return True
    if any(name == route and minute >= report["observed"] for minute, name in refusals):
        return True
    keep = 0 if work["stage"] == "review" else rules.pools[pool]["review_reserve"]
    return any(limit["resets"] <= record["minute"]
               or limit["remaining"] - recent[pool] < work["turns"] + keep
               for limit in report["windows"].values())


def audit(rules, tape, log, ticks):
    """Recheck a finished run from its records alone. Return every violation found."""
    problems, open_attempts, finished = [], {}, set()
    authors, used = {}, Counter()
    for pool, windows in tape["used_before"].items():
        for window, turns in windows.items():
            used[pool, window, opening(window, tape["start"])] = turns
    for event in log:
        minute, key = event["minute"], event["key"]
        if event["event"] == "finish":
            open_attempts.pop(item_of(key), None)
            finished.add(key)
        if event["event"] not in ("start", "outside_use"):
            continue
        if event["event"] == "start":
            item, route = item_of(key), event["route"]
            if item in open_attempts or key in finished or f"{item}#review" in finished:
                problems.append(f"{minute} {key}: double claim")
            open_attempts[item] = key
            provider = rules.config.routes[route].provider
            if event["stage"] == "review" and provider == authors.get(item):
                problems.append(f"{minute} {key}: review by the author's provider on {route}")
            elif event["stage"] == "build":
                authors[item] = provider
        pool = event["pool"] if event["event"] == "outside_use" else rules.route_pool.get(route)
        for window in WINDOWS if pool else ():
            used[pool, window, opening(window, minute)] += event["turns"]
            if used[pool, window, opening(window, minute)] > rules.pools[pool]["limits"][window]:
                problems.append(f"{minute} {key or 'outside use'}: over the {window} allowance")
    refusals = [(event["minute"], event["route"]) for event in log
                if event["event"] == "provider_refused"]
    decided = []
    for tick in ticks:
        record = json.loads(tick["input"])
        if tick["actual"][0] != digest(tick["input"]):
            problems.append(f"{tick['minute']} decided from another input")
        problems += authority(rules, record, tick["actual"][1],
                              [pair for pair in refusals if pair[0] <= tick["minute"]])
        decided += [(tick["minute"], d.key, d.route) for d in tick["actual"][1] if d.route]
    started = [(e["minute"], e["key"], e["route"]) for e in log if e["event"] == "start"]
    problems += [f"{minute} {key}: started on {route} without that decision"
                 for minute, key, route in started if (minute, key, route) not in decided]
    return problems
