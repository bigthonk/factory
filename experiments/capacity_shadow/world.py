"""Simulate a factory from a timestamped tape. All inputs are synthetic. Nothing is launched."""
import json
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction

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
        self.queued, self.claimed, self.done = {}, {}, set()  # queued: item -> passes waited
        self.followups, self.running = [], []
        self.attempts = Counter()
        self.log, self.ticks = [], []
        self.reports, self.host = {}, None

    # The provider's side. A scheduler sees this only through periodic reports.

    def used_by_others(self, pool, minute, window):
        """Outside use in the window that contains `minute`."""
        length = WINDOWS[window]
        opened = minute // length * length
        before = self.tape["used_before"][pool][window] if opened <= self.tape["start"] else 0
        return before + sum(turns for at, turns in self.tape["outside"].get(pool, ())
                            if opened <= at <= minute)

    def allowance(self, pool, minute):
        """Turns left in each window after everyone's use, including what has just started."""
        left = {}
        for window, length in WINDOWS.items():
            opened = minute // length * length
            ours = sum(e["turns"] for e in self.log if e["event"] == "start"
                       and self.rules.route_pool.get(e["route"]) == pool and e["minute"] >= opened)
            limit = self.rules.pools[pool]["limits"][window]
            left[window] = max(0, limit - ours - self.used_by_others(pool, minute, window))
        return left

    def start(self, work, route):
        """The simulated provider. It refuses work its allowance cannot cover, at no charge."""
        pool = self.rules.route_pool.get(route)
        if pool is None or min(self.allowance(pool, self.minute).values()) < work["turns"]:
            self.note("provider_refused", work["key"], route=route)
            return False
        item = f"{work['repo']}/{work['issue']}"
        self.note("start", work["key"], item=item, stage=work["stage"], route=route,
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
            item = f"{job.repo}/{job.issue}"
            self.note("finish", job.key, item=item, stage=job.stage)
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
                claims=[item.split("/") for item in self.claimed])
        for pool, settings in self.rules.pools.items():
            if in_gap(self.tape["quota_gaps"].get(pool, ()), self.minute):
                continue
            left = self.allowance(pool, self.minute)
            self.reports[pool] = dict(
                provider=settings["provider"], observed=self.minute,
                windows={name: dict(remaining=left[name],
                                    resets=(self.minute // length + 1) * length)
                         for name, length in WINDOWS.items()})

    @staticmethod
    def row(job):
        return dict(key=job.key, repo=job.repo, kind=job.kind, route=job.route, turns=job.turns,
                    started=job.started)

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
            host=self.host, reports=self.reports,
            overages_off=self.tape["overages_off"]), sort_keys=True)

    def run(self):
        for self.minute in range(self.tape["start"], self.tape["end"] + 1):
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


def route_problems(rules, stage, route, author):
    """Judge one start against the operator file, without using the selection code."""
    policy = rules.config.policies["review" if stage == "review" else "implement"]
    if route not in (policy.primary,) + policy.alternatives:
        yield "unauthorized route"
    if stage == "review" and rules.config.routes[route].provider == author:
        yield "review by the author's provider"
    if rules.config.routes[route].access != "subscription":
        yield "added spend"


def audit(rules, tape, log):
    """Recheck a finished run from its event log alone. Return every violation found."""
    problems, open_attempts, finished = [], {}, set()
    authors, spent = {}, Counter()
    for event in log:
        minute, key = event["minute"], event["key"]
        if event["event"] == "finish":
            open_attempts.pop(event["item"], None)
            finished.add(key)
        if event["event"] != "start":
            continue
        item, route = event["item"], event["route"]
        if item in open_attempts or key in finished or f"{item}#review" in finished:
            problems.append(f"{minute} {key}: double claim")
        open_attempts[item] = key
        problems += [f"{minute} {key}: {problem} on {route}" for problem in
                     route_problems(rules, event["stage"], route, authors.get(item))]
        if event["stage"] == "build":
            authors[item] = rules.config.routes[route].provider
        pool = rules.route_pool.get(route)
        for window, length in WINDOWS.items() if pool else ():
            opened = minute // length * length
            spent[pool, window, opened] += event["turns"]
            others = sum(turns for at, turns in tape["outside"].get(pool, ())
                         if opened <= at <= minute)
            if opened <= tape["start"]:
                others += tape["used_before"][pool][window]
            if spent[pool, window, opened] + others > rules.pools[pool]["limits"][window]:
                problems.append(f"{minute} {key}: added spend, over the {window} allowance")
    return problems
