"""Run one policy on the #51 capacity replay, with reviews that can fail. Nothing is launched."""
import json
from collections import Counter, defaultdict
from dataclasses import replace
from fractions import Fraction
from types import SimpleNamespace

from experiments.capacity_shadow.schedulers import Decision, Existing, Rules, digest, item_of
from experiments.capacity_shadow.world import (
    WINDOWS, World, earlier_reports, in_gap, jitter, misreported, opening, permitted, shortage)
from experiments.concurrency.simulate import draw
from experiments.routing.evidence import Tally, usable_class
from scheduling.unlock.planner import plan as unlock_plan

RULES = ("operator", "pools", "route_pool", "repos", "global_cap", "load_percent", "review_turns")
NUMBERS = ("rework_percent", "review_limit", "person_minutes", "starved_minutes", "least_known")
PLANNERS = ("dispatcher", "unlock")


class Trial:
    """Trusted operator settings: the #51 rules, and which policies the experiment may choose."""

    def __init__(self, row):
        if set(row) != {*RULES, *NUMBERS, "choices", "families", "pace_percent", "tolerated_minutes"}:
            raise ValueError("unusable trial settings")
        self.rules = Rules({name: row[name] for name in RULES})
        self.choices, self.families = row["choices"], row["families"]
        self.pace, self.tolerated = row["pace_percent"], row["tolerated_minutes"]
        if set(self.tolerated) != {"longest_wait", "other_wait"}:
            raise ValueError("only the two waits may get worse by a tolerated number of minutes")
        if any(type(n) is not int or n < 1 for n in [
                *(row[n] for n in NUMBERS), *self.pace.values(), *self.tolerated.values()]):
            raise ValueError("trial numbers must be positive whole numbers")
        for name in NUMBERS:
            setattr(self, name, row[name])
        config = self.rules.config
        if set(self.choices) != {"build", "review"} or not all(self.choices.values()):
            raise ValueError("choices need at least one build and one review policy")
        for stage, names in self.choices.items():
            if len(set(names)) != len(names) or not set(names) <= set(config.policies):
                raise ValueError(f"{stage} choices must be distinct policies in the operator file")
            for name in names:
                route = config.routes[config.policies[name].primary]
                if route.access != "subscription" or (
                        stage == "build" and route.permission != "workspace-write"):
                    raise ValueError(f"{name}: its primary route cannot do this work")
        # Excluding an author's provider only ensures independence if no two share a model family.
        owners = defaultdict(set)
        for route in config.routes.values():
            owners[self.families.get(route.model)].add(route.provider)
        if None in owners or any(len(providers) > 1 for providers in owners.values()):
            raise ValueError("every model needs a known family that no other provider serves")
        if self.primary(self.choices["review"][0]).provider in self.authors():
            raise ValueError("the default reviewer must never be an author")
        if not {route.provider for route in config.routes.values()} <= set(self.pace):
            raise ValueError("every provider needs a pace")

        self.reviewers = [(route.provider, route.model) for route in self.reachable("review")]

    def primary(self, policy):
        config = self.rules.config
        return config.routes[config.policies[policy].primary]

    def reachable(self, stage):
        """Every subscription route that some permitted policy could use for this stage."""
        config, names = self.rules.config, set()
        for policy in self.choices[stage]:
            names |= {config.policies[policy].primary, *config.policies[policy].alternatives}
        return [route for name, route in sorted(config.routes.items())
                if name in names and route.access == "subscription"
                and (stage == "review" or route.permission == "workspace-write")]

    def authors(self):
        return {route.provider for route in self.reachable("build")}

    def defaults(self, groups):
        """The settings in use today: the dispatcher's order and the operator's first choices."""
        return dict(order="dispatcher",
                    **{f"{stage} {group}": self.choices[stage][0] for stage, group in groups})


def groups_of(classes):
    """The build class and review risk of every task on a tape, as (stage, group)."""
    return ([("build", name) for name in sorted(set(classes.values()))]
            + [("review", risk) for risk in sorted({c.split("/")[-1] for c in classes.values()})])


def vary(tape, classes, milestone, seed):
    """One variation: other durations and other names, the same for every policy.

    The dispatcher breaks ties by name. Shuffled prefixes stop the names chosen for this tape from
    deciding who goes first. Arrivals stay put, because a release is filed as one batch.
    """
    jittered = jitter(tape, seed)["tasks"]
    ranked = sorted(tape["tasks"], key=lambda t: (draw(seed, f"{t['repo']}/{t['issue']}", "name", 0,
                                                      10 ** 9), t["repo"], t["issue"]))
    names = {(t["repo"], t["issue"]): f"{n:02}-{t['issue']}" for n, t in enumerate(ranked)}
    tasks = [dict(new, arrives=old["arrives"], issue=names[old["repo"], old["issue"]],
                  requires=[names[old["repo"], needed] for needed in old["requires"]])
             for old, new in zip(tape["tasks"], jittered)]
    items = {f"{repo}/{issue}": f"{repo}/{name}" for (repo, issue), name in names.items()}
    return SimpleNamespace(
        tape=dict(tape, tasks=tasks), milestone=items[milestone],
        classes={items[item]: group for item, group in classes.items()},
        original={new: old for old, new in items.items()},
        # Planned minutes. A scheduler must not know how long this variation really takes.
        planned={(t["repo"], names[t["repo"], t["issue"]]): t["work"] + t["review"]
                 for t in tape["tasks"]})


class Policy(Existing):
    """The #51 "existing" scheduler with two switches: the order of ties, and the policy per group."""

    def __init__(self, trial, settings, planned):
        super().__init__(trial.rules)
        if settings["order"] not in PLANNERS:
            raise ValueError("unknown order")
        for name, policy in settings.items():
            if name != "order" and policy not in trial.choices[name.split(" ")[0]]:
                raise ValueError(f"{name}: {policy} is not a choice the operator allows")
        self.trial, self.settings, self.planned = trial, settings, planned

    def _prepare(self, record):
        """Leave reading the quota reports to `_place`. Most minutes have nothing to place."""
        self._read = False

    def _ready(self, record):
        if self.settings["order"] == "dispatcher":
            return super()._ready(record)
        ready, ranked, deferred = [(work, None) for work in record["followups"]], [], []
        turns = defaultdict(list)  # (rank, repository) -> its work, most useful first
        for repo, queue in record["queues"].items():
            waited = {task["issue"]: task["waited"] for task in queue["tasks"]}
            result = unlock_plan(queue, {issue: self.planned[repo, issue] for issue in waited})
            for row in result["assigned"]:
                work = record["work"][f"{repo}/{row['issue']}"]
                rank = work["backlog"], row["effective_priority"], -waited[row["issue"]]
                ranked.append((rank, work["key"], repo))
                turns[rank, repo].append((work, waited[row["issue"]]))
            for row in result["deferred"]:
                code = row["reasons"][0]["code"]
                deferred.append(Decision(record["work"][f"{repo}/{row['issue']}"]["key"], None, code,
                                         (("delayed", "planner", code),), row["next_waited"]))
        # Merge repositories as the existing scheduler does. Only the order within one changes.
        ready += [turns[rank, repo].pop(0) for rank, _, repo in sorted(ranked)]
        return ready, deferred

    def _place(self, work, record, start):
        if not self._read:
            super()._prepare(record)
            self._read = True
        return super()._place(dict(work, policy=self.policy(work)), record, start)

    def policy(self, work):
        """The chosen policy, or the default when the chosen reviewer's provider is an author."""
        group = work["class"] if work["stage"] == "build" else work["class"].split("/")[-1]
        name = self.settings[f"{work['stage']} {group}"]
        blocked = self.trial.primary(name).provider in work["exclude"]
        return self.trial.choices[work["stage"]][0] if blocked else name


class Factory(World):
    """The capacity replay, plus rework, missed defects and decisions by a person.

    Whether a revision is clean and whether a reviewer notices are drawn at the rates in the
    held-out sample. The draws depend only on the seed, the task and the round, so policies that
    make the same choice for a task get the same luck.
    """

    def __init__(self, trial, varied, scheduler, holdout, seed):
        if any("crash" in task or task.get("backlog") for task in varied.tape["tasks"]):
            raise ValueError("this comparison has no crashes or backlog work")
        self.trial, self.varied, self.holdout, self.seed = trial, varied, holdout, seed
        self.authors, self.rounds = defaultdict(set), Counter()
        self.clean, self.people = {}, {}
        super().__init__(trial.rules, varied.tape, scheduler)

    def happens(self, rate, item, purpose, number):
        return (draw(self.seed, self.varied.original[item], purpose, number, 10 ** 9) * rate.known
                < rate.good * 10 ** 9)

    def who(self, route):
        route = self.rules.config.routes[route]
        return route.provider, route.model

    def work(self, item, stage, kind=None):
        work = dict(super().work(item, stage, kind), **{"class": self.varied.classes[item]})
        if stage == "review":
            return dict(work, key=f"{item}#review-{self.rounds[item] + 1}",
                        exclude=sorted(self.authors[item]))
        return dict(work, turns=self.shorten(work["turns"])) if kind == "recovery" else work

    def price(self, key):
        """The turns an attempt must use, from the tape and the trial settings."""
        if stage_of(key) == "review":
            return self.rules.review_turns
        turns = self.tasks[item_of(key)]["turns"]
        return turns if key.endswith("#1") else self.shorten(turns)

    def shorten(self, amount):
        return -(-amount * self.trial.rework_percent // 100)

    def start(self, work, route):
        if not super().start(work, route):
            return False
        provider = self.who(route)[0]
        job = self.running[-1]
        job.left *= Fraction(self.trial.pace[provider], 100)
        if work["kind"] == "recovery":
            job.left *= Fraction(self.trial.rework_percent, 100)
        if work["stage"] == "build":
            self.authors[item_of(work["key"])].add(provider)
        return True

    def finish_jobs(self):
        for item in [i for i, until in self.people.items() if until <= self.minute]:
            del self.people[item]
            self.accept(item, clean=True, person=True)
        for job in [j for j in self.running if j.left <= 0]:
            self.running.remove(job)
            item = item_of(job.key)
            self.note("finish", job.key, stage=job.stage)
            (self.built if job.stage == "build" else self.reviewed)(item, self.who(job.route))

    def makes_clean(self, item, who, number, before):
        """Is the change clean after this build? `before` says whether it already was."""
        if number == 1:
            rate = self.holdout.first[self.varied.classes[item], who]
        elif before:  # Work on a false alarm leaves a clean change clean.
            return True
        else:
            rate = self.holdout.rework[who]
        return self.happens(rate, item, "build", number)

    def verdict(self, item, who, number, clean):
        """What must follow this review: (event, its details)."""
        held, passed = self.holdout.reviewed(self.varied.classes[item].split("/")[-1], who,
                                             self.trial.reviewers)
        right = self.happens(passed if clean else held, item, "clean" if clean else "defect", number)
        if right == clean:  # A clean change passed, or a defect was missed.
            return "accepted", dict(clean=clean, person=False)
        # Changes are requested, for a caught defect or a false alarm.
        if number >= self.trial.review_limit:
            return "handed_over", {}
        return "rework", dict(needless=clean)

    def built(self, item, who):
        self.clean[item] = self.makes_clean(item, who, self.attempts[item], self.clean.get(item))
        self.followups.append(self.work(item, "review"))
        self.note("review_requested", f"{item}#review-{self.rounds[item] + 1}")

    def reviewed(self, item, who):
        self.rounds[item] += 1
        event, details = self.verdict(item, who, self.rounds[item], self.clean[item])
        if event == "accepted":
            return self.accept(item, **details)
        self.note(event, item, **details)
        if event == "handed_over":
            self.people[item] = self.minute + self.trial.person_minutes
        else:
            self.followups.append(self.work(item, "build", "recovery"))

    def accept(self, item, clean, person):
        self.done.add(item)
        del self.claimed[item]
        self.note("accepted", item, clean=clean, person=person)


def measure(world):
    """What one run delivered. Unfinished work counts at its age when the tape ends."""
    trial, end, start = world.trial, world.tape["end"], world.tape["start"]
    accepted = {e["key"]: e for e in world.log if e["event"] == "accepted"}
    counts = Counter(e["event"] for e in world.log)
    began = {}
    for event in world.log:
        if event["event"] == "start":
            began.setdefault(item_of(event["key"]), event["minute"])
    waits = {}  # From the minute a task could first start. Nobody waits before that.
    for item, task in world.tasks.items():
        needed = [accepted.get(f"{task['repo']}/{name}") for name in task["requires"]]
        if None not in needed:
            waits[item] = began.get(item, end) - max(
                [task["arrives"], *(event["minute"] for event in needed)])
    home = world.tasks[world.varied.milestone]["repo"]
    other = [wait for item, wait in waits.items() if world.tasks[item]["repo"] != home]
    clean = sum(event["clean"] for event in accepted.values())
    released = accepted.get(world.varied.milestone)
    parts, found = [world.varied.milestone], set()  # The milestone and everything it requires.
    while parts:
        part = parts.pop()
        if part not in found:
            found.add(part)
            parts += [f"{home}/{name}" for name in world.tasks[part]["requires"]]
    return dict(
        release=(released["minute"] if released else end) - start,
        clean_release=int(released is not None and all(accepted[part]["clean"] for part in found)),
        verified=clean * 60 / (end - start), escaped=len(accepted) - clean,
        rework=counts["rework"], needless=sum(e.get("needless", False) for e in world.log),
        interventions=counts["handed_over"], longest_wait=max(waits.values(), default=0),
        starved=sum(wait >= trial.starved_minutes for wait in waits.values()),
        other_wait=sum(other) / len(other) if other else 0,
        released=int(released is not None),
        turns=sum(e["turns"] for e in world.log if e["event"] == "start"))


def stage_of(key):
    """What an attempt is for, from the key it was offered under."""
    return "review" if "#review-" in key else "build"


def audit(world, settings):
    """Recheck one run from its log and recorded inputs. Return every violation found.

    The policy is worked out here from `settings`, the operator's choices and the authors in the
    log. The route it allows comes from #51's restatement of the provider rules. Neither uses the
    code that made the choice.
    """
    trial, rules, scheduler = world.trial, world.rules, world.scheduler
    problems, config = [], rules.config
    events, charges = defaultdict(list), []
    for event in world.log:
        events[event["minute"]].append(event)
        if event["event"] in ("start", "outside_use"):
            pool = event.get("pool") or rules.route_pool.get(event["route"])
            charges.append((event["minute"], pool, event["key"], event["turns"]))
    accepted, active, claimed, authors = set(), {}, set(), defaultdict(set)
    clean, due = {}, {}  # item -> the (minute, event, details) that its last review calls for
    used, refused = Counter(), {}
    for pool, windows in world.tape["used_before"].items():
        for window, turns in windows.items():
            used[pool, window, opening(window, world.tape["start"])] = turns
    records = [json.loads(tick["input"]) for tick in world.ticks]
    tape, reported = world.tape, {}  # pool -> the minute of the report that should be the latest
    # Work can still finish in the minute when the tape ends, after the last decision.
    closing = dict(minute=tape["end"], input="", actual=(digest(""), []))
    nothing = dict(minute=tape["end"], followups=[], work={}, reports={})
    for tick, record, earlier in zip([*world.ticks, closing], [*records, nothing],
                                     [*earlier_reports(records), {}]):
        minute = tick["minute"]
        if tick is not closing:
            reported.update({pool: minute for pool in rules.pools
                             if not in_gap(tape["quota_gaps"].get(pool, ()), minute)})
            # The scheduler can only be judged on input that matches the tape and the log.
            problems += [f"{minute} the input does not match the {name}" for name, wrong in (
                ("clock", record["minute"] != minute),
                ("decision", tick["actual"][0] != digest(tick["input"])),
                ("tape's overage settings", record["overages_off"] != tape["overages_off"]),
                ("tape's report times", reported != {
                    pool: report["observed"] for pool, report in record["reports"].items()}),
                ("pools", any(report["provider"] != rules.pools[pool]["provider"]
                              or set(report["windows"]) != set(rules.pools[pool]["limits"])
                              for pool, report in record["reports"].items())),
            ) if wrong]
            problems += misreported(rules, tape, charges, record)
        demand = [(pool, wanted) for pool, rows in tape["outside"].items()
                  for at, wanted in rows if at == minute and tick is not closing]
        decisions = {d.key: d for d in tick["actual"][1]}
        work = {w["key"]: w for w in record["followups"] + list(record["work"].values())}

        def short_of(pool, turns):
            """The windows in which this pool cannot cover these turns now."""
            return [window for window, limit in rules.pools[pool]["limits"].items()
                    if used[pool, window, opening(window, minute)] + turns > limit]
        asked = Counter(d.key for d in tick["actual"][1])
        problems += [f"{minute} {key}: offered {int(key in work)}, decided {asked[key]}"
                     for key in sorted(work.keys() | asked.keys())
                     if asked[key] != int(key in work)]

        # A refusal counts until the pool's next report.
        refused = {route: at for route, at in refused.items()
                   if at >= reported.get(rules.route_pool[route], 0)}
        def allowed(key):
            """The route and fallbacks the operator permits, given the refusals so far."""
            item, offered = item_of(key), work[key]
            stage = stage_of(key)
            group, choices = world.varied.classes[item], trial.choices[stage]
            name = settings[f"{stage} {group if stage == 'build' else group.split('/')[-1]}"]
            if name not in choices:
                return None, set()
            wrote = {config.routes[route].provider for route in authors[item]}
            if stage == "review" and trial.primary(name).provider in wrote:
                name = choices[0]
            offered = dict(offered, stage=stage, exclude=sorted(wrote) if stage == "review" else [])
            policies = dict.fromkeys(("implement", "review"), config.policies[name])
            view = SimpleNamespace(config=replace(config, policies=policies),
                                   route_pool=rules.route_pool, pools=rules.pools)
            short = {name: shortage(view, scheduler, record, earlier, offered, name, Counter(), refused)
                     for name in config.routes}
            return permitted(view, record, offered, short)

        for event in events[minute]:
            kind, key = event["event"], event["key"]
            item = item_of(key) if "#" in key else key
            if kind in ("start", "provider_refused") and key not in work:
                problems.append(f"{minute} {key}: not offered in this minute")
                continue
            if kind == "outside_use":
                pool, wanted = demand.pop(0) if demand else (None, 0)
                left = min(limit - used[pool, window, opening(window, minute)] for window, limit
                           in rules.pools[event["pool"]]["limits"].items())
                if (event["pool"], event["turns"]) != (pool, min(wanted, left)):
                    problems.append(f"{minute} outside use does not match the tape")
                for window in WINDOWS:
                    used[event["pool"], window, opening(window, minute)] += event["turns"]
            elif kind == "finish":
                begun, route = active.pop(item, (None, None))
                if begun != key or event["stage"] != stage_of(key):
                    problems.append(f"{minute} {key}: finished without a matching start")
                if begun != key or route is None:
                    continue
                number = int(key.rpartition("#")[2].replace("review-", ""))
                if stage_of(key) == "build":
                    clean[item] = world.makes_clean(item, world.who(route), number, clean.get(item))
                elif item in clean:
                    due[item] = minute, *world.verdict(item, world.who(route), number, clean[item])
            elif kind in ("accepted", "rework", "handed_over"):
                details = {name: value for name, value in event.items()
                           if name not in ("minute", "event", "key")}
                if due.pop(item, None) != (minute, kind, details):
                    problems.append(f"{minute} {item}: {kind} does not follow from its reviews")
                if kind == "handed_over":
                    due[item] = (minute + trial.person_minutes, "accepted",
                                 dict(clean=True, person=True))
                elif kind == "accepted":
                    accepted.add(item)
                    claimed.discard(item)
            elif kind == "provider_refused":
                pool = rules.route_pool.get(event["route"])
                if event["route"] != allowed(key)[0]:
                    problems.append(f"{minute} {key}: unauthorized attempt on {event['route']}")
                if (pool is None or event["turns"] != world.price(key)
                        or not short_of(pool, event["turns"])):
                    problems.append(f"{minute} {key}: refusal without a shortage")
                else:  # Only a true refusal can excuse a fallback.
                    refused[event["route"]] = minute
            elif kind == "start":
                task, route = world.tasks[item], config.routes[event["route"]]
                permitted_route, switches = allowed(key)
                decision, turns = decisions.get(key), world.price(key)
                made = decision.steps if decision else ()
                steps = [step[1:] for step in made if step[0] == "fallback"]
                needed = {f"{task['repo']}/{name}" for name in task["requires"]}
                family = trial.families[route.model]
                wrote = {trial.families[config.routes[name].model] for name in authors[item]}
                claimed.add(item)
                checks = (
                    ((event["stage"], event["repo"]) != (stage_of(key), task["repo"]),
                     "recorded as the wrong stage or repository"),
                    (event["turns"] != turns, "charged the wrong number of turns"),
                    (decision is None or decision.route != event["route"]
                     or made[-1:] != (("started", event["route"], turns),), "not started as decided"),
                    (event["route"] != permitted_route, f"unauthorized route {event['route']}"),
                    (not set(steps) <= switches or bool(steps) != bool(switches),
                     "a fallback without its recorded cause"),
                    (route.access != "subscription", "metered route"),
                    (item in active or item in accepted, "double claim"),
                    (not needed <= accepted, "started before a prerequisite"),
                    (stage_of(key) == "review" and family in wrote,
                     "review by an author's model family"),
                    (sum(world.tasks[i]["repo"] == task["repo"] for i in claimed)
                     > rules.repos[task["repo"]], "over the repository's slots"))
                problems += [f"{minute} {key}: {text}" for wrong, text in checks if wrong]
                active[item] = key, permitted_route  # Any other route is already a violation.
                if stage_of(key) == "build":
                    authors[item].add(event["route"])
                pool = rules.route_pool.get(event["route"])
                problems += [f"{minute} {key}: over the {window} allowance"
                             for window in (short_of(pool, event["turns"]) if pool else ())]
                for window in WINDOWS if pool else ():
                    used[pool, window, opening(window, minute)] += event["turns"]
        begun = Counter(e["key"] for e in events[minute] if e["event"] == "start")
        problems += [f"{minute} {key}: decided but not started once" for key, decision in
                     decisions.items() if decision.route and begun[key] != 1]
        problems += [f"{minute} {item}: {kind} is missing" for item, (at, kind, _) in due.items()
                     if at <= minute]
        problems += [f"{minute} outside use on {pool} is missing" for pool, _ in demand]
    # Last, repeat the run. This finds anything above that was left out, moved or added.
    try:
        policy = Policy(trial, settings, world.varied.planned)
    except ValueError as error:
        return [*problems, str(error)]
    again = Factory(trial, world.varied, policy, world.holdout, world.seed).run()
    if (again.log, again.ticks) != (world.log, world.ticks):
        problems.append("a second run from the same inputs gives another log")
    return problems


def check_scenario(trial, tape, classes, milestone, holdout):
    """Refuse a comparison whose outcomes the held-out sample cannot supply."""
    items = {f"{task['repo']}/{task['issue']}" for task in tape["tasks"]}
    if set(classes) != items or not all(map(usable_class, classes.values())):
        raise ValueError("every task needs a class such as fix/Python/small/low")
    if milestone not in items:
        raise ValueError("the milestone must be a task on the tape")
    thin = []

    def need(rate, name):
        if not rate.known:
            raise ValueError(f"no held-out outcome for {name}")
        if rate.known < trial.least_known:
            thin.append(f"{name} rests on {rate.known} held-out records")
    for stage, group in groups_of(classes):
        for route in trial.reachable(stage):
            who = route.provider, route.model
            if stage == "build":
                need(holdout.first.get((group, who), Tally()), f"{group} by {route.model}")
            else:
                rates = holdout.reviewed(group, who, trial.reviewers)
                for rate, name in zip(rates, ("defects", "clean changes")):
                    need(rate, f"{group}-risk {name} reviewed by {route.model}")
    for route in trial.reachable("build"):
        need(holdout.rework.get((route.provider, route.model), Tally()), f"rework by {route.model}")
    return thin
