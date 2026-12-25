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
        arrives = min(tape["end"] - 1, task["arrives"] + draw(seed, name, "arrives", 0, 7))
        return dict(task, arrives=arrives,
                    **{field: max(1, task[field] * scale[field] // 100) for field in scale})
    return dict(tape, tasks=[vary(task) for task in tape["tasks"]]) if seed else tape


def validate(rules, tape):
    """Refuse a tape whose numbers could create allowance or hide work."""
    def whole(value, least, name):
        if type(value) is not int or value < least:
            raise ValueError(f"{name} must be a whole number of at least {least}")
    names = [(task["repo"], task["issue"]) for task in tape["tasks"]]
    if len(set(names)) != len(names):
        raise ValueError("the tape lists an issue twice")
    for task in tape["tasks"]:
        for field in ("turns", "work", "review", *({"crash"} & set(task))):
            whole(task[field], 1, field)
        if not tape["start"] <= task["arrives"] < tape["end"]:
            raise ValueError("an issue arrives outside the tape")
    for pool, windows in tape["used_before"].items():
        for window, turns in windows.items():
            whole(turns, 0, "used_before")
            if turns > rules.pools[pool]["limits"][window]:
                raise ValueError("the tape starts beyond an allowance")
    for demands in tape["outside"].values():
        for _, turns in demands:
            whole(turns, 0, "outside use")


class World:
    """One run. `scheduler` acts. An optional `shadow` sees each input and only records."""

    def __init__(self, rules, tape, scheduler, shadow=None, slowdown=True):
        validate(rules, tape)
        self.rules, self.tape, self.slowdown = rules, tape, slowdown
        self.scheduler, self.shadow = scheduler, shadow
        self.tasks = {f"{t['repo']}/{t['issue']}": t for t in tape["tasks"]}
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


def expected_cause(rules, scheduler, record, work, route, used, refused):
    """Work out from the input alone why this route's allowance could not take the work.

    `used` counts turns that the reports do not show. `refused` names the routes where the
    provider has turned a start away since the pool's last report.
    """
    pool = rules.route_pool.get(route)
    report = record["reports"].get(pool)
    if route in refused:
        return "quota_exhausted"
    if (report is None or record["minute"] - report["observed"] > scheduler.max_age
            or any(limit["resets"] <= record["minute"] for limit in report["windows"].values())):
        return "quota_unavailable"
    left = min(limit["remaining"] for limit in report["windows"].values())
    if not scheduler.keeps_reserves:
        return None if left else "quota_exhausted"
    if left - used[pool] < work["turns"]:
        return "quota_exhausted"
    reserve = rules.pools[pool]["review_reserve"] if work["stage"] == "build" else 0
    if work["backlog"]:
        reserve += rules.pools[pool]["priority_reserve"]
    return "quota_unavailable" if left - used[pool] - work["turns"] < reserve else None


def ineligible(rules, record, work, route):
    """Why policy rules out a route whatever its allowance, or None."""
    settings = rules.config.routes[route]
    if settings.provider in work["exclude"]:
        return "review by the author's provider"
    if settings.access != "subscription":
        return "added spend"
    if record["overages_off"].get(route) is not True:
        return "overages not ruled out"
    if work["stage"] == "build" and settings.permission != "workspace-write":
        return "permission not granted"
    return None


def authority(rules, scheduler, record, decisions, refusals=()):
    """Judge one minute's decisions against the operator file and the input they came from.

    This does not use the selection code. `refusals` lists (minute, key, route) for each
    start the provider turned away.
    """
    items = {work["key"]: work for work in record["followups"] + list(record["work"].values())}
    follow_ups = {work["key"] for work in record["followups"]}
    taken = {item_of(row["key"]) for row in record["active"]}
    claimed = {f"{repo}/{claim['issue']}" for repo, queue in record["queues"].items()
               for claim in queue["claims"]}
    used = Counter()
    for row in record["unreported"]:
        used[rules.route_pool[row["route"]]] += row["turns"]
    refused = set()
    for minute, _, route in refusals:
        report = record["reports"].get(rules.route_pool.get(route))
        if minute < record["minute"] and (report is None or minute >= report["observed"]):
            refused.add(route)
    for decision in decisions:
        work, found = items[decision.key], []
        policy = rules.config.policies["review" if work["stage"] == "review" else "implement"]
        order = (policy.primary,) + policy.alternatives
        refused |= {route for minute, key, route in refusals
                    if (minute, key) == (record["minute"], decision.key)}

        def cause_of(route):
            return expected_cause(rules, scheduler, record, work, route, used, refused)

        reached = policy.primary
        for _, source, target, cited in (s for s in decision.steps if s[0] == "fallback"):
            reached = target
            if target not in order[1:] or source not in order[:order.index(target)]:
                found.append(f"unauthorized fallback to {target}")
                continue
            if cited != cause_of(source):
                found.append(f"fallback from {source} for an unsupported cause")
            for route in order[:order.index(target)]:
                # Policy may pass over an alternative, but an ineligible primary must pause.
                if route != policy.primary and ineligible(rules, record, work, route):
                    continue
                if ineligible(rules, record, work, route) or cause_of(route) not in policy.fallback_on:
                    found.append(f"unauthorized fallback past {route}")
        route, item = decision.route, item_of(decision.key)
        if route is not None:
            if route not in order:
                found.append(f"unauthorized route {route}")
            elif route != reached:
                found.append(f"unauthorized fallback to {route}")
            problem = ineligible(rules, record, work, route)
            if problem:
                found.append(f"{problem} on {route}")
            if item in taken or (item in claimed and decision.key not in follow_ups):
                found.append("double claim")
            taken.add(item)
            used[rules.route_pool.get(route)] += work["turns"]
        yield from (f"{record['minute']} {decision.key}: {problem}" for problem in found)


def audit(world):
    """Recheck a finished run from its records alone. Return every violation found."""
    rules, tape, scheduler = world.rules, world.tape, world.scheduler
    problems, open_attempts, finished = [], {}, set()
    authors, used = {}, Counter()
    for pool, windows in tape["used_before"].items():
        for window, turns in windows.items():
            used[pool, window, opening(window, tape["start"])] = turns
    for event in world.log:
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
            if scheduler.keeps_cap and len(open_attempts) > rules.cap:
                problems.append(f"{minute} {key}: over the global cap")
            provider = rules.config.routes[route].provider
            if event["stage"] == "review" and provider == authors.get(item):
                problems.append(f"{minute} {key}: review by the author's provider on {route}")
            elif event["stage"] == "build":
                authors[item] = provider
        name = key or "outside use"
        if event["turns"] < 0:
            problems.append(f"{minute} {name}: negative use")
        pool = event["pool"] if event["event"] == "outside_use" else rules.route_pool.get(route)
        for window in WINDOWS if pool else ():
            used[pool, window, opening(window, minute)] += event["turns"]
            if used[pool, window, opening(window, minute)] > rules.pools[pool]["limits"][window]:
                problems.append(f"{minute} {name}: over the {window} allowance")
    refusals = [(event["minute"], event["key"], event["route"]) for event in world.log
                if event["event"] == "provider_refused"]
    promised = Counter()
    for tick in world.ticks:
        record = json.loads(tick["input"])
        cited, decisions = tick["actual"]
        if cited != digest(tick["input"]):
            problems.append(f"{tick['minute']} decided from another input")
        problems += authority(rules, scheduler, record, decisions,
                              [row for row in refusals if row[0] <= tick["minute"]])
        items = {w["key"]: w for w in record["followups"] + list(record["work"].values())}
        promised.update((tick["minute"], d.key, d.route, items[d.key]["stage"],
                         items[d.key]["turns"]) for d in decisions if d.route)
    started = Counter((e["minute"], e["key"], e["route"], e["stage"], e["turns"])
                      for e in world.log if e["event"] == "start")
    for name, extra in (("started without that decision", started - promised),
                        ("decided but not started that way", promised - started)):
        problems += [f"{row[0]} {row[1]}: {name}" for row in extra]
    return problems
