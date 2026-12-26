import copy
import unittest

from scheduling.unlock import review_replay as replay
from scheduling.unlock.planner import plan
from scheduling.unlock.test_unlock import assigned, reasons, snapshot, task


def evidence(queue):
    return replay.evidence([row["issue"] for row in queue["tasks"]], 12)


def preview(queue, review=None):
    return plan(queue, review=evidence(queue) if review is None else review, minute=12)


class CoverageTests(unittest.TestCase):
    def test_fallback_is_opt_in_and_explained(self):
        a, b = replay.BASE, replay.GUIDE
        queue = snapshot(task(a), task("lib", a), task("ship", "lib"), task(b), task("index", b))
        review = replay.evidence([row["issue"] for row in queue["tasks"]], 10)
        original = copy.deepcopy((queue, review))
        baseline = plan(queue)
        self.assertEqual(assigned(baseline), [a])
        self.assertEqual(baseline, plan(queue, review=None))
        self.assertNotIn("ranking", baseline)
        result = preview(queue, review)
        self.assertEqual(result["scores"], baseline["scores"])
        self.assertEqual(result["ranking"][:2], [a, b])
        self.assertEqual(reasons(result)[a], ["review_busy"])
        self.assertEqual(assigned(result), [b])
        self.assertEqual(result["assigned"][0]["reviewer"], "claude")
        self.assertEqual((queue, review), original)
        queue["tasks"].reverse()
        self.assertEqual(preview(queue, review), result)

    def test_unobserved_stale_future_and_return(self):
        queue = snapshot(task("a"))
        review = evidence(queue)
        for observed in (None, 6, 13):
            review["observed"] = observed
            self.assertEqual(reasons(preview(queue, review))["a"], ["snapshot_unknown"])
        review["observed"] = 7
        self.assertEqual(assigned(preview(queue, review)), ["a"])
        for count, code in ((None, "review_unknown"), (0, "review_busy"), (1, None)):
            review["free"]["gemini"] = count
            self.assertEqual(reasons(preview(queue, review)).get("a"), [code] if code else None)
        del review["free"]["gemini"]
        self.assertEqual(reasons(preview(queue, review))["a"], ["review_unknown"])

    def test_missing_permission_pause_metered_and_same_provider(self):
        queue = snapshot(task("a"))
        for role in ("build", "review"):
            review = evidence(queue)
            items = review[role + "s"]
            item = items.pop("a")
            self.assertEqual(reasons(preview(queue, review))["a"], [role + "_unknown"])
            for cause, state in (("quota_unavailable", "unknown"),
                                 ("overages_not_ruled_out", "unknown"),
                                 ("permission_not_granted", "denied")):
                items["a"] = dict(item, eligible=[], pause_reasons=[cause])
                self.assertEqual(reasons(preview(queue, review))["a"], [role + "_" + state])
            items["a"] = item
            item["eligible"][0]["access"] = "metered_api"
            self.assertEqual(reasons(preview(queue, review))["a"], [role + "_denied"])
        review = evidence(queue)
        review["reviews"]["a"] = replay.handoff("review", "a", "codex")
        review["free"]["codex"] = 1
        self.assertEqual(reasons(preview(queue, review))["a"], ["author_excluded"])

    def test_malformed_or_misbound_evidence_is_rejected(self):
        queue = snapshot(task("a"))
        for patch in (dict(request="review:b"), dict(request="build:a"), dict(schema="v2"),
                      dict(pause_reasons=["paused"]), dict(eligible=[]), dict(eligible=[{}, {}])):
            review = evidence(queue)
            review["reviews"]["a"].update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                preview(queue, review)
        for patch in (dict(observed=True), dict(free={"gemini": True}), dict(queue={"b": "approved"}),
                      dict(queue={"a": "approve"}), dict(prs=None), dict(extra=True)):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                preview(queue, dict(evidence(queue), **patch))
        with self.assertRaises(ValueError):
            plan(queue, review=evidence(queue))
        with self.assertRaises(ValueError):
            plan(queue, minute=12)
        review = evidence(queue)
        review["reviews"]["a"]["eligible"][0]["route"] = "codex-plan"
        with self.assertRaisesRegex(ValueError, "route identity"):
            preview(queue, review)


class PlacementTests(unittest.TestCase):
    def test_one_slot_shared_across_repos_only_charged_for_assignments(self):
        queue = snapshot(task("a", priority=0, estimate=4), task("demo/a#1"),
                         task("demo/b#1"), task(replay.GUIDE), capacity=4, budget_remaining=3)
        result = preview(queue)
        self.assertEqual(assigned(result), ["demo/a#1", replay.GUIDE])
        self.assertEqual(reasons(result), {"a": ["over_budget"], "demo/b#1": ["review_busy"]})
        self.assertEqual((result["slots_left"], result["budget_left"]), (2, 1))

    def test_over_budget_message_uses_balance_after_earlier_assignments(self):
        queue = snapshot(task("a", estimate=2), task("b", estimate=5),
                         capacity=2, budget_remaining=3)
        review = evidence(queue)
        review["free"]["gemini"] = 2
        result = preview(queue, review)
        self.assertEqual(result["budget_left"], 1)
        self.assertEqual(result["deferred"], plan(queue)["deferred"])

    def test_claim_and_open_pr_scopes_are_unioned_without_consuming_extra_slots(self):
        queue = snapshot(task("a", reads=["src"]), task("b", reads=["docs"]),
                         task("pr"), task("c", writes=["lib/x"]), task("free"),
                         claims=[dict(issue="owner", reads=[], writes=["src/x"])], capacity=2)
        review = evidence(queue)
        review["prs"] = [dict(issue="owner", reads=[], writes=["docs"]),
                         dict(issue="pr", reads=["lib"], writes=[])]
        original = copy.deepcopy(queue)
        result = preview(queue, review)
        self.assertEqual(queue, original)
        self.assertEqual(assigned(result), ["free"])
        self.assertEqual(reasons(result)["pr"], ["already_claimed"])
        for issue in ("a", "b", "c"):
            self.assertEqual(reasons(result)[issue], ["conflicts_with_claim"])

    def test_failed_branch_cannot_inflate_score_or_unlock_work(self):
        queue = snapshot(task("a"), task("failed"), task("join", "failed", "a"),
                         task("after", "join"), task("held", priority=0), task("unknown"))
        review = evidence(queue)
        review["queue"].update(failed="failed", held="held")
        del review["queue"]["unknown"]
        result = preview(queue, review)
        self.assertEqual(result["scores"], {"a": dict(dependents=0, critical_minutes=1)})
        self.assertEqual(assigned(result), ["a"])
        for issue in ("held", "unknown", "failed"):
            self.assertIn("queue_" + issue, reasons(result)[issue])
        self.assertIn("failed_prerequisite", reasons(result)["join"])
        self.assertEqual(reasons(result)["after"], ["waiting_on_prerequisite"])

    def test_ownership_protects_paths_without_overriding_queue_holds(self):
        owner = dict(issue="p", reads=[], writes=["src"])
        for source in ("prs", "claims"):
            for status in ("failed", "held", None, "approved"):
                with self.subTest(source=source, status=status):
                    queue = snapshot(task("a"), task("p"), task("join", "a", "p"),
                                     task("other", reads=["src/x"]), capacity=3)
                    review = evidence(queue)
                    review["queue"]["p"] = status
                    (review if source == "prs" else queue)[source] = [owner]
                    result = preview(queue, review)
                    count = int(status == "approved")
                    self.assertEqual(result["scores"]["a"],
                                     dict(dependents=count, critical_minutes=1 + count))
                    self.assertIn("conflicts_with_claim", reasons(result)["other"])
                    self.assertIn("waiting_on_prerequisite", reasons(result)["join"])

    def test_claimed_tasks_ignore_failed_prerequisites(self):
        queue = snapshot(task("p"), task("child", "p"),
                         claims=[dict(issue="child", reads=[], writes=["src"])])
        review = evidence(queue)
        review["queue"]["p"] = "failed"
        self.assertEqual(reasons(preview(queue, review))["child"], ["already_claimed"])

    def test_waiting_review_keeps_hold_and_returns_ahead_of_new_p0(self):
        old = task("old", priority=1, writes=["src"])
        for turn in range(4):
            queue = snapshot(old, task(replay.GUIDE, priority=0, writes=["src/x"]),
                             task(replay.INDEX, priority=2), patience=2)
            review = evidence(queue)
            review["free"]["gemini"] = int(turn == 3)
            result = preview(queue, review)
            if turn < 3:
                row = next(r for r in result["deferred"] if r["issue"] == "old")
                old["waited"] = row["next_waited"]
                self.assertEqual(old["waited"], turn + 1)
            if turn < 2:
                self.assertEqual(assigned(result), [replay.GUIDE])
            elif turn == 2:
                self.assertEqual(reasons(result)[replay.GUIDE], ["held_for_waiting_task"])
                self.assertEqual(assigned(result), [replay.INDEX])
            else:
                self.assertEqual(assigned(result), ["old"])
                self.assertEqual(result["assigned"][0]["effective_priority"], 0)

    def test_all_covered_matches_dispatcher_limits_and_tied_holds(self):
        queue = snapshot(task("a", writes=["src"], waited=4),
                         task("z", writes=["src/y"], waited=4), task("dep", "z"),
                         task("b", estimate=None), task("c", writes=["lib"]),
                         task("d", reads=["lib/x"]), task("e", estimate=2),
                         task("f"), task("g"), budget_remaining=2, capacity=3,
                         claims=[dict(issue="run", reads=[], writes=["src/x"])])
        review = evidence(queue)
        review["free"]["gemini"] = 10
        result, baseline = preview(queue, review), plan(queue)
        self.assertEqual(assigned(result), assigned(baseline))
        self.assertEqual(reasons(result), reasons(baseline))
        self.assertEqual(reasons(result)["z"], ["held_for_waiting_task"])
        self.assertEqual(reasons(result)["d"], ["conflicts_with_assignment"])

    def test_replay_counts_only_verified_work_and_tracks_oldest_ready(self):
        baseline, aware = replay.simulate(False), replay.simulate(True)
        self.assertEqual([r["start"] for r in baseline], [replay.BASE, None, None])
        self.assertEqual([r["start"] for r in aware], [replay.GUIDE, None, replay.BASE])
        self.assertEqual([len(r["verified"]) for r in baseline], [0, 0, 1])
        self.assertEqual([len(r["verified"]) for r in aware], [1, 1, 2])
        self.assertEqual((baseline[-1]["oldest"], baseline[-1]["wait"]), (replay.GUIDE, 3))
        self.assertEqual((aware[-1]["oldest"], aware[-1]["wait"]), (replay.INDEX, 2))
