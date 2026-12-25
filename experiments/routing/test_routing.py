import copy
import io
import json
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# First, because it needs the top-level review folder. Once the provider modules can be imported by
# bare name, their review.py hides that folder.
from experiments.review_quality import evaluate as review_quality
from experiments.capacity_shadow.replay import load as capacity_tape
from experiments.capacity_shadow.schedulers import Existing, item_of
from experiments.capacity_shadow.world import World
from experiments.routing import compare as routing
from experiments.routing.evidence import (
    Sample, Tally, compare, learn, save, separate)
from experiments.routing.factory import Factory, Policy, Trial, audit, check_scenario, measure, vary
from metrics.model_comparison.compare import FIXTURE as ISSUES, rate, read_issues

EXPECTED = Path(__file__).with_name("expected.txt")
FEATURE, SMALL = "feature/Python/large/high", "fix/Python/small/low"
CLAUDE, CODEX = ("claude", "claude-example"), ("codex", "codex-example")
GEMINI = ("gemini", "gemini-example")


def trial(edit=lambda row: None):
    row = routing.load("trial")
    edit(row)
    return Trial(row)


def outcomes(first=(1, 1), rework=(1, 1), held=(1, 1), passed=(1, 1)):
    """A held-out sample in which every model behaves the same, at these exact rates."""
    return SimpleNamespace(
        first=_Same(Tally(*first)), rework=_Same(Tally(*rework)),
        reviewed=lambda risk, who, among: (Tally(*held), Tally(*passed)))


class _Same(dict):
    def __init__(self, value):
        self.value = value

    def __missing__(self, key):
        return self.value


def small(*names, requires=(), classes=None, **changes):
    """A short tape with builds in one repository, all arriving at the start."""
    tasks = [dict(repo="orchard", issue=name, arrives=0, priority=1, kind="build",
                  requires=list(dict(requires).get(name, [])), reads=[], writes=[f"src/{name}"],
                  turns=2, work=10, review=4) for name in names]
    tape = dict(copy.deepcopy(routing.load("tapes")["flat"]["tape"]), tasks=tasks, **changes)
    return tape, {f"orchard/{name}": (classes or {}).get(name, FEATURE) for name in names}


def run(tape, classes, holdout, settings=None, rules=None, seed=1, milestone=None):
    rules = rules or trial()
    varied = vary(tape, classes, milestone or next(iter(classes)), seed)
    base = rules.defaults([("build", c) for c in classes.values()]
                          + [("review", c.split("/")[-1]) for c in classes.values()])
    settings = dict(base, **settings or {})
    world = Factory(rules, varied, Policy(rules, settings, varied.planned), holdout, seed).run()
    world.settings = settings
    return world


def events(world, kind):
    return [event for event in world.log if event["event"] == kind]


class ReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.names = [row["name"] for row in routing.load("scenarios")["scenarios"]]
        cls.reports = {report["name"]: report for report in routing.evaluate(cls.names)}

    def policy(self, name):
        return self.reports[name]["recommendation"]["policy"]

    def test_report_matches_the_committed_output(self):
        self.assertEqual(routing.render(list(self.reports.values())) + "\n",
                         EXPECTED.read_text(encoding="utf-8"))

    def test_no_run_breaks_a_rule(self):
        for report in self.reports.values():
            self.assertEqual(report["violations"], [])

    def test_each_policy_changes_only_what_its_name_says(self):
        for report in self.reports.values():
            settings = report["settings"]
            changed = {arm: {c["setting"] for c in routing.switches(settings["baseline"], settings[arm])}
                       for arm in routing.ARMS}
            self.assertEqual(changed["baseline"], set())
            self.assertEqual(changed["critical-path"], {"order"})
            self.assertNotIn("order", changed["model"])
            self.assertEqual(changed["combined"], changed["model"] | {"order"})

    def test_control_gives_the_same_result_for_all_policies(self):
        control = self.reports["control"]
        for arm in routing.ARMS:
            self.assertEqual({e["status"] for e in control["results"][arm]["effects"].values()}, {"same"})
        self.assertEqual(self.policy("control"), "baseline")

    def test_drift_is_a_regression_and_rules_the_selection_out(self):
        drift = self.reports["drift"]
        self.assertEqual(drift["settings"], self.reports["release"]["settings"])
        for arm in ("model", "combined"):
            blocking = [f["text"] for f in drift["results"][arm]["flags"] if f["blocks"]]
            self.assertTrue(any("held-out records are worse" in text for text in blocking))
        self.assertEqual(self.policy("drift"), "critical-path")

    def test_thin_records_change_no_selection_and_are_flagged(self):
        thin = self.reports["thin"]
        self.assertEqual(thin["settings"]["model"], thin["settings"]["baseline"])
        self.assertIn("8 comparisons had too few calibration records and kept the default",
                      [f["text"] for f in thin["results"]["model"]["flags"]])

    def test_a_recommendation_can_be_undone_and_assigns_nothing(self):
        for report in self.reports.values():
            found, base = report["recommendation"], report["settings"]["baseline"]
            after = routing.apply(base, found["changes"])
            self.assertEqual(after, report["settings"][found["policy"]])
            self.assertEqual(routing.apply(after, found["revert"]), base)
            self.assertIs(found["dry_run"], True)
            self.assertEqual(found["needs"], "operator approval")
            text = json.dumps(found)
            for task in routing.load("tapes")["release"]["classes"]:
                self.assertNotIn(task, text)
        self.assertEqual(self.policy("release"), "combined")

    def test_a_change_is_refused_when_the_settings_have_moved_on(self):
        with self.assertRaisesRegex(ValueError, "order is not dispatcher"):
            routing.apply(dict(order="unlock"), [
                {"setting": "order", "from": "dispatcher", "to": "unlock"}])


class JudgementTests(unittest.TestCase):
    def setUp(self):
        self.chosen = routing.scenario("release")

    def judged(self, **statuses):
        """Results in which only the combined policy has effects, with these statuses."""
        def effects(given):
            return {name: dict(status=given.get(name, ("same", 0))[0], low=0, mean=0,
                               high=given.get(name, ("same", 0))[1]) for name, *_ in routing.MEASURES}
        results = {}
        for arm in routing.ARMS:
            found = effects(statuses if arm == "combined" else {})
            results[arm] = dict(effects=found, flags=routing.judge(self.chosen, arm, found))
        return routing.recommend(self.chosen, results), results["combined"]["flags"]

    def test_a_clear_gain_is_needed(self):
        self.assertEqual(self.judged(release=("better", 0))[0]["policy"], "combined")
        self.assertEqual(self.judged(verified=("better", 0))[0]["policy"], "combined")
        self.assertEqual(self.judged(release=("unclear", 0))[0]["policy"], "baseline")
        self.assertEqual(self.judged(rework=("better", 0))[0]["policy"], "baseline")

    def test_every_regression_blocks_except_a_tolerated_wait(self):
        for name, *_ in routing.MEASURES[1:]:
            with self.subTest(name):
                found, flags = self.judged(release=("better", 0), **{name: ("worse", 3)})
                tolerated = name in ("longest_wait", "other_wait")
                self.assertEqual(found["policy"], "combined" if tolerated else "baseline")
                self.assertEqual([f["blocks"] for f in flags if f["kind"] == "regression"],
                                 [not tolerated])
        self.assertEqual(self.judged(release=("better", 0), longest_wait=("worse", 16))[0]["policy"],
                         "baseline")

    def test_an_unconfirmed_choice_or_thin_holdout_blocks(self):
        for status in ("unclear", "thin", "worse"):
            rows = [dict(row, holdout=status) for row in self.chosen.comparisons]
            with patch.object(self.chosen, "comparisons", rows):
                self.assertEqual(self.judged(release=("better", 0))[0]["policy"], "baseline")
        with patch.object(self.chosen, "thin", ["a class rests on 3 held-out records"]):
            self.assertEqual(self.judged(release=("better", 0))[0]["policy"], "baseline")

    def test_a_wait_that_may_exceed_the_tolerance_blocks_even_if_unclear(self):
        runs = self.runs(dict(release=100), dict(release=100))
        self.assertEqual(routing.summarize(self.chosen, runs)["recommendation"]["policy"], "combined")
        for n in (0, 1):
            runs[n] = dict(runs[n], combined=dict(runs[n]["combined"], other_wait=160))
        report = routing.summarize(self.chosen, runs)
        self.assertEqual(report["results"]["combined"]["effects"]["other_wait"]["status"], "unclear")
        self.assertEqual(report["recommendation"]["policy"], "baseline")

    def test_only_measures_that_are_worse_on_average_are_listed_as_doubtful(self):
        report = routing.summarize(self.chosen, self.runs(
            dict(escaped=1, rework=-1, clean_release=1),
            dict(escaped=-0.9, rework=0.9, clean_release=-1)))
        self.assertIn("Worse on average, but not clearly: defects landed",
                      [flag["text"] for flag in report["results"]["combined"]["flags"]])

    def test_rare_events_use_an_exact_test(self):
        def status(up, down):
            gaps = [1] * up + [-1] * down + [0] * (40 - up - down)
            return routing.paired("clean_release", True, [dict(clean_release=n) for n in gaps],
                                  [dict(clean_release=0)] * 40)["status"]
        self.assertEqual([status(0, 0), status(7, 1), status(5, 0)], ["same", "unclear", "unclear"])
        self.assertEqual([status(6, 0), status(0, 6), status(8, 1)], ["better", "worse", "better"])

    def changed(self, arm, name, base, gaps):
        """A report in which one policy differs from the baseline in one measure, by these gaps."""
        runs = [dict(run, combined=run["baseline"]) for run in self.runs({}, {}, count=len(gaps))]
        runs = [{a: dict(row, **{name: base + (gap if a == arm else 0)}) for a, row in run.items()}
                for run, gap in zip(runs, gaps)]
        report = routing.summarize(self.chosen, runs)
        found = report["results"][arm]
        return (found["effects"][name]["status"], [flag["text"] for flag in found["flags"]
                                                   if flag["kind"] == "low confidence"], report)

    def test_a_count_that_falls_often_but_rises_in_total_is_flagged(self):
        for name, title in (("starved", "starved tasks"), ("interventions", "handed to a person")):
            with self.subTest(name):
                status, flags, _ = self.changed("critical-path", name, 1, [-1] * 8 + [9] + [0] * 31)
                self.assertEqual(status, "unclear")
                self.assertIn(f"Worse on average, but not clearly: {title}", flags)
                # An equal total is no gain either. A smaller total in most runs still is.
                self.assertEqual(self.changed("critical-path", name, 1, [-1] * 8 + [8] + [0] * 31)[0],
                                 "unclear")
                self.assertEqual(self.changed("critical-path", name, 1, [-1] * 8 + [7] + [0] * 31)[0],
                                 "better")
                # Rising in most runs stays a regression, whatever the total.
                self.assertEqual(self.changed("critical-path", name, 9, [1] * 8 + [-9] + [0] * 31)[0],
                                 "worse")

    def test_a_gain_in_few_runs_is_not_clear(self):
        def release(*gaps):
            status, flags, report = self.changed("critical-path", "release", 200,
                                                 [*gaps] + [0] * (40 - len(gaps)))
            return (status, "Minutes to release: no clear change" in flags,
                    report["recommendation"]["policy"])
        unclear, better = ("unclear", True, "baseline"), ("better", False, "critical-path")
        self.assertEqual(release(*[-10] * 4), unclear)  # Exact p = 0.125.
        self.assertEqual(release(*[-10] * 5), unclear)
        self.assertEqual(release(*[-10] * 6), better)  # Exact p = 0.031.
        self.assertEqual(release(*[-10] * 7, 10), unclear)  # Exact p = 0.070.
        self.assertEqual(release(*[-100] * 4, *[1] * 15), unclear)  # Later in most runs that differ.
        self.assertEqual(self.changed("critical-path", "verified", 5, [1] * 4 + [0] * 36)[0], "unclear")
        # A loss in few runs is still a regression.
        self.assertEqual(release(*[10] * 4), ("worse", False, "baseline"))

    def test_policies_with_the_same_settings_share_their_violations(self):
        runs = [dict.fromkeys(routing.ARMS, dict(self.runs({}, {})[0]["baseline"], problems=["one"]))] * 2
        self.assertEqual(routing.summarize(self.chosen, runs)["violations"], ["one"])

    def test_paired_differences(self):
        def paired(mine, base, higher=False):
            return routing.paired("x", higher, [dict(x=n) for n in mine], [dict(x=n) for n in base])
        self.assertEqual(paired([1, 2, 3], [1, 2, 3])["status"], "same")
        self.assertEqual(paired([1, 9, 2], [2, 1, 9])["status"], "unclear")
        self.assertEqual(paired([1, 2, 3], [11, 12, 14])["status"], "better")
        self.assertEqual(paired([1, 2, 3], [11, 12, 14], higher=True)["status"], "worse")
        found = paired([3, 5], [1, 1])
        self.assertEqual((found["mean"], found["status"]), (3, "worse"))
        self.assertAlmostEqual(found["low"], 1.04)
        self.assertAlmostEqual(found["high"], 4.96)


    def runs(self, *combined, count=40):
        """Runs that release at minute 230. The combined policy alternates between these."""
        base = dict({name: 0 for name, *_ in routing.MEASURES}, needless=0, turns=0, problems=[],
                    release=230, released=1)
        return [dict(dict.fromkeys(routing.ARMS, base), combined=dict(base, **combined[n % 2]))
                for n in range(count)]

    def test_any_rule_violation_rules_a_policy_out(self):
        runs = self.runs(dict(release=150), dict(release=160))
        self.assertEqual(routing.summarize(self.chosen, runs)["recommendation"]["policy"], "combined")
        for broken in ("combined", "baseline"):
            changed = [dict(runs[0], **{broken: dict(runs[0][broken], problems=["a violation"])}),
                       *runs[1:]]
            report = routing.summarize(self.chosen, changed)
            self.assertNotEqual(report["recommendation"]["policy"], "combined")
            self.assertIn(dict(kind="rule violation", text="1 found by the audit", blocks=True),
                          report["results"][broken]["flags"])
        self.assertEqual(report["recommendation"]["changes"], [])  # The baseline was the last one.

    def test_releasing_less_often_is_a_regression_even_if_the_average_is_earlier(self):
        report = routing.summarize(self.chosen, self.runs(
            dict(release=100), dict(release=240, released=0)))
        self.assertEqual(report["results"]["combined"]["effects"]["release"]["status"], "better")
        self.assertEqual(report["results"]["combined"]["effects"]["released"]["status"], "worse")
        self.assertEqual(report["recommendation"]["policy"], "baseline")

    def test_even_one_release_fewer_blocks_a_policy(self):
        runs = self.runs(dict(release=100), dict(release=100), count=500)  # A gap of 0.002.
        self.assertEqual(routing.summarize(self.chosen, runs)["recommendation"]["policy"], "combined")
        runs[0] = dict(runs[0], combined=dict(runs[0]["combined"], release=240, released=0))
        report = routing.summarize(self.chosen, runs)
        self.assertEqual(report["results"]["combined"]["effects"]["released"]["status"], "unclear")
        self.assertEqual(report["recommendation"]["policy"], "baseline")

    def test_the_evidence_names_the_quota_and_the_records(self):
        scarce = routing.Scenario("scarce")
        differ = {name for name in scarce.evidence
                  if scarce.evidence[name] != self.chosen.evidence[name]}
        self.assertEqual(differ, {"trial"})
        stale = dict(self.chosen.evidence, holdout="another file")
        with self.assertRaisesRegex(ValueError, "changed during the run"):
            routing.job(("release", None, 1, tuple(stale.items())))


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.chosen = routing.scenario("release")

    def test_intervals_match_the_model_comparison_report(self):
        for good, known in ((0, 5), (2, 2), (6, 7), (49, 60)):
            low, high = Tally(good, known).interval
            self.assertIn(f"[{low:.1%}, {high:.1%}]", rate([True] * good + [False] * (known - good)))

    def test_the_two_samples_must_not_share_a_record(self):
        issues, reviews = self.chosen.recorded["calibration"]
        first, *_ = issues.values()
        none = dict(reviews, trials=[])
        renamed = {"other": dict(first, issue="other")}  # Its attempts still have the old names.
        case = dict(reviews["trials"][0], case=first["issue"])  # The same change, now as a review.
        for shared in (Sample({first["issue"]: first}, none), Sample(renamed, none),
                       Sample({}, dict(reviews, trials=[case])),
                       Sample({}, dict(reviews, trials=reviews["trials"][:1]))):
            with self.assertRaisesRegex(ValueError, "in both samples"):
                separate(self.chosen.samples["calibration"], shared)

    def test_the_choice_never_sees_the_held_out_sample(self):
        """Learning takes only the calibration sample, and scoring takes only the other one."""
        release, drift = self.chosen, routing.Scenario("drift")
        self.assertNotEqual(release.samples["holdout"].digest, drift.samples["holdout"].digest)
        self.assertEqual(release.settings, drift.settings)
        before = routing.play(release, "combined", 3).log
        with patch.dict(release.samples, calibration=None):
            self.assertEqual(routing.play(release, "combined", 3).log, before)

    def test_a_switch_needs_enough_records_and_a_clear_difference(self):
        def status(mine, theirs):
            sample = SimpleNamespace(first={(FEATURE, CODEX): Tally(*mine),
                                            (FEATURE, CLAUDE): Tally(*theirs)})
            return compare(sample, "build", FEATURE, CODEX, CLAUDE, 20, ())[0]
        self.assertEqual(status((19, 19), (0, 60)), "thin")
        self.assertEqual(status((20, 20), (0, 20)), "better")
        self.assertEqual(status((0, 20), (20, 20)), "worse")
        self.assertEqual(status((15, 20), (12, 20)), "unclear")

    def test_a_reviewer_must_not_catch_more_by_blocking_clean_changes(self):
        def sample(alarms):
            arms = {"new": dict(zip(("provider", "model"), CODEX)),
                    "old": dict(zip(("provider", "model"), GEMINI))}
            trials = [dict(case=f"c{n}", arm=arm, risk="high", scored=True,
                           in_play=["d"] if n < 30 else [],
                           caught=["d"] if n < 30 and arm == "new" else [], rounds=1,
                           false_positives=int(n >= 30 and arm == "new" and alarms))
                      for n in range(60) for arm in arms]
            return Sample({}, dict(arms=arms, trials=trials))
        for alarms, status in ((False, "better"), (True, "worse")):
            self.assertEqual(compare(sample(alarms), "review", "high", CODEX, GEMINI, 20,
                                     (CODEX, GEMINI))[0], status)

    def test_reviewers_are_judged_and_simulated_on_the_same_shared_cases(self):
        """Each reviewer's own extra cases would turn the comparison around."""
        arms = {who[0]: dict(provider=who[0], model=who[1]) for who in (CLAUDE, CODEX, GEMINI)}
        trials = [dict(case=f"both{n}", arm=arm, risk="high", scored=True, in_play=["d"][:n % 2],
                       caught=["d"] if n % 2 and arm != "gemini" else [], false_positives=0,
                       rounds=1)
                  for n in range(40) for arm in arms]
        trials += [dict(case=f"{arm}{n}", arm=arm, risk="high", scored=True, in_play=["d"],
                        caught=["d"] if arm == "gemini" else [], false_positives=0, rounds=1)
                   for n in range(180) for arm in ("codex", "gemini")]
        sample, rules = Sample({}, dict(arms=arms, trials=trials)), trial()
        found = compare(sample, "review", "high", CODEX, GEMINI, 20, rules.reviewers)
        self.assertEqual(found[0], "better")
        tape, classes = small("a")
        sample.first, sample.rework = _Same(Tally(0, 1)), _Same(Tally(1, 1))
        for policy, rework in (("review", 0), ("review-codex", 1)):
            world = run(tape, classes, sample, {"review high": policy}, rules=rules)
            self.assertEqual(measure(world)["rework"], rework)

    def test_a_case_with_a_defect_outside_the_key_counts_for_no_reviewer(self):
        arms = {who[0]: dict(provider=who[0], model=who[1]) for who in (CODEX, GEMINI)}

        def check(arm=None, **changes):
            """20 defective cases that only Codex holds, and 20 controls that both pass."""
            trials = [dict(case=f"c{n}", arm=one, risk="high", scored=True, in_play=["d"][:n % 2],
                           caught=["d"] if n % 2 and one == "codex" else [], false_positives=0,
                           extra=0, rounds=1) for n in range(40) for one in arms]
            for row in trials:
                if (row["case"], row["arm"]) == ("c0", arm):
                    row.update(changes)
            sample, both = Sample({}, dict(arms=arms, trials=trials)), (CODEX, GEMINI)
            return ([sample.reviewed("high", who, both)[1] for who in both],
                    compare(sample, "review", "high", CODEX, GEMINI, 20, both)[0],
                    sample.skipped["defect outside the key"])
        self.assertEqual(check(), ([Tally(20, 20)] * 2, "better", 0))
        for arm in arms:
            self.assertEqual(check(arm, extra=1), ([Tally(19, 19)] * 2, "thin", 2))
            # A review that does not count itself can still show that the change was not clean.
            self.assertEqual(check(arm, extra=1, scored=False)[1:], ("thin", 1))
        # The other reviewer's record is left out too, not just paired with nothing.
        rows = [dict(case="c", arm=arm, risk="high", scored=arm == "codex", in_play=[], caught=[],
                     false_positives=0, extra=int(arm == "gemini"), rounds=1) for arm in arms]
        self.assertEqual(Sample({}, dict(arms=arms, trials=rows)).reviewed("high", CODEX, [CODEX]),
                         (Tally(), Tally()))

    def test_one_caught_defect_of_two_holds_the_change(self):
        arms = {"one": dict(zip(("provider", "model"), CODEX))}
        for caught, held in (([], 0), (["d1"], 1), (["d1", "d2"], 1), (["elsewhere"], 0)):
            row = dict(case="c", arm="one", risk="high", scored=True, in_play=["d1", "d2"],
                       caught=caught, false_positives=0, rounds=1)
            sample = Sample({}, dict(arms=arms, trials=[row]))
            self.assertEqual(sample.reviewed("high", CODEX, [CODEX])[0], Tally(held, 1))

    def test_records_that_cannot_be_put_down_to_one_model_are_left_out(self):
        issues, reviews = self.chosen.recorded["calibration"]
        row = next(iter(issues.values()))
        attempt = row["attempts"][0]
        rows = {
            "mixed": dict(row, attempts=[attempt, dict(attempt, attempt="x", provider="codex")]),
            "rescued": dict(row, attempts=[attempt, dict(attempt, attempt="y", role="rescue")]),
            "unknown": dict(row, first_check_passed=None),
            "kept": dict(row, first_check_passed=False, verified=True, attempts=[
                dict(attempt, attempt=f"k{n}") for n in range(3)]),
        }
        sample = Sample(rows, dict(reviews, trials=[
            dict(reviews["trials"][0], scored=False), dict(reviews["trials"][1], rounds=2),
            reviews["trials"][2]]))
        self.assertEqual(sum(t.known for t in sample.first.values()), 1)
        self.assertEqual(list(sample.rework.values()), [Tally(0, 1)])  # It took two reworks.
        self.assertEqual(dict(sample.skipped),
                         {"no single author": 2, "unknown outcome": 1, "review not scored": 1,
                          "several review rounds": 1})

    def test_a_passing_check_alone_does_not_make_a_first_revision_clean(self):
        row = next(iter(self.chosen.recorded["calibration"][0].values()))
        built = [dict(row["attempts"][0], attempt=f"n{n}") for n in range(2)]
        for passed, verified, attempts, clean in (
                (True, True, 1, 1), (True, False, 1, 0), (True, True, 2, 0), (False, True, 1, 0)):
            issue = dict(row, first_check_passed=passed, verified=verified, attempts=built[:attempts])
            sample = Sample({"one": issue}, dict(arms={}, trials=[]))
            self.assertEqual(list(sample.first.values()), [Tally(clean, 1)])

    def test_many_retries_of_one_issue_are_one_observation(self):
        row = next(iter(self.chosen.recorded["calibration"][0].values()))
        for retries, fixed in ((1, 1), (21, 0)):
            built = [dict(row["attempts"][0], attempt=f"n{n}") for n in range(retries + 1)]
            issue = dict(row, first_check_passed=False, verified=True, attempts=built)
            sample = Sample({"one": issue}, dict(arms={}, trials=[]))
            self.assertEqual(list(sample.rework.values()), [Tally(fixed, 1)])

    def test_another_model_version_is_not_evidence(self):
        issues, reviews = copy.deepcopy(self.chosen.recorded["calibration"])
        for row in issues.values():
            for attempt in row["attempts"]:
                attempt["model_version"] = attempt["model_version"].replace("codex-example", "codex-old")
        settings, found = learn(self.chosen.trial, self.chosen.groups, Sample(issues, reviews))
        self.assertEqual(settings[f"build {FEATURE}"], "implement")
        self.assertEqual({r["calibration"] for r in found if r["stage"] == "build"}, {"thin"})

    def test_the_merged_model_and_review_reports_can_be_read(self):
        """The committed #49 snapshot, and the trials in #47's report on its own fixtures."""
        study, log = review_quality.load(review_quality.HERE / "fixtures")
        report = review_quality.evaluate(study, log)
        arms = {arm: {name: study.people[who][name] for name in ("provider", "model")}
                for arm, who in report["arms"].items()}
        reviews = Counter((e["issue"], e["arm"]) for e in log if e["kind"] == "review")
        trials = [dict(row, rounds=reviews[row["case"], row["arm"]]) for row in report["trials"]]
        sample = Sample(read_issues(ISSUES), dict(arms=arms, trials=trials))
        both = (CODEX, GEMINI)
        self.assertEqual(sample.reviewed("high", CODEX, both), (Tally(2, 2), Tally()))
        self.assertEqual(sample.reviewed("low", GEMINI, both), (Tally(0, 1), Tally(0, 1)))
        self.assertEqual(sample.skipped["review not scored"], 4)
        settings, _ = learn(self.chosen.trial, self.chosen.groups, sample)
        self.assertEqual(settings["review high"], "review")  # Too few cases.

    def test_saved_records_give_the_same_report(self):
        with tempfile.TemporaryDirectory() as folder:
            routing.main(["--scenario", "release", "--export", f"{folder}/records"])
            loaded = routing.Scenario("release", f"{folder}/records")
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                routing.main(["--scenario", "release", "--export", f"{folder}/records"])
        for label, sample in loaded.samples.items():
            self.assertEqual(sample.digest, self.chosen.samples[label].digest)
        self.assertEqual(loaded.comparisons, self.chosen.comparisons)

    def test_imported_records_are_not_described_as_the_scenarios_own(self):
        with tempfile.TemporaryDirectory() as folder:
            routing.main(["--scenario", "release", "--export", f"{folder}/records"])
            text = routing.render(routing.evaluate(["thin"], f"{folder}/records", seeds=2))
        self.assertIn("calibration: 480 imported issues", text)
        for claim in ("only 8 calibration", "nvented records", "invented issues"):
            self.assertNotIn(claim, text)

    def test_unusable_records_are_refused(self):
        issues, reviews = self.chosen.recorded["holdout"]
        good = reviews["trials"][0]
        for bad in (dict(good, caught="planted"), dict(good, scored="yes"),
                    dict(good, false_positives=None), dict(good, false_positives=-1),
                    dict(good, extra=None), dict(good, extra=-1),
                    {k: v for k, v in good.items() if k != "risk"},
                    dict(good, arm="nobody")):
            with tempfile.TemporaryDirectory() as folder, self.subTest(bad):
                save(f"{folder}/holdout", issues, dict(reviews, trials=[bad]))
                with self.assertRaises(ValueError):
                    routing.read(f"{folder}/holdout")

    def test_scoring_needs_an_outcome_for_every_route_it_might_use(self):
        chosen = self.chosen
        issues, reviews = chosen.recorded["holdout"]

        def check(kept):
            return check_scenario(chosen.trial, chosen.tape, chosen.classes, chosen.milestone,
                                  Sample(dict(kept), reviews))
        self.assertEqual(check(issues.items()), [])
        with self.assertRaisesRegex(ValueError, "no held-out outcome for feature"):
            check((name, row) for name, row in issues.items() if row["task_type"] != "feature")
        few = check((name, row) for n, (name, row) in enumerate(issues.items()) if n % 60 < 10)
        self.assertIn(f"{FEATURE} by codex-example rests on 10 held-out records", few)


class PolicyTests(unittest.TestCase):
    def test_the_baseline_is_the_existing_scheduler(self):
        """The same decisions, on this experiment's tape and on the capacity replay's tapes."""
        chosen = routing.scenario("release")
        world = routing.play(chosen, "baseline", 1)
        existing, compared = Existing(chosen.trial.rules), 0
        for tick in world.ticks:
            wanted = []

            def start(work, route):
                """Replay the provider's answers in order."""
                asked = [e for e in world.log if e["minute"] == tick["minute"]
                         and e["event"] in ("start", "provider_refused")]
                answer = asked[len(wanted)]
                wanted.append(route)
                self.assertEqual((answer["key"], answer["route"]), (work["key"], route))
                return answer["event"] == "start"
            self.assertEqual(existing.decide(tick["input"], start), tick["actual"])
            compared += len(tick["actual"][1])
        self.assertGreater(compared, 500)
        rules = capacity_tape("rules")
        settings = trial(lambda row: row.update(
            {name: rules[name] for name in ("pools", "route_pool", "repos", "global_cap",
                                            "load_percent", "review_turns")}))
        for name in ("control", "saturation", "reset", "stale", "burst"):
            defaults = settings.defaults([("build", FEATURE), ("review", "high")])

            class Labeled(Policy):
                def policy(self, work):
                    return super().policy(dict(work, **{"class": FEATURE}))
            with self.subTest(name):
                logs = [World(settings.rules, capacity_tape(name), scheduler).run().log for scheduler in (
                    Existing(settings.rules), Labeled(settings, defaults, {}))]
                self.assertEqual(*logs)

    def test_critical_path_order_never_changes_which_repository_goes_next(self):
        chosen = routing.scenario("release")
        different = 0
        for seed in range(1, 11):
            world = routing.play(chosen, "combined", seed)
            usual = Existing(chosen.trial.rules)
            for tick in world.ticks:
                record = json.loads(tick["input"])
                mine, theirs = ([(w["repo"], w["key"]) for w, _ in scheduler._ready(record)[0]]
                                for scheduler in (world.scheduler, usual))
                self.assertEqual([repo for repo, _ in mine], [repo for repo, _ in theirs])
                different += mine != theirs
        self.assertGreater(different, 0)

    def test_work_that_unblocks_more_goes_first_only_among_equals(self):
        tape, classes = small("a", "b", "c", "base", "next", requires={"next": ["base"]})
        for seed in range(1, 6):
            world = run(tape, classes, outcomes(), dict(order="unlock"), seed=seed)
            starts = [world.varied.original[item_of(e["key"])] for e in events(world, "start")]
            self.assertEqual(starts[0], "orchard/base")
        tape["tasks"][0]["priority"] = 0
        world = run(tape, classes, outcomes(), dict(order="unlock"))
        starts = [world.varied.original[item_of(e["key"])] for e in events(world, "start")]
        self.assertEqual(starts[:2], ["orchard/a", "orchard/base"])

    def test_a_chosen_reviewer_from_the_authors_provider_gives_way(self):
        tape, classes = small("a")
        chosen = {f"build {FEATURE}": "implement-codex", "review high": "review-codex"}
        world = run(tape, classes, outcomes(), chosen)
        self.assertEqual([e["route"] for e in events(world, "start")], ["codex-plan", "gemini-plan"])
        world = run(tape, classes, outcomes(), {"review high": "review-codex"})
        self.assertEqual([e["route"] for e in events(world, "start")], ["claude-plan", "codex-plan"])
        self.assertEqual(audit(world, world.settings), [])

    def test_no_provider_that_wrote_any_revision_may_review(self):
        """Claude's allowance ends after the first build, so Codex does the rework."""
        def tight(row):
            row["pools"]["claude"]["limits"]["5h"] = 2
        tape, classes = small("a")
        world = run(tape, classes, outcomes(first=(0, 1)), {"review high": "review-codex"},
                    rules=trial(tight))
        self.assertEqual([e["route"] for e in events(world, "start")],
                         ["claude-plan", "codex-plan", "codex-plan", "gemini-plan"])
        self.assertEqual(audit(world, world.settings), [])

    def test_a_choice_outside_the_operators_list_is_refused(self):
        settings = trial(lambda row: row["choices"].update(build=["implement"]))
        base = settings.defaults([("build", FEATURE)])
        for change in ({f"build {FEATURE}": "implement-codex"}, {f"build {FEATURE}": "review"},
                       dict(order="random")):
            with self.assertRaises(ValueError):
                Policy(settings, dict(base, **change), {})
        found = learn(settings, [("build", FEATURE)], routing.scenario("release").samples["calibration"])
        self.assertEqual(found, ({f"build {FEATURE}": "implement"}, []))

    def test_unsafe_trial_settings_are_refused(self):
        edits = (
            lambda row: row["families"].update({"codex-example": "claude"}),
            lambda row: row["families"].pop("gemini-example"),
            lambda row: row["choices"].update(build=[]),
            lambda row: row["choices"].update(build=["implement", "unknown"]),
            lambda row: row["choices"].update(review=["review-claude", "review"]),
            lambda row: row["operator"]["policies"]["implement-codex"].update(
                primary="claude-api", alternatives=[]),
            lambda row: row["operator"].update(allow_paid_overages=True),
            lambda row: row.update(review_limit=0),
            lambda row: row["tolerated_minutes"].update(escaped=1),
        )
        for number, edit in enumerate(edits):
            with self.subTest(number), self.assertRaises(ValueError):
                trial(edit)


class SimulationTests(unittest.TestCase):
    def test_variations_are_the_same_for_every_policy_and_hold_the_mix(self):
        chosen = routing.scenario("release")
        for seed in (1, 2):
            worlds = [routing.play(chosen, arm, seed) for arm in routing.ARMS]
            for world in worlds:
                self.assertEqual(world.tape, worlds[0].tape)
                self.assertIs(world.rules, worlds[0].rules)
                self.assertEqual(Counter(world.varied.classes.values()), Counter(chosen.classes.values()))
        names = [vary(chosen.tape, chosen.classes, chosen.milestone, seed).milestone for seed in range(20)]
        self.assertGreater(len(set(names)), 5)  # Names, which break ties, are shuffled.

    def test_a_caught_defect_is_reworked_and_a_missed_one_lands(self):
        tape, classes = small("a")
        world = run(tape, classes, outcomes(first=(0, 1)))
        self.assertEqual([(e["event"], e["key"].partition("#")[2]) for e in world.log if e["event"] in (
            "start", "rework", "accepted")], [("start", "1"), ("start", "review-1"), ("rework", ""),
                                              ("start", "2"), ("start", "review-2"), ("accepted", "")])
        self.assertEqual([e["turns"] for e in events(world, "start")], [2, 1, 1, 1])
        self.assertEqual(measure(world)["verified"], 60 / 240)
        world = run(tape, classes, outcomes(first=(0, 1), held=(0, 1)))
        found = measure(world)
        self.assertEqual((found["verified"], found["escaped"], found["rework"]), (0, 1, 0))
        self.assertEqual((found["released"], found["clean_release"]), (True, 0))

    def test_false_alarms_cost_rework_and_then_a_person(self):
        tape, classes = small("a")
        world = run(tape, classes, outcomes(passed=(0, 1)))
        found = measure(world)
        self.assertEqual((found["rework"], found["needless"], found["interventions"]), (2, 2, 1))
        handed, done = events(world, "handed_over")[0], events(world, "accepted")[0]
        self.assertEqual(done["minute"] - handed["minute"], 45)
        self.assertEqual((done["clean"], done["person"]), (True, True))

    def test_waits_start_when_a_task_could_first_start(self):
        tape, classes = small("a", "b", "c", "d", "e", requires={"e": ["a"]})
        world = run(tape, classes, outcomes(), milestone="orchard/e")
        accepted = {e["key"]: e["minute"] for e in events(world, "accepted")}
        found = measure(world)
        self.assertEqual(found["release"], accepted[world.varied.milestone])
        self.assertLess(found["longest_wait"], 25)
        self.assertEqual(found["other_wait"], 0)

    def test_unfinished_work_counts_at_its_age(self):
        tape, classes = small("a", "b", "c", "d", requires={"d": ["a"]}, end=5)
        found = measure(run(tape, classes, outcomes(), milestone="orchard/d"))
        self.assertEqual((found["release"], found["released"], found["clean_release"]), (5, False, 0))
        tape, classes = small("a", "b", "c", "d", end=100)
        for task in tape["tasks"]:
            task["work"] = 200
        found = measure(run(tape, classes, outcomes()))
        self.assertEqual((found["longest_wait"], found["starved"]), (100, 1))

    def test_quality_draws_follow_the_held_out_rates(self):
        tape, classes = small("a", end=1)
        worlds = [run(tape, classes, outcomes(), seed=seed) for seed in range(1, 41)]
        for good in (0, 3, 5, 6):
            hits = [world.happens(Tally(good, 6), "orchard/00-a", "build", number)
                    for world in worlds for number in range(100)]
            self.assertAlmostEqual(sum(hits) / len(hits), good / 6, delta=0.03)


class AuditTests(unittest.TestCase):
    def world(self):
        chosen = routing.scenario("release")
        world = routing.play(chosen, "combined", 2)
        world.settings = chosen.settings["combined"]
        self.assertEqual(audit(world, world.settings), [])
        return world

    def starts(self, world, stage):
        return [event for event in world.log if event["event"] == "start" and event["stage"] == stage]

    def found(self, world):
        return " / ".join(audit(world, world.settings))

    def test_a_metered_or_unlisted_route_is_found(self):
        world = self.world()
        self.starts(world, "build")[0]["route"] = "claude-api"
        self.assertRegex(self.found(world), "unauthorized route claude-api.*metered route")

    def test_a_review_by_an_author_is_found(self):
        world = self.world()
        review = self.starts(world, "review")[0]
        build = next(e for e in self.starts(world, "build")
                     if item_of(e["key"]) == item_of(review["key"]))
        review["route"] = build["route"]
        self.assertIn("review by an author's model family", self.found(world))

    def test_a_double_claim_and_an_early_start_are_found(self):
        world = self.world()
        first = self.starts(world, "build")[0]
        world.log.insert(world.log.index(first), dict(first))
        self.assertIn("double claim", self.found(world))
        world = self.world()
        waiting = next(i for i, task in world.tasks.items() if task["requires"])
        world.log = [e for e in world.log if not (
            e["event"] == "accepted" and e["key"].split("/")[1] in world.tasks[waiting]["requires"])]
        self.assertIn("started before a prerequisite", self.found(world))

    def test_spending_beyond_the_allowance_or_slots_is_found(self):
        world = self.world()
        self.starts(world, "build")[0]["turns"] = 500
        self.assertIn("over the 5h allowance", self.found(world))
        world = self.world()
        world.log = [e for e in world.log if e["event"] != "accepted"]
        self.assertIn("over the repository's slots", self.found(world))

    def play(self, world_type, policy_type, rules, tape=(), rates=(), **changes):
        """One task under these classes, with the settings the audit should hold it to."""
        tape, classes = small("a", **dict(tape))
        varied = vary(tape, classes, "orchard/a", 1)
        settings = rules.defaults([("build", FEATURE), ("review", "high")])
        world = world_type(rules, varied, policy_type(rules, settings, varied.planned),
                           outcomes(**dict(rates)), 1).run()
        world.settings = dict(settings, **changes)
        return world

    def test_a_scheduler_that_ignores_the_operators_choices_is_found(self):
        """It gives the same wrong policy to anyone who asks, so the audit must not ask it."""
        class Faulty(Policy):
            def policy(self, work):
                return "implement-codex" if work["stage"] == "build" else "review"
        rules = trial(lambda row: row["choices"].update(build=["implement"]))
        for changes in ({}, {f"build {FEATURE}": "implement-codex"}):
            world = self.play(Factory, Faulty, rules, **changes)
            self.assertIn("unauthorized route codex-plan", self.found(world))

    def test_an_invented_refusal_does_not_excuse_a_fallback(self):
        class Unwilling(Factory):
            def start(self, work, route):
                if route == "claude-plan":
                    self.note("provider_refused", work["key"], route=route, turns=work["turns"])
                    return False
                return super().start(work, route)
        self.assertRegex(self.found(self.play(Unwilling, Policy, trial())),
                         "refusal without a shortage.*unauthorized route codex-plan")

    def test_a_relabeled_build_does_not_hide_its_author(self):
        world = run(*small("a"), outcomes(), {
            f"build {FEATURE}": "implement-codex", "review high": "review-codex"})
        self.assertEqual(audit(world, world.settings), [])
        build, review = events(world, "start")
        build["stage"], review["route"] = "review", "codex-plan"
        found = self.found(world)
        for text in ("recorded as the wrong stage or repository", "review by an author's model family",
                     "not started as decided"):
            self.assertIn(text, found)

    def test_an_invented_quota_report_is_found(self):
        class Misread(Factory):
            def observe(self):
                super().observe()
                for window in self.reports["claude"]["windows"].values():
                    window["remaining"] = 0
        world = self.play(Misread, Policy, trial())
        self.assertEqual(events(world, "start")[0]["route"], "codex-plan")
        self.assertIn("the 5h report does not match the log", self.found(world))

    def test_a_missing_report_or_altered_overage_setting_is_found(self):
        class Lost(Factory):
            def observe(self):
                super().observe()
                del self.reports["claude"]

        class Hopeful(Factory):
            def record(self):
                return super().record().replace('"claude-plan": false', '"claude-plan": true')
        world = self.play(Lost, Policy, trial())
        self.assertEqual(events(world, "start")[0]["route"], "codex-plan")
        self.assertIn("does not match the tape's report times", self.found(world))
        off = dict(routing.load("tapes")["flat"]["tape"]["overages_off"], **{"claude-plan": False})
        world = self.play(Hopeful, Policy, trial(), tape=dict(overages_off=off))
        self.assertEqual(events(world, "start")[0]["route"], "claude-plan")
        self.assertIn("does not match the tape's overage settings", self.found(world))

    def test_outside_use_must_follow_the_tape(self):
        demand = dict(outside={"claude": [[3, 4], [5, 100]]})
        world = self.play(Factory, Policy, trial(), tape=demand)
        self.assertEqual([e["turns"] for e in events(world, "outside_use")], [4, 54])
        self.assertEqual(audit(world, world.settings), [])
        events(world, "outside_use")[0]["turns"] = 9
        self.assertIn("outside use does not match the tape", self.found(world))
        world.log = [e for e in world.log if e["event"] != "outside_use"]
        self.assertIn("outside use on claude is missing", self.found(world))

    def test_the_last_minute_is_audited_too(self):
        world = self.play(Factory, Policy, trial(), tape=dict(end=14))
        self.assertEqual(events(world, "accepted")[0]["minute"], 14)
        self.assertEqual(audit(world, world.settings), [])
        world.log.remove(events(world, "finish")[-1])
        self.assertIn("accepted does not follow from its reviews", self.found(world))

    def test_a_rejected_review_cannot_support_a_later_acceptance(self):
        world = run(*small("a", end=16), outcomes(first=(0, 1)))
        self.assertEqual(audit(world, world.settings), [])
        rework = events(world, "rework")[0]
        early = dict(rework, event="accepted", clean=True, person=False)
        for position in (world.log.index(rework) + 1, len(world.log)):
            log = [*world.log[:position], early, *world.log[position:]]
            with patch.object(world, "log", log):
                self.assertIn("accepted does not follow from its reviews", self.found(world))

    def test_a_report_without_one_window_is_found(self):
        class Partial(Factory):
            def observe(self):
                super().observe()
                del self.reports["claude"]["windows"]["5h"]
        self.assertIn("does not match the pools", self.found(self.play(Partial, Policy, trial())))

    def test_every_offer_needs_one_decision(self):
        world = self.world()
        decided = world.ticks[0]["actual"][1]
        waiting = next(d for d in decided if d.route is None)
        started = next(d for d in decided if d.route)
        decided.append(started)
        self.assertIn(f"{started.key}: offered 1, decided 2", self.found(world))
        decided[:] = [d for d in decided[:-1] if d is not waiting]
        self.assertIn(f"{waiting.key}: offered 1, decided 0", self.found(world))

    def test_events_outside_the_tape_or_a_skipped_rework_are_found(self):
        text = "a second run from the same inputs gives another log"
        world = self.play(Factory, Policy, trial(), tape=dict(end=5))
        self.assertEqual(audit(world, world.settings), [])
        world.log.append(dict(minute=6, event="accepted", key=world.varied.milestone, clean=True,
                              person=False))
        self.assertEqual(self.found(world), text)

        class Forgetful(Factory):
            def reviewed(self, item, who):
                super().reviewed(item, who)
                self.followups = [self.work(item, "review") if w["kind"] == "recovery" else w
                                  for w in self.followups]
        world = self.play(Forgetful, Policy, trial(), rates=dict(first=(0, 1)))
        self.assertEqual(len(events(world, "handed_over")), 1)
        self.assertIn(text, self.found(world))

    def test_an_undercharged_or_missing_start_is_found(self):
        for turns in (1, 0, -2):
            class Cheap(Policy):
                def _place(self, work, record, start):
                    return super()._place(dict(work, turns=turns), record, start)
            self.assertIn("charged the wrong number of turns",
                          self.found(self.play(Factory, Cheap, trial())))
        world = self.world()
        world.log.remove(self.starts(world, "build")[0])
        self.assertIn("decided but not started once", self.found(world))
        world = self.world()
        world.ticks[0]["actual"][1].clear()
        self.assertIn("not started as decided", self.found(world))

    def test_a_change_accepted_without_a_review_is_found(self):
        world = self.world()
        done = events(world, "accepted")[0]["key"]
        world.log = [e for e in world.log if not (
            e["event"] == "finish" and e["stage"] == "review" and item_of(e["key"]) == done)]
        self.assertIn(f"{done}: accepted does not follow from its reviews", self.found(world))

    def test_an_altered_outcome_is_found(self):
        """Every event that the measures count must follow from the reviews before it."""
        for kind in ("accepted", "rework", "handed_over"):
            world = next(world for world in (run(*small("a", "b"), outcomes(
                first=(1, 2), held=(1, 2), passed=(1, 2)), seed=seed) for seed in range(1, 99))
                if events(world, kind))
            self.assertEqual(audit(world, world.settings), [])
            event = events(world, kind)[0]
            place = world.log.index(event)
            changed = [[*world.log[:place], *new, *world.log[place + 1:]] for new in (
                [], [event, event], *([dict(event, **{name: not event[name]})]
                                      for name in ("clean", "person", "needless") if name in event))]
            for number, log in enumerate(changed):
                with self.subTest(kind=kind, number=number), patch.object(world, "log", log):
                    self.assertRegex(self.found(world), f"{kind} (is missing|does not follow)")

    def test_a_route_changed_in_the_log_is_found(self):
        world = self.world()
        start = self.starts(world, "build")[0]
        start["route"] = "claude-plan" if start["route"] == "codex-plan" else "codex-plan"
        self.assertIn("unauthorized route", self.found(world))


class CommandTests(unittest.TestCase):
    def test_a_run_opens_no_connection_and_starts_no_program(self):
        blocked = AssertionError("not offline")
        with patch("socket.socket", side_effect=blocked), \
                patch("subprocess.Popen", side_effect=blocked), \
                patch("os.system", side_effect=blocked), patch.dict("os.environ", clear=True):
            routing.scenario.cache_clear()
            evidence = tuple(routing.scenario("release").evidence.items())
            runs = routing.job(("release", None, 1, evidence))
        self.assertEqual({arm: run["problems"] for arm, run in runs.items()},
                         {arm: [] for arm in routing.ARMS})

    def test_bad_arguments_exit_2_without_a_report(self):
        for arguments in (["--export", "x"], ["--records", "does-not-exist"]):
            with self.subTest(arguments), redirect_stdout(io.StringIO()) as out, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
                routing.main(arguments)
            self.assertEqual((stopped.exception.code, out.getvalue()), (2, ""))

    def test_an_import_whose_ids_are_not_text_exits_2_without_a_report(self):
        row = dict(arm="codex", risk="high", scored=True, rounds=1, in_play=[], caught=[],
                   false_positives=0)
        for label, bad in (("holdout", dict(row, case=123)),  # The other sample has "123".
                           ("calibration", dict(row, case=None)),
                           ("holdout", dict(row, case="new", in_play=[True], caught=[1])),
                           ("holdout", dict(row, case="new", in_play=["1"], caught=[1])),
                           ("calibration", dict(row, case="new", in_play=[1], caught=["1"]))):
            with self.subTest(bad), tempfile.TemporaryDirectory() as folder:
                records = Path(folder) / "records"
                routing.main(["--scenario", "release", "--export", str(records)])
                for sample, added in (("calibration", dict(row, case="123")), (label, bad)):
                    path = records / sample / "reviews.json"
                    reviews = json.loads(path.read_text(encoding="utf-8"))
                    reviews["trials"].append(added)
                    path.write_text(json.dumps(reviews), encoding="utf-8")
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err, \
                        self.assertRaises(SystemExit) as stopped:
                    routing.main(["--scenario", "release", "--records", str(records)])
                self.assertEqual((stopped.exception.code, out.getvalue()), (2, ""))
                self.assertIn("unusable review trial", err.getvalue())


if __name__ == "__main__":
    unittest.main()
