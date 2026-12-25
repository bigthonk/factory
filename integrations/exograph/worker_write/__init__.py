"""Save a worker's handoff to shared memory after an operator approved exactly that content.

`Writer.preview` shows what would be saved and where. `Writer.commit` saves it if the
operator's latest decision approves the same thing. `postflight` runs both under the
supervisor of `workers.memory`. Nothing here decides about checks, review or merging.
"""
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from typing import Callable, Optional

from integrations.exograph.append import Approval, Coordinator, Record
from integrations.exograph.client.hosted import HostedClient
from integrations.exograph.client.model import ClientError, Conflict, Denied, Unavailable
from integrations.exograph.client.wire import Cancellation
from integrations.exograph.drafts import Status, draft
from integrations.exograph.policy import Context, Disposition, evaluate
from integrations.exograph.worker_write.record import (
    TEXT_LIMIT, build, handoff_key, note_path, sha256, text)
from integrations.exograph.worker_write.remote import Remote, WrongWorker, translated
from integrations.exograph.worker_write.settings import Settings, latest_decision
from integrations.exograph.worker_write.task import COMMIT, Task, propose
from workers.memory import Report, State


@dataclass(frozen=True)
class Outcome:
    """What happened to one handoff. For the operator, not for the worker."""
    status: str
    reasons: tuple = ()
    handoff: Optional[str] = None
    digest: Optional[str] = None  # Of the preview. An approval names it.
    author: Optional[str] = None  # Who the service says wrote the saved record.
    written: Optional[bool] = False  # None means that the record may have landed.
    preview: Optional[dict] = field(default=None, repr=False)
    related: tuple = field(default=(), repr=False)  # Saved records on the same topic.
    error: Optional[ClientError] = field(default=None, repr=False)

    def summary(self):
        """Fields that are safe to log. They hold no text from the worker or from memory."""
        return dict(status=self.status, reasons=list(self.reasons), handoff=self.handoff,
                    digest=self.digest, author=self.author, written=self.written)


@dataclass(frozen=True, repr=False)
class _Plan:
    """What can be known without the service."""
    task: Task
    key: str
    candidate: dict
    context: Context
    draft: dict


@dataclass(frozen=True, repr=False)
class _State:
    """The outcome if nothing were written now, and the record that may be."""
    outcome: Outcome
    record: Optional[Record] = None  # Set only while it is approved.


class Writer:
    """`current_revision()` returns the commit that the task's branch is at now. `connect`
    makes the hosted client from its settings and the worker's secret."""

    def __init__(self, settings: Settings, current_revision: Callable[[], str],
                 connect=HostedClient):
        self.settings, self.current_revision, self.connect = settings, current_revision, connect

    def preview(self, task, result, *, io=nullcontext, cancel=None) -> Outcome:
        """Show what an operator would approve. Only reads."""
        return self._run(task, result, io, cancel, False)

    def commit(self, task, result, *, io=nullcontext, cancel=None) -> Outcome:
        """Save the handoff if it is approved. A repeated call finds the same record."""
        return self._run(task, result, io, cancel, True)

    def decision(self, task):
        """The operator's latest decision about this attempt, or None."""
        return latest_decision(self.settings, handoff_key(asdict(task.attempt)))

    # Steps ---------------------------------------------------------------------------------

    def _run(self, task, result, io, cancel, writing):
        if not self.settings.enabled:
            return Outcome("disabled")
        plan = self._plan(task, result)
        if type(plan) is Outcome:
            return plan
        remote = None
        try:
            if writing and self.decision(task) is None:
                return Outcome("needs_approval", ("approval_required",), plan.key)
            self._revision()
            worker = self.settings.workers[task.attempt.actor]
            remote = Remote(self.connect(self.settings.client, worker.secret), worker,
                            task.attempt.repository, task.issue, io, cancel)
            remote.open()
            state = self._state(plan, remote)
            if not writing or state.record is None:
                return state.outcome
            return self._write(plan, remote, state)
        except WrongWorker as error:
            return Outcome("denied", (str(error),), plan.key)
        except ClientError as error:
            refused = error.kind in ("authentication", "denied")
            return Outcome("denied" if refused else "unavailable", (error.reason,), plan.key,
                           error=error)
        except TimeoutError:
            return Outcome("unavailable", ("memory_phase_over",), plan.key)
        except (OSError, ValueError):  # Unreadable decisions, records or revision.
            return Outcome("unavailable", ("unreadable_state",), plan.key)
        finally:
            if remote is not None:
                remote.close()

    def _plan(self, task, result):
        attempt = task.attempt
        key = handoff_key(asdict(attempt))
        worker = self.settings.workers.get(attempt.actor)
        if worker is None or attempt.repository not in worker.repositories:
            return Outcome("denied", ("worker_not_configured",), key)
        try:
            proposal = draft(result, attempt, task.events, task.records)
        except ValueError:  # `load_task` leaves only what needs the whole event history.
            return Outcome("rejected", ("invalid_task",), key)
        if proposal.status is Status.NO_RECORD:
            return Outcome("no_record", proposal.reasons, key)
        if proposal.sidecar is None:
            return Outcome("rejected", proposal.reasons, key)
        directory = "repositories/%s/issues" % attempt.repository
        candidate, sources = propose(proposal.sidecar, task, worker.vault,
                                     note_path(attempt.repository, task.issue))
        context = Context(
            attempt.repository, attempt.issue, attempt.run, attempt.attempt, attempt.revision,
            attempt.actor, worker.vault, directory, self.settings.owners,
            self.settings.approvers, sources)
        # Refuse secrets and false claims before anything contacts the service.
        verdict = evaluate(candidate, context, [])
        if verdict.disposition is Disposition.REJECT:
            return Outcome("rejected", verdict.reasons, key)
        shown = asdict(proposal)
        return _Plan(task, key, candidate, context,
                     dict(reasons=list(shown["reasons"]), sidecar=shown["sidecar"]))

    def _state(self, plan, remote):
        """Compare the handoff with the vault, the operator's decision and the revision, all
        as they are now."""
        _, here = remote.saved()
        mine = [saved for saved in here if saved.key == plan.key]
        candidate, history, related = dict(plan.candidate), [], ()
        if mine:
            # It was compared with the records of its time. Later ones do not change it.
            candidate["disagrees_with"] = mine[0].candidate["disagrees_with"]
        else:
            others = [saved for saved in (*here, *remote.elsewhere())
                      if saved.candidate["topic"] == candidate["topic"]]
            history = [saved.history() for saved in others]
            candidate["disagrees_with"] = sorted({
                entry["id"] for entry in history if entry["finding"] != candidate["finding"]})
            related = tuple(dict(id=entry["id"], **{name: saved.candidate[name] for name in (
                "issue", "attempt", "recorded_by", "author", "kind", "finding")})
                for entry, saved in zip(history, others))

        preview = self._preview(plan, candidate)
        digest = sha256(preview)
        saved = build(candidate, digest)
        outcome = Outcome("", (), plan.key, digest, preview=preview, related=related)
        remote.outgoing = {saved.record.attempt: saved}
        decision, revision = self.decision(plan.task), self._revision()
        if mine:
            if [found.record for found in mine] != [saved.record]:
                # Never add a second version, and never touch the first.
                return _State(replace(outcome, status="unresolved", written=None,
                                      reasons=("saved_with_other_content",)))
            outcome = replace(outcome, written=True, author=saved.record.author)
            if (decision is None or decision["decision"] != "approve"
                    or decision["digest"] != digest
                    or decision["approver"] not in self.settings.approvers):
                return _State(replace(outcome, status="saved",
                                      reasons=("approval_withdrawn",)))
            return _State(replace(outcome, status="saved"), saved.record)

        if len(text(saved)) > TEXT_LIMIT:
            return _State(replace(outcome, status="rejected", reasons=("record_too_large",)))
        verdict = evaluate(candidate, replace(plan.context, revision=revision), history,
                           _approval(decision, digest, sha256(candidate)))
        status = {Disposition.APPROVE: "approved", Disposition.SKIP: "duplicate",
                  Disposition.REJECT: "rejected"}.get(verdict.disposition, "needs_approval")
        outcome = replace(outcome, status=status, reasons=verdict.reasons)
        return _State(outcome, saved.record if status == "approved" else None)

    def _revision(self):
        try:
            revision = self.current_revision()
        except Exception:  # The launcher's function may raise anything.
            revision = None
        if type(revision) is not str or not COMMIT.fullmatch(revision):
            raise ValueError("expected a full commit ID")
        return revision

    def _preview(self, plan, candidate):
        """Everything an approval covers. Changing any of it changes the digest."""
        sidecar = plan.draft["sidecar"]
        return dict(
            version=1, handoff=plan.key, identity=candidate["recorded_by"],
            revision=candidate["revision"],
            destination=dict(server=self.settings.client.endpoint, vault=candidate["vault"],
                             note=candidate["path"]),
            content=candidate, draft=plan.draft,
            not_saved=["outcome"] + [name for name in ("failed", "rejected") if sidecar[name]])

    def _write(self, plan, remote, state):
        latest = [state]

        def lookup(attempt):
            """Ask everything again, because this runs right before each append."""
            with translated():
                latest[0] = self._state(plan, remote)
            if latest[0].outcome.status == "unresolved":
                raise ValueError("another record has this handoff's key")
            if latest[0].record is None:
                return None
            return Approval(remote.destination, latest[0].record, True)

        coordinator = Coordinator(self.settings.journal, remote.repository, lookup, remote)
        answer = coordinator.commit("team", remote.issue, state.record)
        outcome = replace(state.outcome, preview=None, related=())
        if answer == "verified":
            return replace(outcome, status="saved", reasons=(), written=True,
                           author=state.record.author)
        now = latest[0]
        if now.record is None or now.outcome.status == "unresolved":
            # The decision, the revision or the vault changed on the way.
            if remote.in_doubt and not now.outcome.written:
                return replace(outcome, status="unresolved", reasons=now.outcome.reasons,
                               written=None)
            return now.outcome
        reason = remote.error.reason if remote.error else "not_confirmed"
        written = None if answer == "review" or remote.in_doubt else outcome.written
        return replace(outcome, status="denied" if answer == "denied" else "unresolved",
                       reasons=(reason,), written=written, error=remote.error)


def _approval(decision, digest, content_digest):
    """The operator approved a preview, and the policy checks the content inside it."""
    if decision is None:
        return None
    matches = decision["digest"] == digest
    return dict(version=1, id="approval-" + digest[:32], approver=decision["approver"],
                decision=decision["decision"], digest=content_digest if matches else "0" * 64)


def postflight(session, writer: Writer, task: Task, result, notify: Callable[[Outcome], None]):
    """Hand off one finished attempt within the limits of a `workers.memory` session.

    Without an approval this only prepares a preview. `notify` gets the outcome for the
    operator. The returned `Report` says whether the attempt itself is still current, and is
    no reason to pass or fail it. The worker gets neither, and no way to try again.
    """
    seen, over = [], Cancellation()

    def approved(attempt_id):
        if attempt_id != task.attempt.attempt:
            seen.append(Outcome("denied", ("other_attempt",)))
            return False
        try:
            decision = writer.decision(task)
        except (OSError, ValueError):
            seen.append(Outcome("unavailable", ("unreadable_state",),
                                handoff_key(asdict(task.attempt))))
            return False
        if decision is not None and decision["decision"] == "approve":
            return True
        seen.append(writer.preview(task, result, cancel=over))
        return False

    def handoff(call):
        outcome = writer.commit(task, result, io=call.io, cancel=call.cancellation)
        seen.append(outcome)
        if outcome.status == "saved":
            return "verified"
        if outcome.written is None:
            return "review"
        # The supervisor takes this form as proof that nothing was written.
        error = outcome.error
        if error is not None:
            raise type(error)(error.reason, "open", error.http_status, error.retry_after)
        if outcome.status == "unavailable":
            raise Unavailable("timeout", "open")
        if outcome.status in ("needs_approval", "rejected", "denied"):
            raise Denied("refused", "open")  # Not permitted. The credential itself is fine.
        raise Conflict("stale_checksum", "open")  # The vault already has it.

    if writer.settings.enabled:
        try:
            report = session.postflight(handoff, approved)
            known = list(seen)
        finally:
            over.cancel()  # Nobody waits for a preview that is still being prepared.
        status = {None: "unresolved", True: "saved", False: "not_attempted"}[report.written]
        outcome = Outcome(status, (report.reason,), handoff_key(asdict(task.attempt)),
                          written=report.written)
        # A phase that ran out of time cancels its requests, and what the callback makes of
        # that says less than the report.
        if known and not (report.written is None and known[-1].written is False):
            outcome = known[-1]
    else:
        report = Report("postflight", State.DISABLED, "disabled", 0)
        outcome = Outcome("disabled")
    try:
        notify(outcome)
    except Exception:  # A broken notification must not stop the task either.
        pass
    return report
