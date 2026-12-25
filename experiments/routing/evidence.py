"""Learn a selection from one recorded sample and check it on another. Reads records only."""
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from math import sqrt
from pathlib import Path

from experiments.concurrency.simulate import draw
from metrics.model_comparison.compare import COHORT, LABEL, read_issues, unique_fields, validate_issue

SAMPLES = ("calibration", "holdout")
Z = 1.96


@dataclass(frozen=True)
class Tally:
    """Successes among known observations. Each issue or review case counts once."""
    good: int = 0
    known: int = 0

    @property
    def interval(self):
        """The Wilson 95% score interval that #49 reports."""
        if not self.known:
            return 0.0, 1.0
        n, p = self.known, self.good / self.known
        center = (self.good + Z ** 2 / 2) / (n + Z ** 2)
        margin = Z * sqrt(n * p * (1 - p) + Z ** 2 / 4) / (n + Z ** 2)
        return max(0.0, center - margin), min(1.0, center + margin)

    def __str__(self):
        low, high = self.interval
        return f"{self.good}/{self.known} [{low:.0%}, {high:.0%}]" if self.known else "0/0"


def digest(value):
    """Identify a record or setting by its content."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:12]


def tally(values):
    values = list(values)
    return Tally(sum(values), len(values))


def separated(better, worse):
    return better.interval[0] > worse.interval[1]


class Sample:
    """One recorded sample, as issue outcomes (#49) and review trials (#47).

    first[class, (provider, model)]   was the first revision accepted as it was?
    rework[(provider, model)]         did one rework fix a rejected first revision, in any class?
    trials[risk][case][(provider, model)]   what an independent, scored review did
    """

    def __init__(self, issues, reviews):
        if not isinstance(reviews, dict) or set(reviews) != {"arms", "trials"}:
            raise ValueError("reviews need exactly the fields arms and trials")
        self.digest = digest([issues, reviews])
        self.size = dict(issues=len(issues), review_trials=len(reviews["trials"]))
        # A review case names the change it covers, so issues and cases share their names.
        self.names = {("change", name) for name in issues} | {
            ("attempt", a["attempt"]) for row in issues.values() for a in row["attempts"]}
        self.skipped = Counter()
        first, rework = defaultdict(list), defaultdict(list)
        for row in issues.values():
            built = [a for a in row["attempts"] if a["role"] == "generation"]
            makers = {(a["provider"], a["model_version"]) for a in built}
            if len(makers) != 1 or any(a["role"] == "rescue" for a in row["attempts"]):
                self.skipped["no single author"] += 1  # The outcome cannot be put down to one model.
                continue
            if row["first_check_passed"] is None or row["verified"] is None:
                self.skipped["unknown outcome"] += 1
                continue
            maker = makers.pop()
            # A passing check is not enough. The first revision must also have been the last.
            first["/".join(row[field] for field in COHORT), maker].append(
                row["first_check_passed"] and row["verified"] and len(built) == 1)
            if len(built) > 1:  # Further retries say no more about how often one rework is enough.
                rework[maker].append(row["verified"] and len(built) == 2)
        self.first = {key: tally(values) for key, values in first.items()}
        self.rework = {key: tally(values) for key, values in rework.items()}
        self.trials = defaultdict(lambda: defaultdict(dict))
        for arm in reviews["arms"].values():
            if not isinstance(arm, dict) or set(arm) != {"provider", "model"}:
                raise ValueError("each review arm needs a provider and a model")
        unlisted = set()  # Cases in which any reviewer found a real defect that the key lacks.
        for row in reviews["trials"]:
            case, defects = row["case"], (row["in_play"], row["caught"])
            numbers = row["false_positives"], row["rounds"], row.get("extra", 0)
            if (type(row["scored"]) is not bool
                    or not all(type(number) is int and number >= 0 for number in numbers)
                    or not all(type(ids) is list for ids in defects)
                    or not all(type(name) is str for name in (case, *defects[0], *defects[1]))):
                raise ValueError(f"unusable review trial for case {case}")
            if row.get("extra", 0):
                unlisted.add(case)
        for row in reviews["trials"]:
            case, risk = row["case"], row["risk"]
            who = tuple(reviews["arms"][row["arm"]][field] for field in ("provider", "model"))
            self.names.add(("change", case))
            if row["scored"] is not True:
                self.skipped["review not scored"] += 1
                continue
            if row["rounds"] != 1:  # It may have caught in a later round what it first missed.
                self.skipped["several review rounds"] += 1
                continue
            if case in unlisted:  # It was neither clean nor defective only as planted.
                self.skipped["defect outside the key"] += 1
                continue
            if who in self.trials[risk][case]:
                raise ValueError(f"case {case} has two trials by one reviewer")
            self.trials[risk][case][who] = dict(
                planted=frozenset(row["in_play"]), held=bool(set(row["in_play"]) & set(row["caught"])),
                alarm=row["false_positives"] > 0)

    def reviewed(self, risk, who, among):
        """(defective changes that were held, clean changes that were passed).

        Any caught defect holds a change. Count only the cases that everyone in `among` reviewed
        with the same defects. Otherwise one reviewer's cases may be harder than another's.
        """
        held, passed = [], []
        for trials in self.trials.get(risk, {}).values():
            if set(among) <= set(trials) and len({trials[one]["planted"] for one in among}) == 1:
                mine = trials[who]
                (held.append(mine["held"]) if mine["planted"] else passed.append(not mine["alarm"]))
        return tally(held), tally(passed)


def separate(calibration, holdout):
    """Refuse to score on anything the selection was learned from."""
    shared = calibration.names & holdout.names
    if shared:
        kind, name = min(shared)
        raise ValueError(f"{len(shared)} records are in both samples, such as {kind} {name}")


def compare(sample, stage, group, candidate, default, least, among):
    """Compare two participants on one task class or risk. Return (status, text for each).

    `among` lists every reviewer the runs may use, so reviewers are judged on the same cases
    that the runs draw from.
    """
    if stage == "build":
        mine, theirs = (sample.first.get((group, who), Tally()) for who in (candidate, default))
        pairs = [(mine, theirs)]
    else:
        pairs = list(zip(sample.reviewed(group, candidate, among),
                         sample.reviewed(group, default, among)))
    mine, theirs = pairs[0]
    text = [" and ".join(str(pair[n]) for pair in pairs) for n in (0, 1)]
    if any(min(a.known, b.known) < least for a, b in pairs):
        return "thin", text
    # A reviewer who catches more must not do it by also holding up clean changes.
    if separated(theirs, mine) or any(separated(b, a) for a, b in pairs[1:]):
        return "worse", text
    return "better" if separated(mine, theirs) else "unclear", text


def options(trial, stage):
    """The operator's policies for a stage, as (policy, (provider, model)). The first is the default."""
    config = trial.rules.config
    routes = [(name, config.routes[config.policies[name].primary]) for name in trial.choices[stage]]
    return [(name, (route.provider, route.model)) for name, route in routes]


def learn(trial, groups, calibration):
    """Choose policies from the calibration sample alone.

    Return the new settings and every comparison. A choice moves away from the operator's default
    only when enough records show a clear difference.
    """
    chosen, found = {}, []
    for stage, group in groups:
        (default, usual), *others = options(trial, stage)
        best = None
        for policy, who in others:
            status, (mine, theirs) = compare(
                calibration, stage, group, who, usual, trial.least_known, trial.reviewers)
            found.append(dict(setting=f"{stage} {group}", stage=stage, group=group, default=default,
                              policy=policy, calibration=status, learned=mine, against=theirs))
            if status == "better":
                quality = (calibration.first[group, who] if stage == "build"
                           else calibration.reviewed(group, who, trial.reviewers)[0])
                best = max(best or (0,), (quality.interval[0], policy))
        chosen[f"{stage} {group}"] = best[1] if best else default
    for row in found:
        row["chosen"] = chosen[row["setting"]] == row["policy"]
    return chosen, found


def confirm(trial, found, holdout):
    """Look up each comparison in the held-out sample. This never changes a choice."""
    for row in found:
        who = dict(options(trial, row["stage"]))
        row["holdout"], (row["scored"], row["scored_against"]) = compare(
            holdout, row["stage"], row["group"], who[row["policy"]], who[row["default"]],
            trial.least_known, trial.reviewers)
    return found


def synthesize(rates, sizes, models, label):
    """Invent one sample from hidden rates. Every record is drawn separately for each label."""
    issues, attempts, trials = {}, set(), []

    def lucky(percent, *key):
        return draw(label, "/".join(map(str, key)), "sample", 0, 100) < percent
    for group, providers in rates["builds"].items():
        for provider, percent in providers.items():
            for n in range(sizes["builds"]):
                name = f"{label}-{len(issues) + 1}"
                passed = [lucky(percent, group, provider, n, 1)]
                while not passed[-1] and len(passed) < 3:
                    passed.append(lucky(rates["rework"], group, provider, n, len(passed) + 1))
                row = dict(zip(COHORT, group.split("/")), issue=name, verified=passed[-1],
                           first_check_passed=passed[0], attempts=[
                               dict(attempt=f"{name}.{k}", role="generation", provider=provider,
                                    model_version=models[provider], rework_tokens=100 * (k > 1),
                                    human_minutes=0, billed_cents=None)
                               for k in range(1, len(passed) + 1)])
                validate_issue(row, attempts)
                issues[name] = row
    for risk, providers in rates["reviews"].items():
        for n in range(2 * sizes["reviews"]):  # Half have one planted defect. Half are clean.
            planted = ["planted"] if n % 2 else []
            for provider, (held, passed) in providers.items():
                good = lucky(held if planted else passed, risk, provider, n)
                trials.append(dict(
                    case=f"{label}-{risk}-{n + 1}", arm=provider, risk=risk, scored=True, rounds=1,
                    in_play=planted, caught=planted if good else [],
                    false_positives=int(not planted and not good)))
    arms = {provider: dict(provider=provider, model=model) for provider, model in models.items()}
    return issues, dict(arms=arms, trials=trials)


def save(folder, issues, reviews):
    folder = Path(folder)
    folder.mkdir(parents=True)
    (folder / "issues.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in issues.values()), encoding="utf-8")
    (folder / "reviews.json").write_text(json.dumps(reviews, indent=1) + "\n", encoding="utf-8")


def read(folder):
    """Load one sample: #49's snapshot, and the trials from #47's JSON report with each arm's model."""
    folder = Path(folder)
    reviews = json.loads((folder / "reviews.json").read_text(encoding="utf-8"),
                         object_pairs_hook=unique_fields)
    try:
        return Sample(read_issues(folder / "issues.jsonl"), reviews)
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"unusable review trials: {type(error).__name__} {error}") from error


def usable_class(name):
    parts = name.split("/") if isinstance(name, str) else []
    return len(parts) == len(COHORT) and all(LABEL.fullmatch(part) for part in parts)
