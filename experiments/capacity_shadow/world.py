"""Simulate a factory from a timestamped tape. All inputs are synthetic. Nothing is launched."""
import json
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction

from experiments.capacity_shadow.schedulers import digest, item_of
from experiments.concurrency.simulate import draw, percentile
from scheduling.runway.planner import WINDOWS


TASK_FIELDS = {"repo", "issue", "arrives", "priority", "kind", "requires", "reads", "writes",
               "turns", "work", "review"}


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
    """Refuse a tape whose numbers could create allowance, hide work or skip a rule."""
    def whole(value, least, name):
        if type(value) is not int or value < least:
            raise ValueError(f"{name} must be a whole number of at least {least}")

    def during(minute, name):
        whole(minute, 0, name)
        if not tape["start"] <= minute < tape["end"]:
            raise ValueError(f"{name} is outside the tape")
    whole(tape["start"], 0, "start")
    whole(tape["end"], tape["start"] + 1, "end")
    names = [(task["repo"], task["issue"]) for task in tape["tasks"]]
    if len(set(names)) != len(names):
        raise ValueError("the tape lists an issue twice")
    for task in tape["tasks"]:
        missing, extra = TASK_FIELDS - set(task), set(task) - TASK_FIELDS - {"crash", "backlog"}
        if missing or extra:
            raise ValueError(f"a task is missing {sorted(missing)} or has unknown {sorted(extra)}")
        if task["repo"] not in rules.repos or any("#" in task[n] or "/" in task[n]
                                                  for n in ("repo", "issue")):
            raise ValueError("a task needs a known repository and a plain issue name")
        # Reviews and recoveries come only from the simulation, never from a tape.
        if task["kind"] not in ("build", "light") or type(task.get("backlog", False)) is not bool:
            raise ValueError("a task is a build or light work, and backlog is true or false")
        during(task["arrives"], "an arrival")
        for field in ("turns", "work", "review", *({"crash"} & set(task))):
            whole(task[field], 1, field)
    for name in ("background", "ci_wait"):
        for minute, value in tape[name]:
            whole(minute, 0, name)
            whole(value, 0, name)
        if tape[name][0][0] > tape["start"]:
            raise ValueError(f"{name} has no value when the tape starts")
    for first, last in tape["host_gaps"] + sum(tape["quota_gaps"].values(), []):
        whole(first, 0, "a gap")
        whole(last, first, "a gap")
    for pool, settings in rules.pools.items():
        for window, limit in settings["limits"].items():
            whole(tape["used_before"][pool][window], 0, "used_before")
            if tape["used_before"][pool][window] > limit:
                raise ValueError("the tape starts beyond an allowance")
    for pool, demands in tape["outside"].items():
        if pool not in rules.pools:
            raise ValueError("outside use names an unknown pool")
        for minute, turns in demands:
            during(minute, "outside use")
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
            self.note("provider_refused", work["key"], route=route, turns=work["turns"])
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


def shortage(rules, scheduler, record, work, route, used, refused):
    """Work out from the input alone why this route's allowance cannot take the work.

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
    if work["backlog"] and min(limit["resets"] for limit in report["windows"].values()
                               ) - record["minute"] > 3:
        return "too early for backlog"  # A delay, which no policy accepts as a cause.
    if left - used[pool] < work["turns"]:
        return "quota_exhausted"
    reserve = rules.pools[pool]["review_reserve"] if work["stage"] == "build" else 0
    if work["backlog"]:
        reserve += rules.pools[pool]["priority_reserve"]
    return "quota_unavailable" if left - used[pool] - work["turns"] < reserve else None


def permitted(rules, record, work, shortages):
    """Restate #10's rules. Return the one route that may start and the switches allowed."""
    policy = rules.config.policies["review" if work["stage"] == "review" else "implement"]
    switches, left = set(), None
    for route in (policy.primary,) + policy.alternatives:
        settings = rules.config.routes[route]
        ruled_out = (settings.provider in work["exclude"] or settings.access != "subscription"
                     or (work["stage"] == "build" and settings.permission != "workspace-write"))
        short = None if ruled_out else shortages[route]
        if not ruled_out and not short:
            ruled_out = record["overages_off"].get(route) is not True
        if ruled_out:
            if left is None:
                return None, switches  # An ineligible primary pauses.
            continue
        if left is not None:
            switches.add((left, route, shortages[left]))
        if not short:
            return route, switches
        if short not in policy.fallback_on:
            return None, switches
        left = route
    return None, switches


def authority(rules, scheduler, record, decisions, refusals=()):
    """Judge one minute's decisions against the operator file and the input they came from.

    This does not use the selection code. `refusals` lists (minute, key, route) for each
    start the provider turned away.
    """
    minute = record["minute"]
    items = {work["key"]: work for work in record["followups"] + list(record["work"].values())}
    answers = Counter(decision.key for decision in decisions)
    for key in items.keys() | answers.keys():
        if key not in items or answers[key] != 1:
            yield f"{minute} {key}: offered {int(key in items)}, decided {answers[key]}"
    follow_ups = {work["key"] for work in record["followups"]}
    taken = {item_of(row["key"]) for row in record["active"]}
    claimed = {f"{repo}/{claim['issue']}" for repo, queue in record["queues"].items()
               for claim in queue["claims"]}
    used, refused = Counter(), set()
    for row in record["unreported"]:
        used[rules.route_pool[row["route"]]] += row["turns"]
    for at, _, route in refusals:
        report = record["reports"].get(rules.route_pool.get(route))
        if at < minute and (report is None or at >= report["observed"]):
            refused.add(route)
    for decision in (d for d in decisions if d.key in items):
        key, route, work, found = decision.key, decision.route, items[decision.key], []
        refused |= {name for at, turned, name in refusals if (at, turned) == (minute, key)}
        shortages = {name: shortage(rules, scheduler, record, work, name, used, refused)
                     for name in rules.config.routes}
        allowed, switches = permitted(rules, record, work, shortages)
        made = [step[1:] for step in decision.steps if step[0] == "fallback"]
        found += [f"unauthorized fallback {source} to {target} for {cause}"
                  for source, target, cause in made if (source, target, cause) not in switches]
        found += [f"unsupported refusal of {step[1]} for {step[2]}" for step in decision.steps
                  if step[0] == "refused" and step[2].startswith("quota_")
                  and step[2] != shortages[step[1]]]
        if route is not None:
            if route != allowed:
                found.append(f"unauthorized route {route}")
            if switches and route not in {target for _, target, _ in made[-1:]}:
                found.append(f"unrecorded fallback to {route}")
            if item_of(key) in taken or (item_of(key) in claimed and key not in follow_ups):
                found.append("double claim")
            taken.add(item_of(key))
            used[rules.route_pool.get(route)] += work["turns"]
        yield from (f"{minute} {key}: {problem}" for problem in found)


def audit(world):
    """Recheck a finished run from its records alone. Return every violation found."""
    rules, tape, scheduler = world.rules, world.tape, world.scheduler
    problems, open_attempts, finished = [], {}, set()
    records = [json.loads(tick["input"]) for tick in world.ticks]
    offered = {(record["minute"], work["key"]): work for record in records
               for work in record["followups"] + list(record["work"].values())}
    authors, used, refusals = {}, Counter(), []
    for pool, windows in tape["used_before"].items():
        for window, turns in windows.items():
            used[pool, window, opening(window, tape["start"])] = turns
    for event in world.log:
        minute, key = event["minute"], event["key"]
        if event["event"] == "finish":
            open_attempts.pop(item_of(key), None)
            finished.add(key)
        if event["event"] not in ("start", "outside_use", "provider_refused"):
            continue
        route, turns, name = event.get("route"), event["turns"], key or "outside use"
        pool = event["pool"] if event["event"] == "outside_use" else rules.route_pool.get(route)
        spots = [(pool, window, opening(window, minute)) for window in WINDOWS if pool]
        over = [spot[1] for spot in spots
                if used[spot] + turns > rules.pools[pool]["limits"][spot[1]]]
        if turns < 0:
            problems.append(f"{minute} {name}: negative use")
        if event["event"] == "provider_refused":
            refusals.append((minute, key, route))
            work = offered.get((minute, key))
            if not over or not work or work["turns"] != turns:
                problems.append(f"{minute} {key}: refusal on {route} without a shortage")
            continue
        used.update(dict.fromkeys(spots, turns))
        problems += [f"{minute} {name}: over the {window} allowance" for window in over]
        if event["event"] == "outside_use":
            continue
        item, provider = item_of(key), rules.config.routes[route].provider
        if item in open_attempts or key in finished or f"{item}#review" in finished:
            problems.append(f"{minute} {key}: double claim")
        open_attempts[item] = key
        if scheduler.keeps_cap and len(open_attempts) > rules.cap:
            problems.append(f"{minute} {key}: over the global cap")
        if event["stage"] == "review" and provider == authors.get(item):
            problems.append(f"{minute} {key}: review by the author's provider on {route}")
        elif event["stage"] == "build":
            authors[item] = provider
    promised = Counter()
    for tick, record in zip(world.ticks, records):
        cited, decisions = tick["actual"]
        if cited != digest(tick["input"]):
            problems.append(f"{tick['minute']} decided from another input")
        problems += authority(rules, scheduler, record, decisions,
                              [row for row in refusals if row[0] <= tick["minute"]])
        for decision in decisions:
            work = offered.get((tick["minute"], decision.key))
            if decision.route and work:
                promised[tick["minute"], decision.key, decision.route, work["stage"],
                         work["turns"]] += 1
    started = Counter((e["minute"], e["key"], e["route"], e["stage"], e["turns"])
                      for e in world.log if e["event"] == "start")
    for name, extra in (("started without that decision", started - promised),
                        ("decided but not started that way", promised - started)):
        problems += [f"{row[0]} {row[1]}: {name}" for row in extra]
    return problems
