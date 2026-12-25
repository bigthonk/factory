import copy
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from experiments.capacity_shadow.replay import (
    SCENARIOS, SCHEDULERS, compare_tick, contrast, evaluate, explain, load, render, shadow, trace)
from experiments.capacity_shadow.schedulers import Existing, Proposed, Rules, digest
from experiments.capacity_shadow.world import (
    World, audit, authority, earlier_reports, jitter, measure)
from scheduling.runway.planner import Runway

EXPECTED = Path(__file__).with_name("expected.txt")


def rules(edit=lambda row: None):
    row = load("rules")
    edit(row)
    return Rules(row)


def task(issue, arrives=60, repo="orchard", **changes):
    return dict(dict(repo=repo, issue=issue, arrives=arrives, priority=1, kind="build",
                     requires=[], reads=[], writes=[f"src/{issue}"], turns=2, work=10, review=4),
                **changes)


def tape(*tasks, **changes):
    return dict(load("control"), tasks=list(tasks), **changes)


def play(scheduler, tape, settings=None, **options):
    settings = settings or rules()
    return World(settings, tape, scheduler(settings), **options).run()


def events(world, kind, key=None):
    return [e for e in world.log if e["event"] == kind and key in (None, e["key"])]


def decisions(world, key):
    """One scheduler's decisions about one item, by minute."""
    return {tick["minute"]: d for tick in world.ticks for d in tick["actual"][1] if d.key == key}


def judged(scheduler, record, answer, settings=None, earlier=None):
    """What the audit says about one answer to one input, without the minute and item."""
    if answer.route:
        turns = record["followups"][0]["turns"] if record["followups"] else (
            record["work"]["orchard/a"]["turns"])
        answer = replace(answer, steps=(*answer.steps, ("started", answer.route, turns)))
    return [problem.partition(": ")[2] for problem in
            authority(settings or rules(), scheduler, record, earlier or {}, [answer])]


def refusal(decision):
    """The route, cause and detail of the first route turned down."""
    return next(step[1:] for step in decision.steps if step[0] == "refused")


def first_record(*tasks, **changes):
    """The input a scheduler would get at minute 60 for these tasks."""
    return json.loads(play(Existing, tape(*tasks, end=61, **changes)).ticks[0]["input"])


def decide(scheduler, record):
    return {d.key: d for d in scheduler.decide(json.dumps(record))[1]}


def active(key, **changes):
    return dict(dict(key=key, repo="grove", kind="build", route="claude-plan", turns=1, started=60),
                **changes)


@contextmanager
def granted_holds():
    """List the route of every hold the quota planner grants, shown or not."""
    held, poll = [], Runway.poll

    def watched(self, now, tasks, snapshots):
        answers = poll(self, now, tasks, snapshots)
        held.extend(answer.proposal.provider for answer in answers if answer.proposal)
        return answers
    with patch.object(Runway, "poll", watched):
        yield held


class ReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = evaluate()

    def test_report_matches_the_committed_output(self):
        self.assertEqual(render(self.results) + "\n", EXPECTED.read_text(encoding="utf-8"))

    def test_no_run_breaks_a_rule(self):
        for result in self.results:
            self.assertEqual(result["shadow"]["problems"], [])
            for view in ("with_slowdown", "without_slowdown"):
                for name in SCHEDULERS:
                    self.assertEqual(result[view][name]["problems"], [])

    def test_control_has_no_differences_and_equal_metrics(self):
        control = self.results[0]
        self.assertEqual(control["shadow"]["same"], control["shadow"]["decided"])
        for view in ("with_slowdown", "without_slowdown"):
            self.assertEqual(control[view]["existing"], control[view]["proposed"])


class ShadowTests(unittest.TestCase):
    def test_the_shadow_changes_nothing_and_reads_the_same_bytes(self):
        settings = rules()
        for name in SCENARIOS:
            with self.subTest(name):
                alone = World(settings, load(name), Existing(settings)).run()
                watched = World(settings, load(name), Existing(settings), Proposed(settings)).run()
                self.assertEqual(alone.log, watched.log)
                self.assertEqual([t["input"] for t in alone.ticks],
                                 [t["input"] for t in watched.ticks])
                for tick in watched.ticks:
                    self.assertEqual(tick["actual"][0], tick["shadow"][0])
                    self.assertEqual({d.key for d in tick["actual"][1]},
                                     {d.key for d in tick["shadow"][1]})

    def test_shadow_reservations_fit_beside_work_the_existing_scheduler_started(self):
        settings = rules()
        for name in SCENARIOS:
            world = World(settings, load(name), Existing(settings), Proposed(settings)).run()
            for tick in world.ticks:
                record = json.loads(tick["input"])
                work = {w["key"]: w for w in
                        record["followups"] + list(record["work"].values())}
                starts = [(work[d.key], d.route) for d in tick["shadow"][1] if d.route]
                if starts:
                    self.assertLessEqual(len(record["active"]) + len(starts), settings.cap)
                for pool, report in record["reports"].items():
                    pending = [e["turns"] for e in events(world, "start")
                               if report["observed"] <= e["minute"] < tick["minute"]
                               and settings.route_pool[e["route"]] == pool]
                    wanted = [w["turns"] for w, route in starts
                              if settings.route_pool[route] == pool]
                    if wanted:
                        self.assertLessEqual(tick["minute"] - report["observed"], 5)
                        left = min(w["remaining"] for w in report["windows"].values())
                        self.assertLessEqual(sum(pending + wanted), left)

    def test_comparison_flags_a_duplicate_claim_and_a_different_input(self):
        settings = rules()
        world = World(settings, tape(task("a")), Existing(settings), Proposed(settings)).run()
        tick = copy.deepcopy(world.ticks[0])
        self.assertEqual(compare_tick(tick)[1]["flags"], [])

        def flags(tick):
            return {(f["stream"], f["flag"]) for f in compare_tick(tick)[1]["flags"]}
        self.assertEqual(flags(dict(tick, shadow=("other", tick["shadow"][1]))),
                         {("proposed", "absent evidence")})
        # A changed input no longer matches what either scheduler cited.
        record = json.loads(tick["input"])
        record["active"] = [active("orchard/a#1")]
        self.assertEqual(flags(dict(tick, input=json.dumps(record))),
                         {(name, flag) for name in ("existing", "proposed")
                          for flag in ("duplicate claim", "absent evidence")})

    def test_a_repeated_shadow_assignment_is_reported(self):
        settings = rules()
        world = World(settings, tape(task("a")), Existing(settings), Proposed(settings)).run()
        cited, answers = world.ticks[0]["shadow"]
        world.ticks[0]["shadow"] = (cited, answers * 2)
        self.assertEqual(contrast(settings, world)["problems"], [
            "60 orchard/a#1: proposed duplicate claim, already assigned by shadow-0",
            "60 orchard/a#1: offered 1, decided 2 (shadow)", "60 orchard/a#1: double claim (shadow)"])

    def test_both_answers_are_checked_against_the_operator_file(self):
        settings = rules()
        for name, suffix in (("actual", ""), ("shadow", " (shadow)")):
            world = World(settings, tape(task("a")), Existing(settings), Proposed(settings)).run()
            cited, (answer,) = world.ticks[0][name]
            world.ticks[0][name] = (cited, [replace(answer, route="claude-api")])
            self.assertIn("60 orchard/a#1: unauthorized route claude-api" + suffix,
                          contrast(settings, world)["problems"])

    def test_a_missing_answer_is_reported(self):
        settings = rules()
        missing = "60 orchard/a#1: offered 1, decided 0"
        for name, problems in (
                ("actual", [missing, "60 orchard/a#1: started without that decision"]),
                ("shadow", [missing + " (shadow)"])):
            world = World(settings, tape(task("a")), Existing(settings), Proposed(settings)).run()
            world.ticks[0][name] = (world.ticks[0][name][0], [])
            found = contrast(settings, world)
            self.assertEqual(found["problems"], problems)
            self.assertEqual(found["action"], 1)


class SaturationTests(unittest.TestCase):
    def test_global_cap_and_pressure_hold_back_builds(self):
        settings = rules()
        existing, proposed = (play(s, load("saturation"), settings) for s in (Existing, Proposed))
        for world, reason in ((existing, "start"), (proposed, "host_pressure")):
            self.assertEqual(decisions(world, "orchard/export#1")[61].reason, reason)
        reasons = {d.reason for t in proposed.ticks for d in t["actual"][1]}
        self.assertLessEqual({"reserved_slots", "ci_pressure", "cooldown"}, reasons)

    def test_active_work_missing_from_an_old_sample_still_counts(self):
        record = first_record(task("a", kind="light"))
        record["active"] = [active(f"grove/{n}#1") for n in range(4)]
        self.assertEqual(decide(Proposed(rules()), record)["orchard/a#1"].reason, "reserved_slots")
        record["active"] += [active(f"grove/{n}#1") for n in range(4, 6)]
        self.assertEqual(record["host"]["running"], [])
        self.assertEqual(decide(Proposed(rules()), record)["orchard/a#1"].reason, "global_cap")

    def test_overload_slows_work_only_when_assumed(self):
        busy = tape(task("a"), background=[[60, 185]])
        for slowdown, finish in ((True, 80), (False, 70)):
            world = play(Existing, busy, slowdown=slowdown)
            self.assertEqual(events(world, "finish", "orchard/a#1")[0]["minute"], finish)

    def test_the_last_minute_ends_the_run(self):
        world = play(Existing, tape(task("a", work=1, review=1), end=62, background=[[60, 110]]),
                     slowdown=False)
        found = measure(world)
        self.assertEqual((found["accepted"], found["minutes"], found["overloaded_minutes"]),
                         (1, 2, 2))


class QuotaTests(unittest.TestCase):
    def test_reset_needs_a_fresh_report(self):
        # Pool alpha has no report from minute 300 to 303, although its window reset at 300.
        late = dict(load("reset"), tasks=[task("a", 301), task("b", 304)])
        for scheduler in SCHEDULERS.values():
            world = play(scheduler, late)
            first = decisions(world, "orchard/a#1")[301]
            self.assertEqual(refusal(first)[:2], ("claude-plan", "quota_unavailable"))
            self.assertIn(("fallback", "claude-plan", "codex-plan", "quota_unavailable"),
                          first.steps)
            self.assertEqual(decisions(world, "orchard/b#1")[304].route, "claude-plan")
            report = json.loads(world.ticks[304 - 240]["input"])["reports"]["alpha"]
            self.assertEqual((report["observed"], report["windows"]["5h"]),
                             (304, {"remaining": 20, "resets": 600}))

    def test_builds_leave_turns_for_reviews(self):
        existing, proposed = (play(s, load("reset")) for s in (Existing, Proposed))
        self.assertTrue(any(d.reason == "quota_exhausted" for t in existing.ticks
                            for d in t["actual"][1] if d.key.endswith("#review")))
        for request in events(proposed, "review_requested"):
            self.assertEqual(events(proposed, "start", request["key"])[0]["minute"],
                             request["minute"])

    def test_backlog_waits_for_allowance_that_is_about_to_expire(self):
        row = dict(load("reset"), quota_gaps={}, used_before=load("control")["used_before"],
                   tasks=[task("soak", 280, kind="light", turns=1, backlog=True)])
        self.assertEqual(events(play(Existing, row), "start")[0]["minute"], 280)
        world = play(Proposed, row)
        self.assertEqual(decisions(world, "orchard/soak#1")[280].reason,
                         "no imminent verified reset")
        self.assertEqual(events(world, "start")[0]["minute"], 297)
        # Earlier minutes with nothing to decide still supply the usage rate this needs.
        late = dict(row, tasks=[dict(row["tasks"][0], arrives=298)])
        self.assertEqual(events(play(Proposed, late), "start")[0]["minute"], 298)

    def test_starts_missing_from_a_report_are_covered_first(self):
        record = first_record(task("a"))
        for limit in record["reports"]["alpha"]["windows"].values():
            limit["remaining"] = 6
        self.assertEqual(decide(Proposed(rules()), record)["orchard/a#1"].route, "claude-plan")
        for turns, detail in ((4, "protected reserve"), (5, "insufficient allowance"),
                              (7, "insufficient allowance")):
            record["unreported"] = [active("grove/x#1", turns=turns)]
            decision = decide(Proposed(rules()), record)["orchard/a#1"]
            self.assertEqual(decision.route, "codex-plan")
            self.assertEqual(refusal(decision)[2], detail)

    def test_ended_attempts_count_until_a_report_shows_them(self):
        # Alpha has four turns, one kept for reviews, and no report from 61 to 64.
        row = dict(quota_gaps={"alpha": [[61, 64]]},
                   used_before={"alpha": {"5h": 16, "week": 16}, "beta": {"5h": 0, "week": 0}})
        for ending in ({"work": 1}, {"crash": 1}):
            world = play(Proposed, tape(task("a", **ending), task("b", 62), **row))
            second = json.loads(world.ticks[2]["input"])
            self.assertNotIn("orchard/a#1", [r["key"] for r in second["active"]])
            decision = decisions(world, "orchard/b#1")[62]
            self.assertEqual(decision.route, "codex-plan")
            self.assertIn(refusal(decision)[2], ("protected reserve", "insufficient allowance"))
            self.assertEqual(json.loads(world.ticks[5]["input"])["reports"]["alpha"]["observed"], 65)
            alpha = [r for r in json.loads(world.ticks[5]["input"])["unreported"]
                     if r["route"] == "claude-plan"]
            self.assertEqual(alpha, [])

    def test_ended_attempts_do_not_count_as_busy_workers(self):
        quick = [task(f"n{i}", 60 + i // 2, kind="light", turns=1, work=1, review=1)
                 for i in range(6)]
        world = play(Proposed, tape(*quick, task("last", 63, kind="light", turns=1),
                                    quota_gaps={"alpha": [[61, 64]]},
                                    used_before={"alpha": {"5h": 0, "week": 0},
                                                 "beta": {"5h": 0, "week": 0}}))
        self.assertEqual(len(json.loads(world.ticks[3]["input"])["unreported"]), 6)
        self.assertEqual(decisions(world, "orchard/last#1")[63].route, "claude-plan")

    def test_holds_for_unreported_starts_are_shown(self):
        settings = rules()
        world = World(settings, load("stale"), Existing(settings), Proposed(settings)).run()
        for tick in world.ticks:
            self.assertEqual({row[0] for row in tick["kept"]},
                             {row["key"] for row in json.loads(tick["input"])["unreported"]})
        shown = [(row["first"], row["last"], row["proposed"]) for row in
                 contrast(settings, world)["rows"] if row["item"] == "alpha pool"]
        self.assertEqual(shown[0], (97, 99, "holds 3 turns for orchard/export#1, "
                                            "missing from the report from 94"))
        self.assertEqual(shown[1][:2], (100, 119))
        self.assertTrue(shown[1][2].startswith("cannot hold 3 turns for orchard/export#1"))
        self.assertTrue(any(line.startswith("97-99 alpha pool: holds 3 turns")
                            for line in trace(settings, load("stale"), "proposed")))

    def test_outside_use_cannot_exceed_the_allowance(self):
        world = play(Existing, load("stale"))
        used = [(e["minute"], e["turns"]) for e in events(world, "outside_use")]
        self.assertEqual(used, [(97, 7), (99, 0)])  # The tape asks for 8 and 4.


class StaleTests(unittest.TestCase):
    def test_old_host_samples_stop_every_kind_until_a_new_one(self):
        world = play(Proposed, load("stale"))
        icons = decisions(world, "grove/icons#1")
        self.assertEqual({icons[m].reason for m in range(83, 90)}, {"stale_sample"})
        self.assertEqual(icons[90].route, "claude-plan")
        self.assertEqual(decisions(world, "grove/theme#review")[84].reason, "stale_sample")
        self.assertEqual(decisions(world, "grove/theme#review")[90].route, "gemini-plan")

    def test_old_quota_reports_are_not_capacity(self):
        world = play(Proposed, load("stale"))
        for event in events(world, "start"):
            if event["route"] == "claude-plan":
                self.assertFalse(100 <= event["minute"] <= 119, event)

    def test_provider_refusal_is_remembered_until_a_newer_report(self):
        row = tape(task("a", 63), task("b", 64), quota_gaps={"alpha": [[61, 66]]},
                   outside={"alpha": [[62, 17]]})
        for scheduler in SCHEDULERS.values():
            world = play(scheduler, row)
            self.assertEqual([e["key"] for e in events(world, "provider_refused")], ["orchard/a#1"])
            # The refused attempt moves on in the same minute, with nothing left on hold.
            self.assertEqual([(e["key"], e["minute"], e["route"]) for e in events(world, "start")
                              if e["stage"] == "build"],
                             [("orchard/a#1", 63, "codex-plan"), ("orchard/b#1", 64, "codex-plan")])

    def test_every_step_of_a_refused_start_is_kept(self):
        forms = decisions(play(Proposed, load("stale")), "grove/forms#1")[98]
        self.assertEqual([step[:2] for step in forms.steps], [
            ("slot",), ("reserved", "claude-plan"), ("released", "the slot and turns"),
            ("refused", "claude-plan"), ("refused", "claude-api"), ("fallback", "claude-plan"),
            ("slot",), ("reserved", "codex-plan")])
        # Here the fallback is refused as well, so both attempts must stay on record.
        row = tape(task("a", 63), quota_gaps={"alpha": [[61, 66]], "beta": [[61, 66]]},
                   outside={"alpha": [[62, 17]], "beta": [[62, 13]]})
        expected = [("refused", "claude-plan"), ("refused", "claude-api"),
                    ("fallback", "claude-plan"), ("refused", "codex-plan"), ("paused", "codex-plan")]
        hold = [("slot",), ("reserved", "claude-plan"), ("released", "the slot and turns")]
        for scheduler, held in ((Existing, []), (Proposed, hold + [
                hold[0], ("reserved", "codex-plan"), hold[2]])):
            steps = [step[:2] for step in decisions(play(scheduler, row), "orchard/a#1")[63].steps]
            kinds = ("slot", "reserved", "released")
            self.assertEqual([s for s in steps if s[0] not in kinds], expected)
            self.assertEqual([s for s in steps if s[0] in kinds], held)
        # A slot held while the quota check fails is on record too.
        icons = decisions(play(Proposed, load("reset")), "grove/icons#1")[246]
        self.assertEqual([step[:2] for step in icons.steps if step[0] in kinds],
                         [("slot",), ("released", "the slot")] * 2)

    def test_no_host_sample_yet_delays_the_proposal_only(self):
        row = dict(load("control"), host_gaps=[[60, 62]])
        self.assertEqual(events(play(Existing, row), "start")[0]["minute"], 60)
        world = play(Proposed, row)
        index = decisions(world, "orchard/index#1")
        self.assertEqual([index[m].reason for m in range(60, 64)], ["missing_sample"] * 3 + ["start"])

    def test_missing_reports_pause_everything(self):
        record = first_record(task("a"))
        record["reports"] = {}
        for scheduler in SCHEDULERS.values():
            decision = decide(scheduler(rules()), record)["orchard/a#1"]
            self.assertEqual((decision.route, decision.reason), (None, "quota_unavailable"))


class BurstTests(unittest.TestCase):
    def test_builds_resume_after_the_cooldown_and_recovery_keeps_its_slot(self):
        world = play(Proposed, load("burst"))
        first = {}
        for tick in world.ticks:
            for d in tick["actual"][1]:
                first.setdefault(d.reason, tick["minute"])
        self.assertEqual(first["host_pressure"], 82)
        builds = [e["minute"] for e in events(world, "start") if e["stage"] == "build"
                  and world.tasks[e["key"].rpartition("#")[0]]["kind"] == "build" and e["key"].endswith("#1")]
        resumed = min(m for m in builds if m > 82)
        self.assertGreaterEqual(resumed, first["cooldown"] + 4)
        for item in ("orchard/search", "grove/icons"):
            ended = events(world, "finish", f"{item}#1")[0]["minute"]
            self.assertLess(ended, resumed)
            self.assertLess(events(world, "start", f"{item}#2")[0]["minute"], resumed)


    def test_trace_shows_the_burst_close_and_reopen_admission(self):
        lines = trace(rules(), load("burst"), "proposed")
        cache = [line.partition(": ")[::2] for line in lines if " orchard/cache#1: " in line]
        self.assertEqual(cache[0],
                         ("82-103 orchard/cache#1", "delayed by pressure (host_pressure)"))
        self.assertEqual(cache[-2],
                         ("112-115 orchard/cache#1", "delayed by pressure (cooldown)"))
        self.assertTrue(cache[-1][0].startswith("116 "))
        self.assertIn("fallback to codex-plan (quota_exhausted); holds a slot; reserves codex-plan",
                      cache[-1][1])


class AuthorityTests(unittest.TestCase):
    def test_repeated_and_concurrent_deliveries_reserve_once(self):
        text = json.dumps(first_record(task("a")))
        proposed, barrier = Proposed(rules()), Barrier(4)

        def deliver(_):
            barrier.wait(timeout=5)
            return proposed.decide(text)[1][0]

        with ThreadPoolExecutor(4) as pool:
            answers = list(pool.map(deliver, range(4)))
        self.assertEqual(sorted(a.reason for a in answers), ["already_occupied"] * 3 + ["start"])

    def test_a_claimed_issue_offered_again_is_refused(self):
        record = first_record(task("a"))
        record["queues"]["orchard"]["claims"] = [dict(issue="a", reads=[], writes=["src/a"])]
        for scheduler in SCHEDULERS.values():
            self.assertEqual(decide(scheduler(rules()), record)["orchard/a#1"].reason,
                             "already_claimed")
        # The attempt itself is also refused if the claim is missing.
        record["queues"]["orchard"]["claims"] = []
        record["active"] = [active("orchard/a#1", repo="orchard")]
        self.assertEqual(decide(Proposed(rules()), record)["orchard/a#1"].reason,
                         "already_occupied")
        # So is another attempt at the same issue, from either list of claims.
        record["active"] = [active("orchard/a#2", repo="orchard")]
        self.assertEqual(decide(Proposed(rules()), record)["orchard/a#1"].reason,
                         "already_occupied")
        record["active"], record["host"]["claims"] = [], ["orchard/a"]
        self.assertEqual(decide(Proposed(rules()), record)["orchard/a#1"].reason,
                         "already_claimed")

    def test_no_fallback_without_operator_permission(self):
        def pin(row):
            row["operator"]["policies"]["implement"]["fallback_on"] = []
        full = {"alpha": {"5h": 20, "week": 20}, "beta": {"5h": 0, "week": 0}}
        for scheduler in SCHEDULERS.values():
            world = play(scheduler, tape(task("a"), used_before=full), rules(pin))
            self.assertEqual(events(world, "start"), [])
            self.assertEqual({d.reason for d in decisions(world, "orchard/a#1").values()},
                             {"quota_exhausted"})

    def test_metered_access_never_starts_even_if_the_operator_enables_it(self):
        def enable(row):
            row["operator"]["allow_metered_api"] = True
        full = {"alpha": {"5h": 20, "week": 20}, "beta": {"5h": 16, "week": 20}}
        for scheduler in SCHEDULERS.values():
            world = play(scheduler, tape(task("a"), used_before=full), rules(enable))
            self.assertEqual(events(world, "start"), [])
            self.assertIn(("refused", "claude-api", "spend_not_authorized", ""),
                          decisions(world, "orchard/a#1")[60].steps)

    def test_overages_that_are_not_ruled_out_block_the_route(self):
        for scheduler in SCHEDULERS.values():
            with granted_holds() as held:
                world = play(scheduler, tape(task("a"), overages_off={"codex-plan": True}))
            self.assertEqual(events(world, "start"), [])
            decision = decisions(world, "orchard/a#1")[60]
            self.assertEqual(decision.reason, "overages_not_ruled_out")
            self.assertEqual(explain(decision),
                             "paused on claude-plan (overages_not_ruled_out, primary_ineligible)")
            self.assertEqual(held, [])
            self.assertEqual(audit(world), [])

    def test_every_hold_is_on_record_when_overages_are_unknown(self):
        # Alpha is down to its reserve, so the proposal asks about it and then moves to beta.
        row = tape(task("a"), end=61, overages_off={"codex-plan": True},
                   used_before={"alpha": {"5h": 18, "week": 20}, "beta": {"5h": 0, "week": 0}})
        with granted_holds() as held:
            decision = decisions(play(Proposed, row), "orchard/a#1")[60]
        self.assertEqual(held, ["codex-plan"])
        self.assertEqual([step[1] for step in decision.steps if step[0] == "reserved"], held)

    def test_work_may_leave_a_short_route_whose_overages_are_unknown(self):
        # Each scheduler moves on when it sees a shortage. Only the proposal keeps a reserve.
        for spent, routes in ((20, ("codex-plan", "codex-plan")), (18, (None, "codex-plan"))):
            row = tape(task("a"), end=61, overages_off={"codex-plan": True},
                       used_before={"alpha": {"5h": spent, "week": 20},
                                    "beta": {"5h": 0, "week": 0}})
            for scheduler, route in zip(SCHEDULERS.values(), routes):
                world = play(scheduler, row)
                self.assertEqual(decisions(world, "orchard/a#1")[60].route, route)
                self.assertEqual(audit(world), [])

    def test_records_cannot_go_back_in_time(self):
        proposed, record = Proposed(rules()), first_record(task("a"))
        decide(proposed, record)
        with self.assertRaises(ValueError):
            decide(proposed, dict(record, minute=59))

    def test_audit_finds_each_planted_violation_in_the_log(self):
        world = play(Proposed, tape(task("a"), outside={"alpha": [[60, 1]]}))
        self.assertEqual(audit(world), [])
        log = world.log
        outside, build = (next(i for i, e in enumerate(log) if e["event"] == kind)
                          for kind in ("outside_use", "start"))
        review = next(i for i, e in enumerate(log) if e["event"] == "start" and i > build)
        for at, change, expected in (
                (build, {"route": "codex-plan"}, "without that decision"),
                (build, {"turns": 1}, "without that decision"),
                (build, {"turns": 1}, "not started that way"),
                (build, {"stage": "review"}, "without that decision"),
                (build, {"turns": 19}, "over the 5h allowance"),
                (outside, {"turns": 19}, "over the 5h allowance"),
                (outside, {"turns": -1}, "negative use"),
                (review, {"route": "claude-plan"}, "review by the author's provider")):
            world.log = [dict(e, **change) if i == at else e for i, e in enumerate(log)]
            self.assertTrue(any(expected in p for p in audit(world)), (expected, audit(world)))
        world.log = log[:build] + log[build + 1:]
        self.assertIn("60 orchard/a#1: decided but not started that way", audit(world))
        world.log = log[:build + 1] + [dict(log[build], key="orchard/a#2")] + log[build + 1:]
        self.assertIn("60 orchard/a#2: double claim", audit(world))

    def test_audit_checks_that_a_provider_refusal_was_real(self):
        world = play(Proposed, load("stale"))
        self.assertTrue(events(world, "provider_refused"))
        self.assertEqual(audit(world), [])
        world = play(Existing, tape(task("a"), end=61))
        cited, (answer,) = world.ticks[0]["actual"]
        switch = ("fallback", "claude-plan", "codex-plan", "quota_exhausted")
        world.ticks[0]["actual"] = (cited, [replace(
            answer, route="codex-plan", steps=(switch, ("started", "codex-plan", 2)))])
        world.log = [dict(e, route="codex-plan") if e["event"] == "start" else e
                     for e in world.log]
        for turns in (2, 19):  # The issue needs two turns, and 18 are left.
            world.log.insert(0, dict(minute=60, event="provider_refused", key="orchard/a#1",
                                     route="claude-plan", turns=turns))
            self.assertEqual(audit(world),
                             ["60 orchard/a#1: refusal on claude-plan without a shortage"])
            del world.log[0]

    def test_audit_checks_that_the_provider_should_have_been_asked(self):
        # Alpha is used up, but no report says so, and only a known shortage permits a switch.
        def exhausted_only(row):
            row["operator"]["policies"]["implement"]["fallback_on"] = ["quota_exhausted"]
        row = tape(task("a"), end=61, quota_gaps={"alpha": [[60, 60]]},
                   used_before={"alpha": {"5h": 20, "week": 20}, "beta": {"5h": 0, "week": 0}})
        for scheduler in SCHEDULERS.values():
            world = play(scheduler, row, rules(exhausted_only))
            cited, (answer,) = world.ticks[0]["actual"]
            self.assertEqual((answer.route, answer.reason), (None, "quota_unavailable"))
            self.assertEqual(audit(world), [])
            switch = ("fallback", "claude-plan", "codex-plan", "quota_exhausted")
            world.ticks[0]["actual"] = (cited, [replace(
                answer, route="codex-plan", steps=(switch, ("started", "codex-plan", 2)))])
            world.log += [
                dict(minute=60, event="provider_refused", key="orchard/a#1", route="claude-plan",
                     turns=2),
                dict(minute=60, event="start", key="orchard/a#1", repo="orchard", stage="build",
                     route="codex-plan", turns=2)]
            found = audit(world)
            self.assertIn("60 orchard/a#1: unauthorized attempt on claude-plan", found)
            self.assertIn("60 orchard/a#1: unauthorized route codex-plan", found)

    def test_audit_compares_inputs_with_the_log(self):
        def change(edit):
            world = play(Proposed, tape(task("a"), quota_gaps={"alpha": [[61, 70]]}))
            self.assertEqual(audit(world), [])
            record = json.loads(world.ticks[1]["input"])
            edit(record)
            text = json.dumps(record, sort_keys=True)
            world.ticks[1].update(input=text, actual=(digest(text), world.ticks[1]["actual"][1]))
            return audit(world)
        self.assertEqual(
            change(lambda r: r["reports"]["alpha"]["windows"]["5h"].update(remaining=3)),
            ["61 alpha: the 5h report does not match the log"])
        self.assertEqual(change(lambda r: r.update(unreported=[])),
                         ["61 the unreported starts do not match the log"])

    def test_audit_checks_which_pool_an_unreported_start_used(self):
        # Alpha has three turns. Two go at 60, and its next report is missing.
        settings = rules()
        row = tape(task("a"), task("b", 61), end=62, quota_gaps={"alpha": [[61, 61]]},
                   used_before={"alpha": {"5h": 17, "week": 20}, "beta": {"5h": 0, "week": 0}})
        world = World(settings, row, Existing(settings), Proposed(settings)).run()
        self.assertEqual(contrast(settings, world)["problems"], [])
        record = json.loads(world.ticks[1]["input"])
        (start,) = record["unreported"]
        self.assertEqual((start["key"], start["route"]), ("orchard/a#1", "claude-plan"))
        start["route"] = "codex-plan"
        text = json.dumps(record, sort_keys=True)
        answer = Proposed(settings).decide(text)
        # The altered input hides the shortage, so the proposal takes two turns where one is left.
        self.assertEqual([(d.key, d.route) for d in answer[1]], [("orchard/b#1", "claude-plan")])
        world.ticks[1].update(
            input=text, actual=(digest(text), world.ticks[1]["actual"][1]), shadow=answer)
        self.assertEqual(contrast(settings, world)["problems"],
                         ["61 the unreported starts do not match the log"])

    def test_audit_judges_routes_and_switches_from_the_input(self):
        def policy(*causes):
            def edit(row):
                row["operator"]["policies"]["implement"]["fallback_on"] = list(causes)
            return rules(edit)

        def judge(record, route, *steps, settings=None, scheduler=Proposed):
            answer = decide(Existing(rules()), record)["orchard/a#1"]
            return judged(scheduler, record, replace(answer, route=route, steps=steps), settings)

        def switch(cause, target="codex-plan"):
            return "fallback", "claude-plan", target, cause

        def bad(cause, target="codex-plan"):
            return f"unauthorized fallback claude-plan to {target} for {cause}"

        def alpha(record, remaining):
            row = copy.deepcopy(record)
            row["reports"]["alpha"]["windows"]["5h"]["remaining"] = remaining
            return row

        ample = first_record(task("a"))
        self.assertEqual(judge(ample, "claude-plan"), [])
        for route in ("codex-plan", "gemini-plan", "claude-api"):
            self.assertEqual(judge(ample, route), [f"unauthorized route {route}"])
        self.assertEqual(judge(dict(ample, overages_off={}), "claude-plan"),
                         ["unauthorized route claude-plan"])
        self.assertEqual(judge(dict(ample, active=[active("orchard/a#2")]), "claude-plan"),
                         ["double claim"])
        crowd = [active(f"grove/{n}#1") for n in range(6)]
        self.assertEqual(judge(dict(ample, active=crowd), "claude-plan"), ["over the global cap"])
        self.assertEqual(judge(ample, None, ("refused", "claude-plan", "quota_exhausted", "")),
                         ["unsupported refusal of claude-plan for quota_exhausted",
                          "paused although claude-plan was permitted"])
        self.assertEqual(judge(ample, None, ("delayed", "pressure", "host_pressure", 62)), [])
        answer = decide(Existing(rules()), ample)["orchard/a#1"]
        self.assertEqual([p.partition(": ")[2] for p in authority(rules(), Existing, ample, {}, [
            replace(answer, steps=(("started", "claude-plan", 1),))])],
            ["the recorded reservation does not match"])

        # A switch must be on record, for the cause that the input shows and the operator lists.
        self.assertEqual(judge(alpha(ample, 0), "codex-plan"), ["unrecorded fallback to codex-plan"])
        self.assertEqual(judge(ample, "codex-plan", switch("quota_exhausted")),
                         [bad("quota_exhausted"), "unauthorized route codex-plan"])
        silent = dict(ample, reports={"beta": ample["reports"]["beta"]})
        for record, cause, other in ((alpha(ample, 0), "quota_exhausted", "quota_unavailable"),
                                     (alpha(ample, 2), "quota_unavailable", "quota_exhausted"),
                                     (silent, "quota_unavailable", "quota_exhausted")):
            for route in ("codex-plan", None):  # A switch that ends in a pause counts too.
                waits = () if route else (("delayed", "pressure", "global_cap", 61),)
                refused = [f"unauthorized route {route}"] if route else []
                self.assertEqual(
                    judge(record, route, switch(cause), *waits, settings=policy(cause)), [])
                self.assertEqual(judge(record, route, switch(other), *waits), [bad(other)])
                self.assertEqual(
                    judge(record, route, switch(cause), *waits, settings=policy(other)),
                    [bad(cause)] + refused)
        # Metered access is passed over, so it can never be the target of a switch.
        self.assertEqual(judge(alpha(ample, 0), None, switch("quota_exhausted", "claude-api")),
                         [bad("quota_exhausted", "claude-api"),
                          "paused although codex-plan was permitted"])
        # The existing scheduler keeps no reserve, so two turns left are no reason to switch.
        self.assertEqual(judge(alpha(ample, 2), "codex-plan", switch("quota_unavailable"),
                               scheduler=Existing),
                         [bad("quota_unavailable"), "unauthorized route codex-plan"])
        # An exhausted route may be left even if its overage setting is unknown.
        self.assertEqual(judge(dict(alpha(ample, 0), overages_off={"codex-plan": True}),
                               "codex-plan", switch("quota_exhausted"), scheduler=Existing), [])

    def test_audit_keeps_reviews_off_the_author_provider(self):
        world = play(Existing, tape(task("a", work=1)))
        record = json.loads(world.ticks[1]["input"])
        record["reports"]["beta"]["windows"]["5h"]["remaining"] = 0
        switch = ("fallback", "gemini-plan", "claude-plan", "quota_exhausted")
        answer = replace(world.ticks[1]["actual"][1][0], route="claude-plan", steps=(switch,))
        self.assertEqual(answer.key, "orchard/a#review")
        self.assertIn("unauthorized route claude-plan", judged(Existing, record, answer))
        record["followups"][0]["exclude"] = ["codex"]
        self.assertEqual(judged(Existing, record, answer), [])

    def test_a_route_without_the_needed_capability_is_never_used(self):
        def provider(name):
            def edit(row):  # The fake Grok client has no structured output, which reviews need.
                row["operator"]["routes"][name].update(provider="grok", model="grok-example")
            return rules(edit)
        for scheduler in SCHEDULERS.values():
            for name, spent in (("gemini-plan", 0), ("claude-plan", 16)):
                # The author is Codex, so only the capability rules Claude's route out.
                world = play(scheduler, tape(
                    task("a", work=1), used_before={"alpha": {"5h": 20, "week": 20},
                                                    "beta": {"5h": 0, "week": 0}},
                    outside={"beta": [[61, spent]]}), provider(name))
                self.assertEqual(audit(world), [])
                review = decisions(world, "orchard/a#review")[61]
                self.assertIsNone(review.route)
                self.assertIn("capability_missing", str(review.steps))
                record = json.loads(world.ticks[1]["input"])
                for report in record["reports"].values():
                    report["windows"]["5h"]["remaining"] = 16
                planted = replace(review, route=name, steps=())
                self.assertIn(f"unauthorized route {name}",
                              judged(scheduler, record, planted, provider(name)))

    def test_audit_agrees_with_the_quota_planner_about_backlog(self):
        # One turn must leave both reserves, and only in the last three minutes of a window.
        def backlog(at, used, **changes):
            return tape(task("a", at, turns=1, backlog=True), **dict(dict(
                start=at - 1, end=at + 1, background=[[0, 20]], ci_wait=[[0, 0]],
                used_before={"alpha": {"5h": used, "week": 20}, "beta": {"5h": 0, "week": 0}}),
                **changes))
        for start, used, route in ((296, 18, None), (297, 18, "codex-plan"),
                                   (297, 17, "claude-plan"), (297, 20, "codex-plan")):
            world = play(Proposed, backlog(start, used))
            self.assertEqual(decisions(world, "orchard/a#1")[start].route, route)
            self.assertEqual(audit(world), [])
        # The planner also needs a usage rate, and room for that use until both resets.
        for changes, detail in (
                (dict(start=297), "5h rate unknown"),
                (dict(outside={"alpha": [[297, 5]]}), "5h forecast protects reserve"),
                (dict(outside={"alpha": [[297, 1]]}), "week forecast protects reserve")):
            world = play(Proposed, backlog(297, 0, **changes))
            answer = decisions(world, "orchard/a#1")[297]
            self.assertEqual((answer.route, answer.reason), (None, detail))
            self.assertEqual(audit(world), [])
            records = [json.loads(tick["input"]) for tick in world.ticks]
            planted = replace(answer, route="claude-plan", steps=())
            self.assertEqual(judged(Proposed, records[-1], planted,
                                    earlier=list(earlier_reports(records))[-1]),
                             ["unauthorized route claude-plan"])

    def test_audit_tells_a_forecast_delay_from_a_shortage(self):
        # Beta has ample turns but no usage rate yet, so backlog there waits. That is no reason
        # to stop at Gemini, whose overages are unknown, before the switch to Codex.
        def writable(row):
            row["operator"]["routes"]["gemini-plan"]["permission"] = "workspace-write"
            row["operator"]["policies"]["implement"]["alternatives"] = ["gemini-plan", "codex-plan"]
        settings = rules(writable)
        row = tape(task("a", 297, turns=1, backlog=True), start=297, end=298,
                   background=[[0, 20]], ci_wait=[[0, 0]],
                   overages_off={"claude-plan": True, "codex-plan": True},
                   used_before={"alpha": {"5h": 20, "week": 20}, "beta": {"5h": 0, "week": 0}})
        world = play(Proposed, row, settings)
        answer = decisions(world, "orchard/a#1")[297]
        self.assertEqual((answer.route, answer.reason), (None, "5h rate unknown"))
        self.assertIn(("refused", "gemini-plan", "overages_not_ruled_out", ""), answer.steps)
        self.assertIn(("fallback", "claude-plan", "codex-plan", "quota_exhausted"), answer.steps)
        self.assertEqual(audit(world), [])
        # A switch to the route that was passed over is still reported.
        record = json.loads(world.ticks[0]["input"])
        planted = replace(answer, steps=(("fallback", "claude-plan", "gemini-plan",
                                          "quota_exhausted"), answer.steps[-1]))
        self.assertEqual(judged(Proposed, record, planted, settings),
                         ["unauthorized fallback claude-plan to gemini-plan for quota_exhausted"])

    def test_audit_checks_the_input_each_decision_cites(self):
        world = play(Proposed, tape(task("a")))
        record = json.loads(world.ticks[0]["input"])
        record["host"]["host_percent"] += 1
        world.ticks[0]["input"] = json.dumps(record, sort_keys=True)
        self.assertNotEqual(digest(world.ticks[0]["input"]), world.ticks[0]["actual"][0])
        self.assertEqual(audit(world), ["60 decided from another input"])

    def test_impossible_tapes_are_errors(self):
        beyond = {"alpha": {"5h": 21, "week": 21}, "beta": {"5h": 0, "week": 0}}
        for row in (tape(task("a"), task("a")), tape(task("a"), used_before=beyond),
                    tape(task("a"), outside={"alpha": [[60, -3]]}), tape(task("a", 140)),
                    tape(task("a", turns=0)), tape(task("a", crash=0)),
                    tape(task("a", 60.5)), tape(task("a", kind="review")),
                    tape(task("a", kind="recovery")), tape(task("a", repo="unknown")),
                    tape(task("a", waited=9)), tape(task("a", backlog=1)),
                    tape(task("a"), outside={"alpha": [[60.5, 3]]}),
                    tape(task("a"), outside={"alpha": [[140, 3]]}),
                    tape(task("a"), background=[[61, 20]]),
                    tape(task("a"), background=[[60, 10], [80, 90], [70, 20]]),
                    tape(task("a"), background=[[60, 10], [140, 90]]),
                    tape(task("a"), quota_gaps={"alpah": [[60, 70]]}),
                    tape(task("a"), host_gaps=[[70, 65]]), tape(task("a"), host_gap=[]),
                    tape(task("a"), outside={"alpah": []}), tape(task("a"), used_before={}),
                    tape(task("a"), overages_off={"codex": True}),
                    tape(task("a"), overages_off={"codex-plan": "yes"})):
            with self.assertRaises(ValueError):
                play(Existing, row)
        for field, value in (("global_caps", 6), ("route_pool", {"claude-plan": "alpha"}),
                             ("load_percent", {"build": 15}), ("review_turns", 0)):
            with self.assertRaises(ValueError):
                rules(lambda row: row.update({field: value}))


class FairnessTests(unittest.TestCase):
    def test_variations_are_repeatable_and_do_not_depend_on_the_scheduler(self):
        row = load("burst")
        self.assertEqual(jitter(row, 0), row)
        self.assertEqual(jitter(row, 3), jitter(row, 3))
        self.assertNotEqual(jitter(row, 3), jitter(row, 4))
        last = tape(task("a", 139))
        self.assertEqual({jitter(last, seed)["tasks"][0]["arrives"] for seed in range(20)}, {139})

    def test_differences_are_split_into_actions_and_reasons(self):
        found = shadow(rules(), load("saturation"))
        self.assertEqual(found["decided"], found["same"] + found["reason_only"] + found["action"])
        self.assertTrue(found["action"] and found["reason_only"])


if __name__ == "__main__":
    unittest.main()
