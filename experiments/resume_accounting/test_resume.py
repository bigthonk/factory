"""Offline recovery checks with disposable repositories and lease roots."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from experiments.resume_accounting.__main__ import (
    DUPLICATE, FINAL, FIRST, OFFER, PRIORITY, RESET, RETRY, TIGHT, simulate, workspace,
)
from experiments.resume_accounting.replay import trial
from scheduling.exploration.__main__ import CANDIDATE
from workers.checkpoints import handoff, save
from workers.leases import LEASE_MINUTES, Leases


class Accounting(unittest.TestCase):
    def setUp(self):
        home = workspace()
        self.root, self.attempt = home.__enter__()
        self.addCleanup(home.__exit__, None, None, None)

    def open(self, **kwargs):
        return trial(Leases(self.root), self.attempt, **kwargs)

    def start(self, **kwargs):
        with self.open(create=True, **kwargs) as run:
            run.advance(FIRST)
            self.assertEqual(run.advance(OFFER), "started")

    def test_continuous_and_interrupted(self):
        result = simulate(True)
        self.assertEqual(result, simulate(False))
        self.assertEqual(result["decisions"], [
            "idle", "started", "priority demand", "allocation limit",
            "unknown demand", "started", "completed", "completed",
        ])
        self.assertEqual(result["priority_wait_seconds"], [45])
        self.assertEqual(result["paid_cents"], 0)
        self.assertEqual([row["tokens"] for row in result["history"]], [2, 1])
        self.assertEqual(result["measured_seconds"], 120)
        self.assertEqual(result["committed_tokens"], 3)
        self.assertEqual(result["held_tokens"], 0)
        self.assertEqual(result["remaining"], {"5h": 11, "week": 26})
        self.assertEqual(result["dispositions"], [result["history"][-1]])
        self.assertEqual(result["dispositions"][0]["outcome"], "refuted")

    def test_holds_replaced_by_actuals_and_only_expired_window_refills(self):
        self.start()
        for tick, used, held, short, week in (
            (PRIORITY, 0, 3, 9, 27),
            (TIGHT, 2, 0, 10, 28),
            (RESET, 2, 0, 9, 27),
            (RETRY, 2, 0, 12, 27),
            (FINAL, 2, 3, 9, 24),
            (DUPLICATE, 3, 0, 11, 26),
        ):
            with self.open() as run:
                report = run.report()
                self.assertEqual(report["measured_tokens"], used)
                self.assertEqual(report["held_tokens"], held)
                self.assertEqual(report["held_seconds"], 60 if held else 0)
                self.assertEqual(report["committed_tokens"], used + held)
                self.assertEqual(report["remaining"], {"5h": short, "week": week})
                run.advance(tick)

    def test_changed_policy_missing_capacity_and_outside_holds(self):
        self.start()
        with self.open() as run:
            # The persisted arrival takes precedence even without a second signal.
            self.assertEqual(run.advance(replace(PRIORITY, priority=False)), "priority demand")
            self.assertEqual(run.report()["priority_wait_seconds"], [45])
        for i, (fields, reason) in enumerate((
            (dict(mode="off"), "off"),
            (dict(tokens=4), "allocation limit"),
            (dict(seconds=119), "allocation limit"),
            (dict(held=None), "unknown reservations"),
            (dict(weekly=None), "unknown allowance"),
            (dict(held=7), "insufficient headroom"),
            (dict(weekly=7), "insufficient headroom"),  # 7 - 2 < 3 estimate + 3 reserve
        )):
            with self.open() as run:
                self.assertEqual(run.advance(replace(RETRY, minute=301+i, **fields)), reason)
                self.assertEqual(run.report()["committed_tokens"], 2)
                self.assertEqual(run.report()["dispositions"], [])

    def test_partial_observation_keeps_known_window_across_restart(self):
        with self.open(create=True) as run:
            run.advance(replace(RESET, weekly=None, mode="reserved"))
            self.assertEqual(run.report()["remaining"], {"5h": 12, "week": None})
            self.assertEqual(run.report()["decisions"], ["unknown allowance"])
        with self.open() as run:
            run.advance(replace(RETRY, offer=False))
            self.assertEqual(run.scheduler.planner.forecast("shared")["5h"].rate, 0)
            run.advance(replace(RETRY, minute=302, short=None))
            self.assertEqual(run.report()["remaining"], {"5h": None, "week": 29})
            self.assertEqual(run.report()["committed_tokens"], 0)

    def test_invalid_allocation_is_rejected_at_construction(self):
        for fields in (dict(mode="invalid"), dict(tokens=-1), dict(seconds=False)):
            with self.assertRaises(ValueError):
                replace(FIRST, **fields)

    def test_request_limit_does_not_refill_or_become_negative_evidence(self):
        data = json.loads(CANDIDATE)
        data["request"]["max_attempts"] = 1
        text = json.dumps(data)
        self.start(text=text)
        with self.open(text=text) as run:
            run.advance(PRIORITY)
            run.advance(RESET)
        with self.open(text=text) as run:
            self.assertEqual(run.advance(replace(RETRY, completions=("explore-1",))),
                             "request limit")
            self.assertEqual(run.report()["measured_tokens"], 2)
            self.assertEqual(run.report()["dispositions"], [])

    def test_unmatched_and_repeated_completion(self):
        self.start()
        with self.open() as run:
            run.advance(PRIORITY)
            run.advance(replace(RETRY, completions=("explore-2",)))
            run.advance(replace(FINAL, completions=("explore-1", "explore-3")))
            self.assertEqual(run.report()["dispositions"], [])
        with self.open() as run:
            run.advance(DUPLICATE)
        with self.open() as run:
            run.advance(replace(DUPLICATE, minute=304, mode="off"))
            self.assertEqual(len(run.report()["dispositions"]), 1)
            self.assertEqual(len(run.report()["history"]), 2)

    def test_paid_only_never_falls_back_and_priority_has_no_wait(self):
        with self.open(create=True, paid_only=True) as run:
            run.advance(FIRST)
        with self.open(paid_only=True) as run:
            self.assertEqual(run.advance(OFFER), "access_mismatch")
            self.assertEqual(run.report()["priority_wait_seconds"], [0])
            self.assertEqual(run.report()["paid_cents"], 0)
            self.assertEqual(run.report()["committed_tokens"], 0)

    def test_hypothesis_change_and_dirty_tree_prevent_reuse(self):
        self.start()
        data = json.loads(CANDIDATE)
        data["request"]["hypotheses"].reverse()
        with self.assertRaisesRegex(ValueError, "identity changed"), self.open(text=json.dumps(data)):
            self.fail("changed hypothesis resumed")
        (self.root / self.attempt / "changed").touch()
        with self.assertRaisesRegex(ValueError, "invalidated"), self.open():
            self.fail("dirty tree resumed")

    def test_expired_worker_cannot_publish_or_resume(self):
        self.start()
        with self.open() as run:
            Leases(self.root).advance(LEASE_MINUTES)
            with self.assertRaises(PermissionError):
                run.advance(PRIORITY)
        with self.assertRaises(PermissionError), self.open():
            self.fail("expired worker resumed")

    def test_missing_checkpoint_cannot_start_again_or_erase_usage(self):
        self.start()
        (self.root / (self.attempt + ".json")).unlink()
        with self.assertRaisesRegex(ValueError, "missing"), self.open():
            self.fail("missing checkpoint resumed")
        with self.assertRaises(FileExistsError), self.open(create=True):
            self.fail("lost checkpoint granted a fresh budget")

    def test_damaged_journal_has_no_fallback(self):
        self.start()
        checkpoint = handoff(Leases(self.root), self.attempt)["checkpoint"]
        label, = checkpoint["progress"]["completed"]
        (self.root / "accounting" / label).write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "damaged"), self.open():
            self.fail("damaged record resumed")

    def test_unsafe_companion_refused(self):
        self.start()
        checkpoint = handoff(Leases(self.root), self.attempt)["checkpoint"]
        label, = checkpoint["progress"]["completed"]
        path = self.root / "accounting" / label
        path.chmod(0o644)
        with self.assertRaises(PermissionError), self.open():
            self.fail("public journal resumed")
        path.chmod(0o600)
        target = path.rename(path.with_name("other"))
        path.symlink_to(target)
        with self.assertRaises(OSError), self.open():
            self.fail("linked journal resumed")

    def test_failed_publication_does_not_consume_hold_twice(self):
        self.start()
        with self.open() as run:
            with patch("experiments.resume_accounting.replay.save", side_effect=OSError):
                with self.assertRaises(OSError):
                    run.advance(PRIORITY)
            with self.assertRaises(RuntimeError):
                run.report()
        with self.open() as run:
            self.assertEqual(run.report()["held_tokens"], 3)
            run.advance(PRIORITY)
            self.assertEqual(run.report()["measured_tokens"], 2)

    def test_stale_writer_cannot_replace_publication(self):
        self.start()
        with self.open() as first, self.open() as stale:
            first.advance(PRIORITY)
            with self.assertRaisesRegex(ValueError, "stale checkpoint"):
                stale.advance(replace(PRIORITY, mode="off"))
        with self.open() as run:
            self.assertEqual(run.report()["decisions"][-1], "priority demand")

    def test_lost_acknowledgement_at_reset(self):
        def lost_ack(*args, **kwargs):
            save(*args, **kwargs)
            raise OSError("acknowledgement lost")

        with self.open(create=True) as run:
            run.advance(replace(TIGHT, mode="reserved", short=12, weekly=30))
            with patch("experiments.resume_accounting.replay.save", lost_ack):
                with self.assertRaises(OSError):
                    run.advance(RESET)
        with self.open() as run:
            report = run.report()
            self.assertEqual(report["last_minute"], 300)
            self.assertEqual(report["committed_tokens"], 2)
            self.assertEqual(report["remaining"], {"5h": 12, "week": 27})
            self.assertEqual(run.advance(RETRY), "started")
            self.assertEqual(run.report()["committed_tokens"], 5)
