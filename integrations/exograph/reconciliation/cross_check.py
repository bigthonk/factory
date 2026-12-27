"""Opt-in local cross-check of the disposable worker append recovery workflow."""
import argparse
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Optional

from examples.exograph_retry_executor.executor import Diagnostic, Local
from examples.exograph_retry_executor.reader import checksum, require
from integrations.exograph.append import Approval, Snapshot
from providers.contract import strict_json
from workers.append_recovery import Attempt, Decision, Handoff
from workers.append_recovery.__main__ import (
    DEST, ENTRY, MARKED, PLACE, PLAIN, SCOPE, VAULT, WRITER, Trial, observations,
)


HOLD = Decision("hold")
WRITE_ID = re.compile(r"[0-9a-f]{12}\.[1-9][0-9]*")


@dataclass(frozen=True)
class Evidence:
    line: int
    line_id: str
    write_id: str

    @staticmethod
    def complete(answer):
        return (set(answer) == {"status", "line", "line_id", "write_id"}
                and type(answer["line"]) is int and answer["line"] > 0
                and type(answer["line_id"]) is str
                and re.fullmatch("[0-9a-f]{12}", answer["line_id"]) is not None
                and type(answer["write_id"]) is str
                and WRITE_ID.fullmatch(answer["write_id"]) is not None)

    def matches(self, answer):
        return (type(answer.get("line")) is int
                and answer == dict(status="matched", line=self.line,
                                   line_id=self.line_id, write_id=self.write_id))


@dataclass(frozen=True)
class Result:
    worker: str = "unavailable"
    cli: str = "unavailable"
    decision: Decision = HOLD
    exact_match: bool = False


@dataclass(frozen=True)
class Explanation:
    """Private labels only. Never retain inputs, exceptions or a retry condition."""
    reason: str
    needed: Optional[str]
    scope: str = "unknown"
    attribution: str = "unknown"
    occurrence: str = "unknown"
    condition: str = "unknown"

    def compared(self, result, answer):
        """Describe the joint decision after it has been made."""
        if result.decision != HOLD:
            return replace(self, reason="agreement", needed=None)
        # Keep attribution and multiplicity visible even when the CLI cannot
        # confirm an occurrence. A matching occurrence alone cannot prove authorship.
        if result.cli == "unresolved":
            return replace(self, reason="cli_unresolved", needed="conclusive_cli_check")
        if result.cli == "matched" and not Evidence.complete(answer):
            return replace(self, reason="incomplete_match", needed="complete_cli_occurrence")
        if ((result.cli == "matched" and self.occurrence == "none_new")
                or (result.cli == "unchanged" and self.condition == "changed")):
            return replace(self, reason="condition_disagreement", needed="same_condition_observation")
        if self.occurrence == "multiple_new":
            return replace(self, reason="ambiguous_writes", needed="unique_attempt_to_write_binding")
        if result.cli == "matched" and not result.exact_match:
            return replace(self, reason="occurrence_mismatch", needed="same_new_line_and_write")
        if self.attribution == "unmarked":
            return replace(self, reason="missing_markers", needed="attempt_and_evidence_for_write")
        if result.worker == "hold":
            return replace(self, reason="worker_hold", needed="worker_confirmation")
        # A marked write cannot confirm an originally unmarked request.
        return replace(self, reason="request_mismatch", needed="original_request_binding")


def _observed(before, prior, snapshot, fresh):
    additions = fresh[len(prior):]
    if not additions:
        occurrence, attribution = "none_new", "none_new"
    else:
        occurrence = "one_new"
        if len(additions) > 1:
            occurrence = "multiple_new"
        elif any(item.line_id == additions[0].line_id for item in prior):
            occurrence = "repeated_line_id"
        marked = len(snapshot.records)  # Capture excludes any prior marked records.
        attribution = ("unmarked", "one_marked", "multiple_marked")[min(marked, 2)]
    condition = "unchanged" if snapshot.checksum == before.checksum else "changed"
    return Explanation("cli_unavailable", "valid_cli_check", "matched",
                       attribution, occurrence, condition)


def _file_id(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _launch(local):
    root = local.home / "store"
    info = root.stat()
    return (local.binary, _file_id(local.binary), root, info.st_dev, info.st_ino,
            _file_id(root / "exograph.toml"))


class _AccessLost(ValueError):
    """An explicit missing grant, distinct from an unavailable status."""


def _identity(trial):
    status = trial.call(WRITER, "status", verbosity="detailed")
    server, author = status["server"], status["author"]
    require("error" not in status and server["identity_trust"] == "local"
            and server["chain"] == [WRITER] and author["actor"] == WRITER
            and author["origin"] == "record" and author["chain"] == [WRITER]
            and author["identity_trust"] == "local"
            and re.fullmatch("[0-9a-f]{8}", author["id"]))
    for grants in (server["vaults"], server["write_vaults"]):
        if VAULT not in grants:
            if type(grants) is list and all(type(item) is str for item in grants):
                raise _AccessLost
            raise ValueError
    return server, author


def _command(local, *args, request=b""):
    require(local.binary.is_absolute() and local.binary.is_file())
    return subprocess.run(
        [local.binary, "reconcile-append", *args], cwd=local.home,
        env={"HOME": str(local.home), "TMPDIR": str(local.home)},
        input=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=local.remaining())


def supported(local):
    try:
        help_text = _command(local, "--help")
        return (help_text.returncode == 0
                and b"reconcile-append capture|check FILE" in help_text.stdout)
    except (OSError, ValueError, subprocess.SubprocessError, TimeoutError):
        return False


class _InvalidAnswer(ValueError):
    """The command returned, but its output or exit status was unusable."""


def _reconcile(local, action, request):
    result = _command(local, action, "before", "--root", "store", "--as", WRITER,
                      request=request)
    try:
        answer = strict_json(result.stdout.decode())
    except ValueError:
        raise _InvalidAnswer from None
    if result.returncode == 1 and answer == {"status": "unresolved"}:
        return answer
    if result.returncode != 0 or type(answer) is not dict:
        raise _InvalidAnswer
    return answer


def _baseline(home):
    path = home / "before"
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077
            and info.st_nlink == 1 and 0 < info.st_size <= 150)
    return _file_id(path), path.read_bytes()


def _request(case, before):
    # Reproduce #288's unmarked duplicate control as well as its marked send.
    value = PLAIN if case == "prior_identical" else MARKED
    observation = dict(category="decision", text=value, provenance="stated",
                       unsourced="Synthetic fixture")
    return json.dumps(dict(PLACE, expected_checksum=before.checksum,
                           observations=[observation])).encode()


def _read(trial, author):
    """Derive worker records and physical evidence from the very same authorized read."""
    page = trial.call(WRITER, "read", **PLACE, verbosity="detailed", max_lines=2000)
    text = page["text"]
    loc = dict(PLACE, checksum=checksum(text.encode()))
    require(page["loc"] == loc and page["vaults"] == [VAULT]
            and page["truncated"] is False and page.get("cut", False) is False
            and "next" not in page and page["drift"] == [] and "error" not in page)
    rows = list(observations(text))
    require(rows and len(rows) == len(page["lines"]))
    evidence, records = [], []
    for (number, line, value, actor, stamp), row in zip(rows, page["lines"]):
        line_id = sha256(line[2:].encode()).hexdigest()[:12]
        write_id = row["write_id"]
        require(row["loc"] == dict(loc, lines=[number, number], line_id=line_id)
                and WRITE_ID.fullmatch(write_id)
                and actor == WRITER and stamp == author["id"] and row["author"] == author
                and row["category"] == "decision" and row["provenance"] == "stated"
                and row["unsourced"] == "Synthetic fixture" and row["sources"] == [])
        evidence.append(Evidence(number, line_id, write_id))
        if value == MARKED:
            records.append(ENTRY)
    require(len({item.write_id for item in evidence}) == len(rows))
    return Snapshot(DEST, loc["checksum"], tuple(records)), tuple(evidence)


class CrossCheck:
    """One approved synthetic delivery. Only send_once can submit it."""

    def __init__(self, trial, lookup):
        self.trial = trial
        self.local = trial.local
        self.handoff = Handoff(self.local.home / "ledger.sqlite", "sample/export", 7,
                               lookup, self, scope=SCOPE)
        self.ready = self.sent = False
        self.sends = 0
        self._detail = Explanation("not_captured", "original_baseline")

    def explain(self):
        """Return the latest private summary without probing or retrying."""
        return self._detail

    def capture(self):
        self.ready = False
        if self.sent:
            self._detail = Explanation("recapture_blocked", "original_delivery_outcome")
            return "hold"
        try:
            self._detail = Explanation("capability_unavailable", "capture_and_check_support")
            require(supported(self.local))
            self._detail = Explanation("approval_unconfirmed", "original_approval")
            approval = self.handoff.lookup(ENTRY.attempt)
            require(approval == Approval(DEST, ENTRY, True) and approval.approved is True)
            self._detail = Explanation("scope_unconfirmed", "original_scope")
            self.launch = _launch(self.local)
            self._detail = Explanation("access_unconfirmed", "same_caller_access")
            self.identity = _identity(self.trial)
            self._detail = Explanation("read_unavailable", "complete_authorized_read")
            before, self.prior = _read(self.trial, self.identity[-1])
            if before.records:
                self._detail = Explanation("markers_already_present", "prior_attempt_binding")
                return "hold"
            self.attempt = Attempt(SCOPE, before, ENTRY)
            self.request = _request(self.trial.case, before)
            self._detail = Explanation("cli_capture_unconfirmed", "successful_cli_capture")
            require(_reconcile(self.local, "capture", self.request) == {"status": "captured"})
            self._detail = Explanation("baseline_unavailable", "original_private_baseline")
            self.saved = _baseline(self.local.home)
            self.ready = True
            self._detail = Explanation("captured", "delivery_outcome")
        except _AccessLost:
            self._detail = Explanation("access_denied", "same_caller_access")
            return "hold"
        except Exception:
            # Diagnostics can contain restricted data. Never use a partial baseline.
            return "hold"
        return "captured"

    def _validate(self):
        # The worker can consume an exception and return hold. Record only the
        # failed check, discarding any previous observations if scope is lost.
        failure = Explanation("scope_unconfirmed", "original_scope")
        try:
            require(self.ready)
            if (self.trial.local is not self.local or _launch(self.local) != self.launch
                    or _request(self.trial.case, self.attempt.before) != self.request):
                failure = Explanation("scope_changed", "original_scope", "changed")
                raise ValueError
            failure = Explanation("baseline_unavailable", "original_private_baseline")
            if _baseline(self.local.home) != self.saved:
                failure = Explanation("stale_baseline", "original_private_baseline")
                raise ValueError
            failure = Explanation("access_unconfirmed", "same_caller_access")
            if _identity(self.trial) != self.identity:
                failure = Explanation("scope_changed", "original_scope", "changed")
                raise ValueError
        except _AccessLost:
            self._detail = Explanation("access_lost", "same_caller_access", "changed")
            raise
        except Exception:
            self._detail = failure
            raise

    def read(self, destination):
        require(destination == DEST)
        self._validate()
        self._detail = Explanation("read_unavailable", "complete_authorized_read")
        snapshot, evidence = _read(self.trial, self.identity[-1])
        if evidence[:len(self.prior)] != self.prior:
            self._detail = Explanation("prefix_changed", "intact_original_prefix")
            raise ValueError
        if self.sent:
            self._detail = _observed(self.attempt.before, self.prior, snapshot, evidence)
        else:
            self._detail = Explanation("send_unconfirmed", "original_send_condition")
        self.fresh = evidence
        return snapshot

    def append(self, destination, record, *, expected):
        require(self.ready and not self.sent and destination == DEST and record == ENTRY
                and expected == self.attempt.before.checksum and self.fresh == self.prior)
        self._validate()
        self.sent = True
        self._detail = Explanation("interrupted", "joint_recovery")
        if self.trial.case != "dropped":
            self.sends += 1
            self.local.command("call", "--root", "store", "--as", WRITER, "note_append",
                               self.request.decode(), discard=True)
        raise TimeoutError  # No receipt reaches either recovery path.

    def send_once(self):
        if not self.ready:
            return "hold"
        if self.sent:
            self._detail = Explanation("resend_blocked", "original_delivery_outcome")
            return "hold"
        self._detail = Explanation("worker_unavailable", "authorized_worker_read")
        status = self.handoff.send_once(self.attempt)
        return status if self.sent else "hold"

    def recover(self):
        if not self.sent:
            return Result()
        worker = "unavailable"
        self._detail = Explanation("worker_unavailable", "authorized_worker_read")
        try:
            self.fresh = ()
            decision = self.handoff.recover(self.attempt)
            worker = decision.status
            # No second principal or alternate read after an inaccessible worker read.
            require(self.fresh)
            self._validate()
            answer = _reconcile(self.local, "check", self.request)
            self._validate()
            exact = False
            if answer == {"status": "unchanged"}:
                agree = (decision == Decision("retry_original", self.attempt.before.checksum)
                         and self.fresh == self.prior)
            elif answer.get("status") == "matched":
                exact = (len(self.fresh) == len(self.prior) + 1
                         and self.fresh[-1].matches(answer))
                agree = (exact and decision == Decision("already_recorded")
                         and self.trial.case != "prior_identical")
            elif answer == {"status": "unresolved"}:
                agree = False
            else:
                raise _InvalidAnswer
            result = Result(worker, answer["status"], decision if agree else HOLD, exact)
            self._detail = self._detail.compared(result, answer)
            return result
        except _InvalidAnswer:
            self._detail = replace(self._detail, reason="invalid_cli_answer", needed="valid_cli_check")
            return Result(worker)
        except Exception:
            return Result(worker)


def run(binary, case):
    with TemporaryDirectory() as folder:
        local = Local(binary, Path(folder), monotonic() + 30, Diagnostic())
        if not supported(local):
            return dict(case=case, decision="hold", cli="unavailable", sends=0)
        trial = Trial(local, case)
        trial.write(WRITER, PLAIN, title="Trial")
        approvals = {ENTRY.attempt: Approval(DEST, ENTRY, True)}
        client = CrossCheck(trial, approvals.get)
        require(client.capture() == "captured" and client.send_once() == "review")
        result = client.recover()
        expected = {
            "lost_reply": Result("already_recorded", "matched", Decision("already_recorded"), True),
            "prior_identical": Result("hold", "matched", HOLD, True),
            "dropped": Result("retry_original", "unchanged",
                              Decision("retry_original", client.attempt.before.checksum)),
        }
        require(result == expected[case] and client.sends == int(case != "dropped"))
        # Only the disposable test observer inspects storage, after the decision.
        rows = [(PLAIN, WRITER)]
        if case != "dropped":
            rows.append((PLAIN if case == "prior_identical" else MARKED, WRITER))
        counts = trial.verify(rows)
        return dict(case=case, worker=result.worker, cli=result.cli,
                    decision=result.decision.status, sends=client.sends, **counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    binary = parser.parse_args().binary
    for case in ("lost_reply", "prior_identical", "dropped"):
        try:
            row = run(binary, case)
        except Exception:
            parser.exit(1, "Incomplete disposable trial. Hold for review.\n")
        print(json.dumps(row))
        if row["cli"] == "unavailable":
            parser.exit(1)


if __name__ == "__main__":
    main()
