import copy
import unittest

from dispatcher.plan import plan as dispatch
from scheduling.unlock import replay
from scheduling.unlock.planner import plan


def task(issue, *requires, **options):
    row = dict(issue=issue, priority=1, requires=list(requires),
               reads=[], writes=[], estimate=1)
    return dict(row, **options)


def snapshot(*tasks, **options):
    defaults = dict(capacity=1, budget_remaining=None, completed=[], claims=[])
    return dict(defaults, tasks=list(tasks), **options)


def assigned(result):
    return [row["issue"] for row in result["assigned"]]


def reasons(result):
    return {row["issue"]: [r["code"] for r in row["reasons"]]
            for row in result["deferred"]}


class ScoreTests(unittest.TestCase):
    def test_cross_repo_diamond_counts_join_once_and_takes_longer_arm(self):
        a, b, c, d = "demo/a#1", "demo/b#1", "demo/c#1", "demo/a#2"
        queue = snapshot(task(a, "done"), task(b, a, a), task(c, a),
                         task(d, b, c), completed=["done"])
        result = plan(queue, {a: 2, b: 3, c: 5, d: 7})
        self.assertEqual(result["scores"], {a: {"dependents": 3, "critical_minutes": 14}})
        self.assertEqual(assigned(result), [a])
        self.assertEqual(reasons(result)[d], ["waiting_on_prerequisite"] * 2)

    def test_bad_branches_and_their_descendants_give_no_credit(self):
        queue = snapshot(task("root"), task("valid", "root"),
                         task("bad", "root", "absent"), task("after", "bad"),
                         task("a", "root", "b"), task("b", "a"), task("tail", "b"),
                         task("self", "root", "self"))
        result = plan(queue)
        self.assertEqual(result["scores"], {"root": {"dependents": 1, "critical_minutes": 2}})
        self.assertEqual(assigned(result), ["root"])
        self.assertIn("missing_prerequisite", reasons(result)["bad"])
        for issue in ("a", "b", "self"):
            self.assertIn("cycle", reasons(result)[issue])

    def test_claim_is_future_work_and_never_satisfies_a_prerequisite_now(self):
        queue = snapshot(task("a"), task("running", "a"), task("b", "a", "running"),
                         task("c", "running"), capacity=3,
                         claims=[dict(issue="running", reads=[], writes=[])])
        result = plan(queue)
        self.assertEqual(result["scores"], {"a": {"dependents": 1, "critical_minutes": 2}})
        self.assertEqual(assigned(result), ["a"])
        self.assertEqual(reasons(result)["running"], ["already_claimed"])
        self.assertEqual(reasons(result)["c"], ["waiting_on_prerequisite"])

    def test_count_then_critical_minutes_then_id_independent_of_input_order(self):
        rows = [task("a"), task("b"), task("c"), task("d"),
                task("a1", "a"), task("b1", "b"), task("c1", "c"),
                task("d1", "d"), task("d2", "d")]
        minutes = {"a1": 3, "b1": 5, "c1": 5}
        queue = snapshot(*rows, capacity=4)
        original = copy.deepcopy(queue)
        result = plan(queue, minutes)
        self.assertEqual(queue, original)
        self.assertEqual(assigned(result), ["d", "b", "c", "a"])
        self.assertEqual(result, plan(snapshot(*reversed(rows), capacity=4), minutes))

    def test_durations_are_positive_whole_minutes_and_independent_of_budget(self):
        queue = snapshot(task("a", estimate=None))
        self.assertEqual(plan(queue)["scores"]["a"]["critical_minutes"], 1)
        for duration in (0, -1, True, 1.5):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                plan(queue, {"a": duration})

    def test_rejects_unknown_duration_ids_and_non_mapping_inputs(self):
        queue = snapshot(task("demo/lib#1"))
        with self.assertRaisesRegex(ValueError, "unknown issue"):
            plan(queue, {"demo/lib1": 30})
        with self.assertRaisesRegex(ValueError, "must map"):
            plan(queue, [30])


class FairnessTests(unittest.TestCase):
    def test_priority_promotion_and_longer_wait_beat_unlock(self):
        for rival in (task("z", priority=0), task("z", waited=1),
                      task("z", priority=2, waited=4)):
            queue = snapshot(task("a"), task("child", "a"), rival)
            result = plan(queue)
            self.assertEqual(assigned(result), ["z"])
            self.assertEqual(result["assigned"], dispatch(queue)["assigned"])

    def test_claim_and_new_assignment_keep_conflicting_issues_out(self):
        queue = snapshot(task("blocked", reads=["pkg/x"]), task("b1", "blocked"),
                         task("b2", "blocked"), task("z", writes=["src"]),
                         task("child", "z"), task("a", reads=["src/file"]),
                         task("free", reads=["src2"]), capacity=4,
                         claims=[dict(issue="other", reads=[], writes=["pkg"])])
        result = plan(queue)
        self.assertEqual(assigned(result), ["z", "free"])
        self.assertEqual(reasons(result)["blocked"], ["conflicts_with_claim"])
        self.assertEqual(reasons(result)["a"], ["conflicts_with_assignment"])

    def test_ageing_holds_paths_then_drains_even_with_new_high_score_work(self):
        broad = task("broad", priority=1, writes=["src"])
        claim = dict(issue="active", reads=[], writes=["src/x"])
        for turn in range(4):
            fix = task(f"fix{turn}", priority=0, writes=["src/y"])
            queue = snapshot(broad, fix, task("child", fix["issue"]), task("free"),
                             claims=[claim] if turn < 3 else [], capacity=4, patience=2)
            result = plan(queue)
            if turn < 3:
                row = next(r for r in result["deferred"] if r["issue"] == "broad")
                broad["waited"] = row["next_waited"]
            if turn < 2:
                self.assertIn(fix["issue"], assigned(result))
            elif turn == 2:
                self.assertEqual(reasons(result)["fix2"], ["held_for_waiting_task"])
                self.assertEqual(assigned(result), ["free"])
            else:
                self.assertEqual(assigned(result), ["broad", "free"])

    def test_tied_path_holders_keep_dispatcher_order(self):
        queue = snapshot(task("a", waited=4, writes=["src"]),
                         task("z", waited=4, writes=["src/y"]), task("child", "z"),
                         claims=[dict(issue="active", reads=[], writes=["src/x"])],
                         capacity=3)
        self.assertEqual(reasons(plan(queue))["z"], ["held_for_waiting_task"])

    def test_budget_and_capacity_remain_hard_limits(self):
        queue = snapshot(task("a", estimate=None), task("b", estimate=5),
                         task("joint", "a", "b"), task("free"), budget_remaining=1)
        result = plan(queue)
        self.assertEqual(assigned(result), ["free"])
        self.assertEqual(reasons(result)["a"], ["unknown_estimate"])
        self.assertEqual(reasons(result)["b"], ["over_budget"])
        self.assertEqual((result["slots_left"], result["budget_left"]), (0, 0))
        queue["capacity"] = 0
        self.assertEqual(assigned(plan(queue)), [])

    def test_synthetic_milestone_and_unrelated_completions(self):
        fifo = replay.simulate(dispatch)
        unlock = replay.simulate(lambda s: plan(s, replay.MINUTES))
        self.assertEqual(fifo, {replay.GUIDE: 6, replay.INDEX: 6, replay.BASE: 9,
                                replay.APP: 13, replay.LIB: 11, replay.RELEASE: 14})
        self.assertEqual(unlock, {replay.GUIDE: 6, replay.INDEX: 9, replay.BASE: 3,
                                  replay.APP: 10, replay.LIB: 11, replay.RELEASE: 12})
