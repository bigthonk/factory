"""Synthetic failures of an optional memory. The only sockets are on loopback."""
import io
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread, enumerate as threads
from unittest.mock import Mock, patch

from integrations.exograph.append import Approval, Coordinator, Record
from integrations.exograph.client import model
from integrations.exograph.client.fixture_server import VAULT, FixtureServer
from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.client.model import (
    AuthenticationError, Busy, ClientError, Denied, Observation, Unavailable, UncertainWrite)
from integrations.exograph.preflight import Brief, Status, retrieve
from integrations.exograph.preflight.__main__ import CATALOG, HISTORY, QUERY, Fixture
from workers.leases import LEASE_MINUTES, Leases
from workers.memory import _KINDS, _ownership, Call, Limits, State, Supervisor
from workers.memory.__main__ import ISSUE, NOTE, Reads, Writes, main

GOOD = Brief(Status.OK, "evidence\n")
PRIVATE = "private-detail"


def current(_):
    return True


def raising(error):
    return Mock(side_effect=error)


class Case(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.release = Event()
        self.built = []
        self.addCleanup(self.finish)
        self.supervisor = self.build()

    def build(self, **limits):
        settings = dict(preflight_seconds=5, postflight_seconds=5, backoff_seconds=0.001)
        self.built.append(Supervisor(Limits(**{**settings, **limits}), clock=lambda: self.now))
        return self.built[-1]

    def finish(self):
        self.release.set()
        for supervisor in self.built:
            for phase in (supervisor._before, supervisor._after):
                if phase.call is not None:
                    self.drained(phase)

    def session(self, owns=current):
        return self.supervisor.session("attempt-1", owns)

    def before(self, retrieve, owns=current):
        return self.session(owns).preflight(retrieve)

    def after(self, handoff, approved=current, owns=current):
        return self.session(owns).postflight(handoff, approved)

    def check(self, report, state, reason, calls, written=False):
        self.assertEqual((report.state.value, report.reason, report.calls, report.written),
                         (state, reason, calls, written))

    def drained(self, phase):
        """Wait until a call that the supervisor gave up on has really ended."""
        end = time.monotonic() + 5
        while phase.call._active():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.001)


class PreflightTests(Case):
    def test_answers_keep_their_brief_and_partial_ones_are_marked(self):
        for status, state, reason in (
                (Status.OK, "ready", "ok"), (Status.NO_HITS, "ready", "no_hits"),
                (Status.STALE, "degraded", "stale"), (Status.DEGRADED, "degraded", "partial")):
            report = self.before(lambda call: Brief(status, "evidence\n"))
            self.check(report, state, reason, 1)
            self.assertEqual(report.text, "evidence\n")
        self.check(self.before(lambda call: Brief(Status.DISABLED)), "disabled", "disabled", 1)

    def test_transient_failures_are_retried_within_the_limit(self):
        for failure in (TimeoutError(), ConnectionResetError(), Unavailable("http_unavailable"),
                        Busy("rate_limited")):
            self.supervisor = self.build()
            callback = raising([failure, GOOD])
            self.check(self.before(callback), "ready", "ok", 2)
        for answer in (Brief(Status.TIMEOUT), Brief(Status.UNAVAILABLE)):
            self.supervisor = self.build(preflight_tries=3)
            report = self.before(lambda call: answer)
            self.check(report, "degraded", answer.status.value, 3)
            self.assertTrue(report.continue_task)
            self.assertEqual(report.text, "")

    def test_other_failures_are_not_retried(self):
        cases = [(PermissionError(PRIVATE), "denied", "denied"),
                 (Denied("refused"), "denied", "denied"),
                 (AuthenticationError("credential_refused"), "denied", "credentials"),
                 (RuntimeError(PRIVATE), "degraded", "failed"),
                 (SystemExit(PRIVATE), "degraded", "failed"),
                 (model.Conflict("cursor_expired"), "degraded", "conflict"),
                 (model.ConfigurationError("no_secret"), "degraded", "configuration"),
                 (model.Disabled("disabled"), "disabled", "disabled")]
        for error, state, reason in cases:
            self.supervisor = self.build()
            errors = io.StringIO()
            with redirect_stderr(errors):
                report = self.before(raising(error))
            self.check(report, state, reason, 1)
            self.assertTrue(report.continue_task)
            self.assertNotIn(PRIVATE, errors.getvalue() + repr(report) + str(report.summary()))
        for answer in (None, "ok", {"status": "ok"}):
            self.supervisor = self.build()
            self.check(self.before(lambda call: answer), "degraded", "failed", 1)
        self.check(self.before(lambda call: Brief(Status.DENIED)), "degraded", "cooldown", 0)
        self.supervisor = self.build()
        self.check(self.before(lambda call: Brief(Status.DENIED)), "denied", "denied", 1)

    def test_every_hosted_client_error_is_known(self):
        kinds = {kind.kind for kind in ClientError.__subclasses__()}
        self.assertEqual(set(_KINDS), kinds)

    def test_the_cause_of_one_try_does_not_explain_the_next(self):
        def callback(call):
            if call.calls == 1:
                with call.io():
                    raise Unavailable("connection_failed")
            raise PermissionError

        self.check(self.before(callback), "denied", "denied", 2)

    def test_a_stuck_read_ends_at_the_deadline(self):
        self.supervisor = self.build(preflight_seconds=0.1)
        started = time.monotonic()
        report = self.before(lambda call: self.release.wait())
        self.assertLess(time.monotonic() - started, 2)
        self.check(report, "degraded", "timeout", 1)
        # A client that was given the cancellation ends its request as well.
        self.assertTrue(self.supervisor._before.call.cancellation.cancelled)

    def test_retries_do_not_pile_up_behind_a_request_that_ignores_its_timeout(self):
        def leaves_a_thread(call):
            entered = Event()

            def request():
                with call.io():
                    entered.set()
                    self.release.wait()

            Thread(target=request, daemon=True).start()
            entered.wait()
            raise TimeoutError

        self.check(self.before(leaves_a_thread), "degraded", "timeout", 1)
        self.now = 10_000
        # The callback has returned, but its request still counts.
        self.check(self.before(leaves_a_thread), "degraded", "busy", 0)
        self.release.set()
        self.drained(self.supervisor._before)
        self.check(self.before(lambda call: GOOD), "ready", "ok", 1)


class RecoveryTests(Case):
    def test_an_outage_cools_down_probes_once_and_recovers(self):
        down = raising(ConnectionError)
        self.check(self.before(down), "degraded", "unavailable", 2)
        for wait in (30, 60, 120, 240, 480, 900, 900):
            self.now += wait - 1
            self.check(self.before(down), "degraded", "cooldown", 0)
            self.now += 1
            self.check(self.before(down), "degraded", "unavailable", 1)
        self.now += 900
        self.check(self.before(lambda call: GOOD), "ready", "ok", 1)
        self.check(self.before(raising([TimeoutError(), GOOD])), "ready", "ok", 2)

    def test_the_phases_have_separate_deadlines_and_cooldowns(self):
        self.supervisor = self.build(preflight_seconds=0.05)
        session = self.session()
        self.check(session.preflight(lambda call: self.release.wait()), "degraded", "timeout", 1)
        left = []
        report = session.postflight(lambda call: left.append(call.remaining) or "verified", current)
        self.check(report, "ready", "verified", 1, True)
        self.assertGreater(left[0], 4)

    def test_a_requested_wait_holds_for_both_phases(self):
        limited = Busy("rate_limited", "search", 429, retry_after=60)
        # Waiting would exceed the deadline, so there is no second try.
        self.check(self.before(raising(limited)), "degraded", "rate_limited", 1)
        handoff = Mock(return_value="verified")
        self.now = 59
        self.check(self.before(lambda call: GOOD), "degraded", "rate_limited", 0)
        self.check(self.after(handoff), "degraded", "rate_limited", 0)
        handoff.assert_not_called()
        self.now = 60
        self.check(self.after(handoff), "ready", "verified", 1, True)

    def test_an_absurd_wait_is_capped_and_a_malformed_one_is_ignored(self):
        for wait, blocked in ((10 ** 9, True), (float("inf"), True), (float("nan"), False),
                              (-5, False), ("60", False), (True, False)):
            self.now = 0
            self.supervisor = self.build()
            self.before(raising(Busy("rate_limited", retry_after=wait)))
            self.now = 899
            self.assertEqual(self.before(lambda call: GOOD).calls, 0 if blocked else 1)
            self.now = 900
            self.check(self.before(lambda call: GOOD), "ready", "ok", 1)

    def test_a_short_requested_wait_is_honored_before_the_retry(self):
        times = []

        def limited_once(call):
            times.append(time.monotonic())
            if len(times) == 1:
                raise Busy("rate_limited", retry_after=0.05)
            return GOOD

        self.check(self.before(limited_once), "ready", "ok", 2)
        self.assertGreaterEqual(times[1] - times[0], 0.05)

    def test_the_cap_on_a_requested_wait_also_holds_before_a_retry(self):
        self.supervisor = self.build(cooldown_seconds=0.01, max_cooldown_seconds=0.02)
        limited = Busy("rate_limited", retry_after=3600)
        self.check(self.before(raising([limited, GOOD])), "ready", "ok", 2)

    def test_a_clock_may_start_anywhere(self):
        self.now = -10
        self.check(self.before(lambda call: GOOD), "ready", "ok", 1)

    def test_a_revoked_credential_stops_both_phases_until_it_is_replaced(self):
        self.check(self.before(raising(AuthenticationError("credential_refused"))),
                   "denied", "credentials", 1)
        self.now = 10 ** 6
        handoff = Mock(return_value="verified")
        self.check(self.before(lambda call: GOOD), "denied", "credentials", 0)
        self.check(self.after(handoff), "denied", "credentials", 0)
        handoff.assert_not_called()
        self.supervisor.credentials_replaced()
        self.check(self.after(handoff), "ready", "verified", 1, True)

    def test_a_late_refusal_of_the_old_credential_does_not_block_the_new_one(self):
        def refused_late(call):
            self.release.wait()
            raise AuthenticationError("credential_refused")

        for replace_first in (False, True):
            self.release.clear()
            self.supervisor = self.build(preflight_seconds=0.05)
            self.check(self.before(refused_late), "degraded", "timeout", 1)
            if replace_first:
                self.supervisor.credentials_replaced()
            self.release.set()
            self.drained(self.supervisor._before)
            self.now += 10_000
            self.assertEqual(self.before(lambda call: GOOD).calls, 1 if replace_first else 0)

    def test_refused_credentials_show_through_the_existing_retrieval(self):
        source = Mock(wraps=Fixture(HISTORY))
        source.search.side_effect = AuthenticationError("credential_refused", "search")
        report = self.before(lambda call: retrieve(QUERY, Reads(call, source), CATALOG))
        self.check(report, "denied", "credentials", 1)
        self.assertEqual(source.search.call_count, 1)


class PostflightTests(Case):
    def test_only_an_explicit_approval_starts_a_handoff(self):
        handoff = Mock(return_value="verified")
        session = self.session()
        for approved in (lambda _: False, lambda _: None, lambda _: 1, lambda _: "yes",
                         raising(PermissionError(PRIVATE)), raising(ConnectionError(PRIVATE))):
            report = session.postflight(handoff, approved)
            self.check(report, "denied", "no_approval", 0)
            self.assertTrue(report.continue_task)
        handoff.assert_not_called()
        # Nothing was sent, so a handoff with an approval is still possible.
        approved = Mock(return_value=True)
        self.check(session.postflight(handoff, approved), "ready", "verified", 1, True)
        approved.assert_called_once_with("attempt-1")

    def test_an_uncertain_write_is_never_repeated(self):
        failures = (TimeoutError(), ConnectionError(), RuntimeError(PRIVATE), SystemExit(),
                    UncertainWrite("timeout", "note_append"),
                    # A read may be the check that follows an append.
                    Unavailable("connection_lost", "read"), Denied("refused", "read"),
                    Unavailable("connection_lost"), Unavailable("connection_lost", "close"),
                    PermissionError(), ClientError("internal", "note_append"))
        for failure in failures + ("review", "denied", None, True, "VERIFIED"):
            self.supervisor = self.build()
            handoff = Mock(side_effect=failure if isinstance(failure, BaseException) else [failure])
            approved = Mock(return_value=True)
            session = self.session()
            report = session.postflight(handoff, approved)
            self.assertTrue(report.reconcile, failure)
            self.assertIn(report.state, (State.UNCERTAIN, State.DENIED))
            self.assertTrue(report.continue_task)
            self.now += 10_000
            self.assertIs(session.postflight(handoff, approved), report)
            self.assertEqual((handoff.call_count, approved.call_count), (1, 1))

    def test_a_verified_handoff_is_not_repeated(self):
        session, handoff = self.session(), Mock(return_value="verified")
        report = session.postflight(handoff, current)
        self.assertIs(session.postflight(handoff, current), report)
        self.assertEqual(handoff.call_count, 1)

    def test_a_write_that_was_turned_away_needs_no_reconciliation(self):
        for error, state, reason in (
                (Busy("session_queue_full", "note_append"), "degraded", "rate_limited"),
                (Unavailable("connection_failed", "open"), "degraded", "unavailable"),
                (model.Conflict("stale_checksum", "note_append"), "degraded", "conflict"),
                (Denied("refused", "note_append"), "denied", "denied"),
                (AuthenticationError("credential_refused", "open"), "denied", "credentials"),
                (model.ConfigurationError("bad_setting"), "degraded", "configuration"),
                (model.Disabled("disabled", "read"), "disabled", "disabled")):
            self.supervisor = self.build()
            handoff, approved = raising(error), Mock(return_value=True)
            session = self.session()
            self.check(session.postflight(handoff, approved), state, reason, 1)
            self.assertEqual(handoff.call_count, 1)
            # A later call is a new decision with a new approval lookup.
            self.supervisor.credentials_replaced()
            self.now += 10_000
            self.check(session.postflight(lambda call: "verified", approved),
                       "ready", "verified", 1, True)
            self.assertEqual(approved.call_count, 2)

    def test_an_uncertain_write_stays_uncertain_whatever_the_callback_says_next(self):
        def confused(call):
            try:
                with call.io():
                    raise UncertainWrite("timeout", "note_append")
            except UncertainWrite:
                raise Unavailable("connection_failed", "open")

        self.check(self.after(confused), "uncertain", "unavailable", 1, None)

    def test_an_outage_behind_the_coordinator_starts_a_cooldown(self):
        for error in (ConnectionError(PRIVATE), TimeoutError(PRIVATE)):
            self.supervisor = self.build()
            tool = Mock()
            tool.snapshot.side_effect = error
            with TemporaryDirectory() as root:
                record = Record("attempt-1", "proof-1", "worker-a", "Tests pass")
                approvals = {"attempt-1": Approval(NOTE, record, True)}

                def handoff(call):
                    return Coordinator(Path(root) / "journal.sqlite", "sample/export", approvals.get,
                                       Writes(call, tool)).commit("team", ISSUE, record)

                self.assertEqual(self.after(handoff).state, State.UNCERTAIN)
                requests = tool.snapshot.call_count
                self.check(self.after(handoff), "degraded", "cooldown", 0)
                self.assertEqual(tool.snapshot.call_count, requests)

    def test_a_failure_that_the_callback_recovered_from_is_forgotten(self):
        def recovers(call):
            try:
                with call.io():
                    raise AuthenticationError("credential_refused", "open")
            except ClientError:
                with call.io():
                    return "review"

        self.check(self.after(recovers), "uncertain", "review", 1, None)
        self.check(self.before(lambda call: GOOD), "ready", "ok", 1)

    def test_review_with_a_refused_credential_also_blocks_later_calls(self):
        def hides_the_cause(call):
            try:
                with call.io():
                    raise AuthenticationError("credential_refused", "open")
            except ClientError:
                return "review"

        self.assertTrue(self.after(hides_the_cause).reconcile)
        self.check(self.before(lambda call: GOOD), "denied", "credentials", 0)

    def test_a_handoff_past_its_deadline_cannot_start_another_request(self):
        self.supervisor = self.build(postflight_seconds=0.1)
        written, refused = [], Event()

        def slow(call):
            self.release.wait()
            try:
                with call.io():
                    written.append("late")
            except TimeoutError:
                refused.set()
                raise

        report = self.after(slow)
        self.check(report, "uncertain", "timeout", 1, None)
        self.release.set()
        self.assertTrue(refused.wait(5))
        self.assertEqual(written, [])

    def test_a_late_ownership_check_asks_for_no_approval(self):
        self.supervisor = self.build(postflight_seconds=0.05)
        approved = Mock(return_value=True)
        report = self.after(Mock(), approved, owns=lambda _: self.release.wait())
        self.check(report, "degraded", "timeout", 0)
        self.release.set()
        self.drained(self.supervisor._after)
        approved.assert_not_called()

    def test_a_slow_ownership_check_is_not_an_outage(self):
        # The check ends after the deadline but before the waiting worker notices.
        self.supervisor = self.build(preflight_seconds=0.05, postflight_seconds=0.05)
        callback, approved = Mock(), Mock(return_value=True)
        changed = self.supervisor._changed
        wait_for = changed.wait_for

        def slow(_):
            time.sleep(0.06)
            return True

        for phase, run in ((self.supervisor._before, lambda: self.before(callback, slow)),
                           (self.supervisor._after, lambda: self.after(callback, approved, slow))):
            with patch.object(changed, "wait_for",
                              lambda *_: wait_for(lambda: phase.call._done, 5)):
                self.check(run(), "degraded", "timeout", 0)
            self.assertEqual(phase.failures, 0)
        callback.assert_not_called()
        approved.assert_not_called()

    def test_a_late_second_ownership_check_starts_nothing(self):
        self.supervisor = self.build(postflight_seconds=0.05)
        handoff = Mock(return_value="verified")
        owns = Mock(side_effect=lambda _: owns.call_count == 1 or self.release.wait())
        self.check(self.after(handoff, owns=owns), "degraded", "timeout", 0)
        self.release.set()
        self.drained(self.supervisor._after)
        self.assertEqual(owns.call_count, 2)
        handoff.assert_not_called()

    def test_a_late_handoff_does_not_renew_the_lease(self):
        self.supervisor = self.build(postflight_seconds=0.1)
        owns = Mock(return_value=True)
        report = self.after(lambda call: self.release.wait() and "verified", owns=owns)
        self.check(report, "uncertain", "timeout", 1, None)
        self.release.set()
        self.drained(self.supervisor._after)
        self.assertEqual(owns.call_count, 2)

    def test_time_running_out_between_tries_is_still_an_outage(self):
        session = self.session()
        call = Call(self.supervisor._changed, session, 0, 0)
        self.assertIsNone(_ownership(session, call).outage)
        call.calls = 1
        self.assertTrue(_ownership(session, call).outage)

    def test_a_late_approval_starts_nothing(self):
        self.supervisor = self.build(postflight_seconds=0.05)
        handoff = Mock(return_value="verified")
        report = self.after(handoff, approved=lambda _: self.release.wait())
        self.check(report, "degraded", "timeout", 0)
        self.release.set()
        self.drained(self.supervisor._after)
        handoff.assert_not_called()


class AttemptTests(Case):
    def test_cancellation_ends_a_phase_and_refuses_later_ones(self):
        for write in (False, True):
            self.supervisor = self.build()
            session, started, seen = self.session(), Event(), []

            def callback(call):
                seen.append(call.cancellation)
                started.set()
                self.release.wait()

            def cancel():
                started.wait()
                session.cancel()

            Thread(target=cancel, daemon=True).start()
            begun = time.monotonic()
            report = (session.postflight(callback, current) if write
                      else session.preflight(callback))
            self.assertLess(time.monotonic() - begun, 2)
            self.check(report, "cancelled", "cancelled", 1, None if write else False)
            self.assertFalse(report.continue_task)
            self.assertTrue(seen[0].cancelled)
            self.check(session.preflight(callback), "cancelled", "cancelled", 0)
            # The worker was stopped, which says nothing about the service.
            self.release.set()
            self.drained(self.supervisor._after if write else self.supervisor._before)
            self.release.clear()
            self.check(self.before(lambda call: GOOD), "ready", "ok", 1)

    def test_nothing_starts_once_cancel_has_returned(self):
        # Even if the waiting worker is slow to notice.
        wait_for = self.supervisor._changed.wait_for
        with patch.object(self.supervisor._changed, "wait_for",
                          lambda _, seconds: wait_for(lambda: self.supervisor._after.call._done, seconds)):
            session, handoff = self.session(), Mock()
            report = session.postflight(handoff, lambda _: session.cancel() or True)
            self.check(report, "cancelled", "cancelled", 0)
            handoff.assert_not_called()

            session, requests, stopped = self.session(), [], []

            def cancelled_midway(call):
                session.cancel()
                stopped.append(call.cancellation.cancelled)
                with call.io():
                    requests.append("late")

            owns = Mock(return_value=True)
            session._owns = owns
            report = session.postflight(cancelled_midway, current)
            self.check(report, "cancelled", "cancelled", 1, None)
            self.assertEqual((requests, stopped, owns.call_count), ([], [True], 2))

    def test_an_adapter_that_obeys_a_cancellation_causes_no_cooldown(self):
        session = self.session()

        def obeys(call):
            session.cancel()
            raise UncertainWrite("cancelled", "note_append")

        self.check(session.postflight(obeys, current), "cancelled", "cancelled", 1, None)
        self.check(self.after(lambda call: "verified"), "ready", "verified", 1, True)

    def test_cancellation_ends_a_wait_between_tries(self):
        self.supervisor = self.build(preflight_seconds=60)
        session = self.session()

        def cancelled_soon(call):
            Thread(target=session.cancel, daemon=True).start()
            raise Busy("rate_limited", retry_after=30)

        begun = time.monotonic()
        self.check(session.preflight(cancelled_soon), "cancelled", "cancelled", 1)
        self.assertLess(time.monotonic() - begun, 5)
        self.drained(self.supervisor._before)

    def test_a_worker_interrupted_during_a_handoff_does_not_repeat_it(self):
        session, started = self.session(), Event()
        handoff = Mock(side_effect=lambda call: started.set() or self.release.wait())

        def interrupt(*_):
            self.supervisor._changed.release()
            started.wait()
            self.supervisor._changed.acquire()
            raise KeyboardInterrupt

        with patch.object(self.supervisor._changed, "wait_for", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                session.postflight(handoff, current)
        self.check(session.postflight(handoff, current), "uncertain", "interrupted", 1, None)
        self.assertEqual(handoff.call_count, 1)

    def test_a_worker_interrupted_while_a_phase_starts_can_use_it_again(self):
        with patch("workers.memory.Thread.start", side_effect=KeyboardInterrupt):
            for run in (self.before, self.after):
                with self.assertRaises(KeyboardInterrupt):
                    run(Mock())
        self.check(self.before(lambda call: GOOD), "ready", "ok", 1)
        self.check(self.after(lambda call: "verified"), "ready", "verified", 1, True)

    def test_a_superseded_attempt_writes_nothing_and_its_replacement_can(self):
        with TemporaryDirectory() as root:
            leases = Leases(Path(root))
            original = leases.claim("A")
            session = self.supervisor.session(original.attempt_id, leases.heartbeat)
            self.check(session.preflight(lambda call: GOOD), "ready", "ok", 1)
            leases.advance(LEASE_MINUTES)
            replacement = leases.claim("A")

            callback, approved = Mock(return_value="verified"), Mock(return_value=True)
            for report in (session.postflight(callback, approved), session.preflight(callback)):
                self.check(report, "superseded", "superseded", 0)
                self.assertFalse(report.continue_task)
            callback.assert_not_called()
            approved.assert_not_called()
            self.assertFalse(leases.complete(original.attempt_id))

            session = self.supervisor.session(replacement.attempt_id, leases.heartbeat)
            self.check(session.postflight(callback, approved), "ready", "verified", 1, True)
            self.assertTrue(leases.complete(replacement.attempt_id))

    def test_an_attempt_superseded_during_its_handoff_says_what_was_written(self):
        for answer, written in (("verified", True), ("review", None)):
            self.supervisor = self.build()
            owns = Mock(side_effect=[True, True, False])
            self.check(self.after(lambda call: answer, owns=owns),
                       "superseded", "superseded", 1, written)

    def test_an_attempt_superseded_during_the_approval_lookup_writes_nothing(self):
        with TemporaryDirectory() as root:
            leases, handoff = Leases(Path(root)), Mock()
            attempt = leases.claim("A")
            session = self.supervisor.session(attempt.attempt_id, leases.heartbeat)
            report = session.postflight(handoff, lambda _: leases.advance(LEASE_MINUTES) or True)
            self.check(report, "superseded", "superseded", 0)
            handoff.assert_not_called()

    def test_unclear_ownership_stops_memory_but_not_the_task(self):
        callback = Mock()
        for run in (self.before, self.after):
            report = run(callback, owns=raising(OSError(PRIVATE)))
            self.check(report, "degraded", "ownership_unknown", 0)
            self.assertTrue(report.continue_task)
        callback.assert_not_called()

    def test_a_stuck_last_ownership_check_keeps_the_result(self):
        self.supervisor = self.build(postflight_seconds=0.2)
        owns = Mock(side_effect=lambda _: owns.call_count <= 2 or self.release.wait())
        self.check(self.after(lambda call: "verified", owns=owns), "ready", "verified", 1, True)

    def test_a_second_thread_cannot_repeat_a_running_handoff(self):
        session, started = self.session(), Event()
        handoff = Mock(side_effect=lambda call: started.set() or self.release.wait() and "verified")
        reports = []
        first = Thread(target=lambda: reports.append(session.postflight(handoff, current)))
        first.start()
        started.wait()
        self.check(session.postflight(handoff, current), "degraded", "busy", 0, None)
        # Another attempt sent nothing itself.
        self.check(self.after(handoff), "degraded", "busy", 0)
        self.release.set()
        first.join()
        self.check(reports[0], "ready", "verified", 1, True)
        self.assertEqual(handoff.call_count, 1)

    def test_nobody_gets_in_between_a_result_and_its_report(self):
        # The handoff has ended, but the thread that waits for it has not run yet.
        session, late = self.session(), []
        handoff = Mock(side_effect=UncertainWrite("timeout", "note_append"))
        wait_for = self.supervisor._changed.wait_for

        def interleaved(*args):
            wait_for(*args)
            if not late:
                late.append(None)
                late[:] = session.postflight(handoff, current), self.after(handoff)

        with patch.object(self.supervisor._changed, "wait_for", interleaved):
            report = session.postflight(handoff, current)
        self.check(report, "uncertain", "unconfirmed", 1, None)
        self.check(late[0], "degraded", "busy", 0, None)
        self.check(late[1], "degraded", "busy", 0)
        self.assertEqual(handoff.call_count, 1)
        self.check(self.after(handoff), "degraded", "cooldown", 0)


class ResourceTests(Case):
    def test_stuck_callbacks_leave_at_most_one_thread_per_phase(self):
        self.supervisor = self.build(preflight_seconds=0.02, postflight_seconds=0.02)
        before = set(threads())
        for _ in range(20):
            self.before(lambda call: self.release.wait())
            self.after(lambda call: self.release.wait())
            self.now += 10_000
        self.assertLessEqual(len(set(threads()) - before), 2)

    def test_a_finished_call_does_not_look_busy(self):
        close, active = self.supervisor._close, []

        def observed(phase, *args):
            report = close(phase, *args)
            active.append(phase.call._active())  # Still under the lock.
            return report

        with patch.object(self.supervisor, "_close", observed):
            self.check(self.before(lambda call: GOOD), "ready", "ok", 1)
            self.check(self.after(lambda call: "verified"), "ready", "verified", 1, True)
        self.assertEqual(active, [False, False])

    def test_an_unexpected_failure_inside_the_supervisor_ends_the_phase(self):
        begun, errors = time.monotonic(), io.StringIO()
        with redirect_stderr(errors), patch.object(
                self.supervisor, "_learn", side_effect=RuntimeError(PRIVATE)):
            self.check(self.before(raising(TimeoutError)), "degraded", "interrupted", 1)
            self.check(self.after(raising(TimeoutError)), "uncertain", "interrupted", 1, None)
        self.assertLess(time.monotonic() - begun, 4)
        self.assertEqual(errors.getvalue(), "")

    def test_a_thread_that_cannot_start_is_an_outage_of_memory_only(self):
        with patch("workers.memory.Thread.start", side_effect=RuntimeError):
            self.check(self.before(Mock()), "degraded", "unavailable", 0)
            self.check(self.after(Mock()), "degraded", "unavailable", 0)
        self.check(self.before(lambda call: GOOD), "ready", "ok", 1)

    def test_settings_are_checked(self):
        for setting in (dict(preflight_seconds=0), dict(postflight_seconds=float("inf")),
                        dict(backoff_seconds=float("nan")), dict(cooldown_seconds=-1),
                        dict(cooldown_seconds=901), dict(preflight_seconds=True),
                        dict(preflight_tries=0), dict(preflight_tries=6), dict(preflight_tries=1.0)):
            with self.assertRaises(ValueError):
                Limits(**setting)
        for attempt in ("", " ", None):
            with self.assertRaises(ValueError):
                self.supervisor.session(attempt, current)


class HostedClientTests(Case):
    """The callbacks as a worker would write them, with the client against its fixture."""

    def client(self, server, call):
        config = ClientConfig(enabled=True, endpoint=server.url, allow_loopback_http=True)
        return HostedClient(config, lambda: self.token).open(cancel=call.cancellation)

    def read(self, server):
        def callback(call):
            with call.io(), closing(self.client(server, call)) as memory:
                page = memory.search("queue", detailed=True, cancel=call.cancellation)
            return Brief(Status.OK if page.hits else Status.NO_HITS)
        return callback

    def write(self, server):
        def callback(call):
            with call.io(), closing(self.client(server, call)) as memory:
                memory.note_append("queue.md", vault=VAULT, title="Queue", cancel=call.cancellation,
                                   observations=[Observation("decision", "Use JSON Lines", "stated",
                                                              unsourced="Invented for this test")])
            return "verified"  # The receipt is enough for this example.
        return callback

    def test_revocation_and_replacement(self):
        with FixtureServer() as server:
            self.token = "revoked"
            self.check(self.before(self.read(server)), "denied", "credentials", 1)
            seen = len(server.seen)
            self.check(self.after(self.write(server)), "denied", "credentials", 0)
            self.assertEqual(len(server.seen), seen)
            self.token = server.tokens["worker-a"]
            self.supervisor.credentials_replaced()
            self.check(self.after(self.write(server)), "ready", "verified", 1, True)
            self.check(self.before(self.read(server)), "ready", "ok", 1)
            self.token = server.tokens["worker-b"]
            self.check(self.after(self.write(server)), "denied", "denied", 1)

    def test_a_lost_receipt_and_an_outage(self):
        def lose_receipt(handler, message):
            if message and message.get("method") == "tools/call":
                server.memory.call("note_append", "worker-a", message["params"]["arguments"])
                handler.close_connection = True
                return True

        with FixtureServer(lose_receipt) as server:
            self.token = server.tokens["worker-a"]
            session = self.session()
            for _ in range(2):
                report = session.postflight(self.write(server), current)
                self.check(report, "uncertain", "unconfirmed", 1, None)
            self.assertEqual(server.memory.writes, 1)
        self.supervisor = self.build()
        self.check(self.before(self.read(server)), "degraded", "unavailable", 2)
        self.check(self.after(self.write(server)), "degraded", "unavailable", 1)


class RunGuideTests(unittest.TestCase):
    def test_the_demonstration_prints_what_the_run_guide_shows(self):
        guide = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        printed = io.StringIO()
        with redirect_stdout(printed):
            main()
        self.assertEqual(printed.getvalue(), guide.split("```text\n")[1].split("```")[0])


if __name__ == "__main__":
    unittest.main()
