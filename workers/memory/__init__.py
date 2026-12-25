"""Keep a worker's task moving while its optional memory fails.

A `Supervisor` runs two injected callbacks, one that retrieves a brief before the task and one
that hands off its result afterwards. It bounds both, never raises their errors into the task
and reports what is known. It decides nothing about build checks, review or merging.
"""
import math
import random
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
from threading import Condition, Thread
from typing import Callable, Optional

from integrations.exograph.client.model import ClientError
from integrations.exograph.client.wire import Cancellation
from integrations.exograph.preflight import Brief, Status


class State(str, Enum):
    READY = "ready"            # Memory answered, or the handoff was verified.
    DISABLED = "disabled"      # Memory is switched off.
    DEGRADED = "degraded"      # Carry on without memory, or with only part of it.
    DENIED = "denied"          # Access, credential or approval is missing. Memory stopped.
    UNCERTAIN = "uncertain"    # The handoff may have landed. Reconcile before any new write.
    CANCELLED = "cancelled"    # The worker was cancelled.
    SUPERSEDED = "superseded"  # Another attempt owns the issue now.


@dataclass(frozen=True)
class Limits:
    preflight_seconds: float = 5
    preflight_tries: int = 2
    postflight_seconds: float = 45  # The hosted client may wait 40 seconds for one write.
    backoff_seconds: float = 0.25
    cooldown_seconds: float = 30  # Doubles with each failed phase, up to the maximum.
    max_cooldown_seconds: float = 900

    def __post_init__(self):
        seconds = (self.preflight_seconds, self.postflight_seconds, self.backoff_seconds,
                   self.cooldown_seconds, self.max_cooldown_seconds)
        if not all(type(value) in (int, float) and 0 < value <= 3600 for value in seconds):
            raise ValueError("expected seconds above 0 and up to 3600")
        if self.cooldown_seconds > self.max_cooldown_seconds:
            raise ValueError("the cooldown exceeds its maximum")
        if type(self.preflight_tries) is not int or not 1 <= self.preflight_tries <= 5:
            raise ValueError("expected 1 to 5 preflight tries")


@dataclass(frozen=True)
class Report:
    """What happened to one memory phase. It grants no permission and judges no build."""
    phase: str
    state: State
    reason: str  # A fixed word, never text from memory or from an exception.
    calls: int   # How often the callback ran.
    written: Optional[bool] = False  # None means that a write may have landed.
    brief: Optional[Brief] = field(default=None, repr=False)

    @property
    def text(self):
        """Untrusted evidence for the worker, empty unless memory gave some."""
        return self.brief.text if self.brief else ""

    @property
    def continue_task(self):
        """False only if this attempt itself is over. Memory trouble never stops a task."""
        return self.state not in (State.CANCELLED, State.SUPERSEDED)

    @property
    def reconcile(self):
        return self.written is None

    def summary(self):
        """Fields that are safe to log."""
        return dict(phase=self.phase, state=self.state.value, reason=self.reason,
                    calls=self.calls, written=self.written, continue_task=self.continue_task)


@dataclass(frozen=True)
class _Outcome:
    state: State
    reason: str
    retry: bool = False
    # True starts a cooldown, False ends one, and None says nothing about the service.
    outage: Optional[bool] = None
    written: Optional[bool] = False
    brief: Optional[Brief] = None
    pause: float = 0


_TIMEOUT = _Outcome(State.DEGRADED, "timeout", retry=True, outage=True)
_UNAVAILABLE = _Outcome(State.DEGRADED, "unavailable", retry=True, outage=True)
_DENIED = _Outcome(State.DENIED, "denied", outage=False)
_FAILED = _Outcome(State.DEGRADED, "failed", outage=True)

# By `ClientError.kind` of the hosted client.
_KINDS = {
    "disabled": _Outcome(State.DISABLED, "disabled"),
    "configuration": _Outcome(State.DEGRADED, "configuration"),
    "invalid_request": _Outcome(State.DEGRADED, "invalid_request"),
    "authentication": _Outcome(State.DENIED, "credentials"),
    "denied": _DENIED,
    "not_found": _Outcome(State.DEGRADED, "not_found", outage=False),
    "conflict": _Outcome(State.DEGRADED, "conflict", outage=False),
    "busy": _Outcome(State.DEGRADED, "rate_limited", retry=True, outage=True),
    "unavailable": _UNAVAILABLE,
    "unsupported": _Outcome(State.DEGRADED, "unsupported", outage=True),
    "protocol": _Outcome(State.DEGRADED, "protocol", outage=True),
    "cancelled": _Outcome(State.DEGRADED, "call_cancelled"),
    "uncertain_write": _Outcome(State.DEGRADED, "unconfirmed", outage=True),
}

_USABLE = (Status.OK, Status.NO_HITS, Status.STALE, Status.DEGRADED)
_BRIEFS = {
    Status.OK: _Outcome(State.READY, "ok", outage=False),
    Status.NO_HITS: _Outcome(State.READY, "no_hits", outage=False),
    Status.STALE: _Outcome(State.DEGRADED, "stale", outage=False),
    Status.DEGRADED: _Outcome(State.DEGRADED, "partial", outage=False),
    Status.DISABLED: _Outcome(State.DISABLED, "disabled"),
    Status.DENIED: _DENIED,
    Status.TIMEOUT: _TIMEOUT,
    Status.UNAVAILABLE: _UNAVAILABLE,
}


class Call:
    """Given to a callback. Its limits hold even for threads the callback leaves behind."""

    def __init__(self, changed, session, seconds, generation):
        self._changed, self._session = changed, session
        self._end = time.monotonic() + seconds
        self._generation = generation  # Which credential this call uses.
        self.cancellation = Cancellation()  # Pass it to the hosted client as `cancel`.
        self.calls = 0
        self._thread = None    # Runs the callback. It clears `_running` when it is through.
        self._running = True
        self._transfers = 0    # Open `io` blocks, in any thread.
        self._over = False     # Nobody waits any more.
        self._done = False
        self._outcome = None
        self._heard = None     # How the last request in `io` failed, if it did.
        self._unconfirmed = False

    @property
    def remaining(self):
        """Seconds left in the whole phase."""
        return max(0.0, self._end - time.monotonic())

    @property
    def _ended(self):
        """Nothing new may start, even if the waiting worker has not noticed yet."""
        return self._over or self._session._cancelled or not self.remaining

    @contextmanager
    def io(self):
        """Put this around each request to memory. It raises `TimeoutError` instead of starting
        one after the phase has ended, remembers a failure that other layers would hide, and
        counts the request until it really ends."""
        with self._changed:
            if self._ended:
                raise TimeoutError("the memory phase is over")
            self._transfers += 1
        try:
            yield
        except BaseException as error:
            known = (ClientError, TimeoutError, ConnectionError, PermissionError)
            with self._changed:
                self._heard = error if isinstance(error, known) else None
                self._unconfirmed |= getattr(error, "kind", None) == "uncertain_write"
            raise
        else:
            with self._changed:
                self._heard = None  # Memory answers again, so an earlier failure is history.
        finally:
            with self._changed:
                self._transfers -= 1
                self._changed.notify_all()

    def _start(self):
        with self._changed:
            if self._ended:
                return False
            self.calls += 1
            self._heard = None
            return True

    def _seen(self):
        with self._changed:
            return self._heard, self._unconfirmed

    def _keep(self, outcome):
        """Save the result so far. It counts if the phase ends before the thread does."""
        with self._changed:
            if not self._over:
                self._outcome = outcome

    def _active(self):
        """Whether its result is still open, or anything it started still runs."""
        alive = self._thread is not None and self._thread.is_alive()
        return not self._over or self._transfers > 0 or (self._running and alive)


class _Phase:
    def __init__(self, name):
        self.name = name
        self.call = None   # The latest call, which may still be stuck.
        self.failures = 0  # Failed phases in a row.
        self.until = -math.inf  # No calls before this time.


class Supervisor:
    """Share one between the consecutive tasks of a worker, so an outage is remembered.

    `clock` gives the seconds used for cooldowns. Deadlines always use real time.
    """

    def __init__(self, limits: Limits = Limits(), *, clock: Callable[[], float] = time.monotonic):
        self.limits = limits
        self._clock = clock
        self._changed = Condition()
        self._before, self._after = _Phase("preflight"), _Phase("postflight")
        self._generation, self._revoked = 0, False
        self._not_before = -math.inf  # The service asked for this, so it holds for both phases.

    def session(self, attempt_id: str, owns: Callable[[str], bool]) -> "Session":
        """Make one per attempt. `owns(attempt_id)` must return True while the attempt is
        current, as `Leases.heartbeat` does."""
        if type(attempt_id) is not str or not attempt_id.strip():
            raise ValueError("expected a nonempty attempt ID")
        return Session(self, attempt_id, owns)

    def credentials_replaced(self):
        """Allow calls again after the service refused the credential."""
        with self._changed:
            self._generation += 1
            self._revoked = False

    def _refusal(self, phase, session):
        now = self._clock()
        if session._cancelled:
            return _Outcome(State.CANCELLED, "cancelled")
        if self._revoked:
            return _Outcome(State.DENIED, "credentials")
        if phase.call is not None and phase.call._active():
            return _Outcome(State.DEGRADED, "busy")
        if now < self._not_before:
            return _Outcome(State.DEGRADED, "rate_limited")
        if now < phase.until:
            return _Outcome(State.DEGRADED, "cooldown")
        return None

    def _run(self, phase, session, seconds, work):
        writing = phase is self._after

        def run():
            try:
                call._keep(work(call))
            except BaseException:  # Contained like the errors of the callbacks.
                pass
            finally:
                with self._changed:  # Together, so a finished call never looks busy.
                    call._done, call._running = True, False
                    self._changed.notify_all()

        # Held until the wait, so nothing can come between the checks and the start.
        with self._changed:
            if writing and session._handoff is not None:
                return session._handoff
            refused = self._refusal(phase, session)
            if refused:
                # Another thread may be sending this attempt's handoff right now.
                call = phase.call if writing else None
                in_doubt = call is not None and call._session is session and not call._over
                return _report(phase, replace(refused, written=None if in_doubt else False), 0)
            call = Call(self._changed, session, seconds, self._generation)
            try:
                phase.call = call
                call._thread = Thread(target=run, name="memory-" + phase.name, daemon=True)
                call._thread.start()
                self._changed.wait_for(lambda: call._done or session._cancelled, call.remaining)
            except RuntimeError:  # No thread could be started, so nothing was called.
                call._outcome = _Outcome(State.DEGRADED, "unavailable")
            finally:  # Also when the worker itself is interrupted here.
                report = self._close(phase, session, call, writing)
        return report

    def _close(self, phase, session, call, writing):
        call._over = True
        call.cancellation.cancel()
        self._changed.notify_all()
        outcome = call._outcome
        if outcome is None:
            in_doubt = writing and call.calls > 0
            late = not call.remaining
            outcome = _Outcome(State.UNCERTAIN if in_doubt else State.DEGRADED,
                               "timeout" if late else "interrupted",
                               outage=True if late and call.calls else None,
                               written=None if in_doubt else False)
        if session._cancelled:  # Whatever this caused is no fault of the service.
            outcome = replace(outcome, state=State.CANCELLED, reason="cancelled",
                              outage=None, brief=None)
        if outcome.outage:
            phase.failures += 1
            wait = self.limits.cooldown_seconds * 2 ** min(phase.failures - 1, 20)
            phase.until = self._clock() + min(wait, self.limits.max_cooldown_seconds)
        elif outcome.outage is False:
            phase.failures = 0
        report = _report(phase, outcome, call.calls)
        if writing and report.written is not False:
            session._handoff = report
        return report

    def _learn(self, call, error):
        """Remember what holds for later calls, even if this one was already abandoned.
        Returns how long to wait before the next try."""
        if not isinstance(error, ClientError):
            return 0
        pause = error.retry_after
        known = type(pause) in (int, float) and pause > 0
        pause = min(pause, self.limits.max_cooldown_seconds) if known else 0
        with self._changed:
            if error.kind == "authentication" and call._generation == self._generation:
                self._revoked = True
            if pause:
                self._not_before = max(self._not_before, self._clock() + pause)
        return pause

    def _retrieve(self, session, call, retrieve):
        # After an outage a single probe is enough to see whether memory is back.
        tries = 1 if self._before.failures else self.limits.preflight_tries
        for number in range(tries):
            outcome = _ownership(session, call) or self._read(call, retrieve)
            if not outcome.retry or number + 1 == tries:
                break
            delay = self.limits.backoff_seconds * 2 ** number * random.uniform(0.5, 1)
            delay = max(delay, outcome.pause)
            with self._changed:
                if delay >= call.remaining:
                    break
                self._changed.wait_for(lambda: call._ended, delay)
                # Do not pile a new request on one that ignored its timeout.
                if call._ended or call._transfers:
                    break
        return outcome

    def _read(self, call, retrieve):
        if not call._start():
            return replace(_TIMEOUT, outage=True if call.calls else None)
        error, outcome = None, _FAILED
        try:
            brief = retrieve(call)
            if type(brief) is Brief and type(brief.status) is Status:
                outcome = _BRIEFS[brief.status]
                if brief.status in _USABLE:
                    return replace(outcome, brief=brief)
        except BaseException as caught:  # Contained, because its text may be private.
            error, outcome = caught, _explain(caught)
        heard, _ = call._seen()
        if not isinstance(error, ClientError) and heard is not None:
            error = heard
            outcome = _explain(error)
        return replace(outcome, pause=self._learn(call, error))

    def _deliver(self, session, call, handoff, approved):
        # Ownership comes last as well, because the lookup may outlast the lease.
        stop = (_ownership(session, call) or _approval(session, call, approved)
                or _ownership(session, call))
        if stop:
            return stop
        if not call._start():
            return replace(_TIMEOUT, outage=None)
        outcome = self._write(call, handoff)
        # Keep the result if this last check hangs.
        call._keep(outcome)
        after = _ownership(session, call)
        if after and after.state is State.SUPERSEDED:
            outcome = replace(outcome, state=after.state, reason=after.reason)
        return outcome

    def _write(self, call, handoff):
        answer = error = None
        try:
            answer = handoff(call)
        except BaseException as caught:
            error = caught
        if type(answer) is str and answer == "verified":
            return _Outcome(State.READY, "verified", outage=False, written=True)
        heard, unconfirmed = call._seen()
        cause = error if isinstance(error, ClientError) else heard or error
        self._learn(call, cause)
        if type(answer) is str and answer == "denied":
            revoked = isinstance(cause, ClientError) and cause.kind == "authentication"
            return replace(_KINDS["authentication"] if revoked else _DENIED, written=None)
        if cause is not None:
            outcome = _explain(cause)
        else:
            outcome = _Outcome(State.DEGRADED, "review" if type(answer) is str
                               and answer == "review" else "bad_answer")
        if not unconfirmed and _nothing_written(error):
            return outcome
        state = State.UNCERTAIN if outcome.state is State.DEGRADED else outcome.state
        return replace(outcome, state=state, written=None)


class Session:
    """The memory phases of one attempt."""

    def __init__(self, supervisor, attempt_id, owns):
        self.attempt_id = attempt_id
        self._supervisor, self._owns = supervisor, owns
        self._cancelled = False
        self._handoff = None  # The report, once a write landed or may have.

    def preflight(self, retrieve: Callable[[Call], Brief]) -> Report:
        """Get a brief before the task. Failed reads are retried within the limits."""
        owner = self._supervisor
        return owner._run(owner._before, self, owner.limits.preflight_seconds,
                          lambda call: owner._retrieve(self, call, retrieve))

    def postflight(self, handoff: Callable[[Call], str],
                   approved: Callable[[str], bool]) -> Report:
        """Hand off the result, calling `handoff` at most once.

        `approved(attempt_id)` is asked shortly before that and only True counts. After a write
        that landed or may have landed, this returns the same report without any call.
        """
        owner = self._supervisor
        return owner._run(owner._after, self, owner.limits.postflight_seconds,
                          lambda call: owner._deliver(self, call, handoff, approved))

    def cancel(self):
        """End a running phase now and refuse later ones. Safe from any thread. Once this
        returns, no new callback or request starts."""
        owner = self._supervisor
        with owner._changed:
            self._cancelled = True
            for phase in (owner._before, owner._after):
                if phase.call is not None and phase.call._session is self:
                    phase.call.cancellation.cancel()
            owner._changed.notify_all()


def _report(phase, outcome, calls):
    return Report(phase.name, outcome.state, outcome.reason, calls, outcome.written, outcome.brief)


def _ownership(session, call):
    """None while the attempt is current. Anything unclear stops the memory phase. An ended
    phase asks nothing, because `owns` may renew a lease."""
    if call._ended:
        return replace(_TIMEOUT, outage=True if call.calls else None)
    try:
        current = session._owns(session.attempt_id)
    except BaseException:
        return _Outcome(State.DEGRADED, "ownership_unknown")
    return None if current is True else _Outcome(State.SUPERSEDED, "superseded")


def _approval(session, call, approved):
    """None if the handoff is approved now. An ended phase asks nobody."""
    if call._ended:
        return replace(_TIMEOUT, outage=None)
    try:
        granted = approved(session.attempt_id) is True
    except BaseException:
        granted = False
    return None if granted else _Outcome(State.DENIED, "no_approval")


def _explain(error):
    if isinstance(error, ClientError):
        return _KINDS.get(error.kind, _FAILED)
    if isinstance(error, TimeoutError):
        return _TIMEOUT
    if isinstance(error, PermissionError):
        return _DENIED
    if isinstance(error, ConnectionError):
        return _UNAVAILABLE
    return _FAILED


def _nothing_written(error):
    """Only the hosted client proves this. It turns an append it cannot settle into
    `uncertain_write`. Any other operation proves nothing, as it may have followed an append."""
    if not isinstance(error, ClientError) or error.kind not in _KINDS:
        return False
    return error.kind in ("disabled", "configuration") or (
        error.kind != "uncertain_write" and error.operation in ("open", "note_append"))
