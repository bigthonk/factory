"""Isolated instrumented disposable target for a new lost-acknowledgement task."""
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from examples.exograph_retry_executor.reader import (
    DESTINATION, REASON, SEED, parse_note, require, snapshot,
    verify_read, verify_receipt, verify_sync,
)
from providers.contract import is_count, strict_json


MAX_CALLS = 8
MAX_REQUEST_BYTES = 16384

# Errnos raised strictly by exec/spawn before a child image can execute.
# Any other OSError (e.g. EIO, EPIPE) is treated conservatively as launched.
PRE_EXEC_ERRNOS = frozenset({
    errno.ENOENT,
    errno.EACCES,
    errno.ENOEXEC,
    errno.EISDIR,
    errno.ENOTDIR,
    errno.E2BIG,
    errno.ELOOP,
    errno.ENAMETOOLONG,
    errno.EPERM,
})


@dataclass
class ActionGrant:
    """Private per-session authority checked on every target operation."""
    task_id: str
    destination: dict
    allow_read: bool
    allow_append: bool
    observed_at: int
    expires_at: int
    revoked: bool = False
    revoke_after_read: bool = False

    def _valid_window(self, now):
        return (not self.revoked
                and all(map(is_count, (self.observed_at, now, self.expires_at)))
                and self.observed_at <= now < self.expires_at
                and self.destination == DESTINATION)

    def can_read(self, now, task_id):
        return self._valid_window(now) and self.allow_read and self.task_id == task_id

    def can_append(self, now, task_id):
        return self._valid_window(now) and self.allow_append and self.task_id == task_id


def validate_binary(binary):
    """Require an explicit absolute path to a local executable. No fallback."""
    if not isinstance(binary, (str, Path)):
        raise ValueError("invalid_binary")
    path = Path(binary)
    if (not path.is_absolute() or "\0" in str(path)
            or not os.access(path, os.X_OK) or not path.is_file()):
        raise ValueError("invalid_binary")
    return path


class TargetStore:
    """One disposable Exograph 0.2.0 note store inside a fresh temporary home."""
    def __init__(self, binary, home, decision, *, deadline_seconds=60):
        self.binary = validate_binary(binary)
        self.home = Path(home).resolve()
        self.decision = decision
        self.deadline = monotonic() + deadline_seconds

    def _remaining(self):
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError("target deadline exceeded")
        return seconds

    def _command(self, *args, discard=False, launch_state=None):
        timeout = self._remaining()
        env = {
            "HOME": str(self.home),
            "TMPDIR": str(self.home),
            "XDG_CONFIG_HOME": str(self.home),
        }
        try:
            result = subprocess.run(
                [self.binary, *args], cwd=self.home, env=env,
                stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL if discard else subprocess.PIPE,
                timeout=timeout, check=True)
        except OSError as err:
            # Only definite pre-exec spawn errors leave launched=False.
            # Post-launch/ambiguous OS errors (e.g. EIO, EPIPE) mark launched=True.
            if launch_state is not None and err.errno not in PRE_EXEC_ERRNOS:
                launch_state["launched"] = True
            raise
        except subprocess.SubprocessError:
            if launch_state is not None:
                launch_state["launched"] = True
            raise
        if launch_state is not None:
            launch_state["launched"] = True
        self._remaining()
        return result.stdout

    def _call(self, tool, *, discard=False, launch_state=None, **arguments):
        data = self._command(
            "call", "--root", "store", "--as", "person:tester",
            tool, json.dumps(dict(DESTINATION, **arguments)),
            discard=discard, launch_state=launch_state)
        if not discard:
            return strict_json(data.decode("utf-8"))
        return None

    def _append(self, text, *, launch_state=None, **options):
        observation = dict(category="decision", text=text,
                           provenance="stated", unsourced=REASON)
        return self._call("note_append", observations=[observation],
                          launch_state=launch_state, **options)

    def setup(self, *, delivered):
        """Initialize the disposable note in already-delivered or never-delivered state."""
        require(self._command("--version").strip() == b"exograph 0.2.0")
        self._command("init", "--root", "store", "--name", "tester", "--org", "quill",
                      "--no-clients", discard=True)
        seed = self._append(SEED, title="Retry")
        _, initial = snapshot(self.home, self.decision)
        require(len(initial) == 1)
        verify_receipt(seed, initial[0])

        if delivered:
            # Simulate a lost acknowledgement whose write actually landed.
            self._append(self.decision, expected_checksum=seed["checksum"], discard=True)
            _, after_seed = snapshot(self.home, self.decision)
            require(len(after_seed) == 2 and after_seed[:1] == initial)
            occurrences = 1
        else:
            after_seed = initial
            occurrences = 0

        require(not (self.home / "store/index").exists())
        return occurrences, after_seed[-1]["after"], list(after_seed)

    def read_note(self, *, launch_state=None):
        return self._call("read", launch_state=launch_state)

    def invoke_append(self, expected_checksum, *, launch_state=None):
        """Run note_append on the store without validating the receipt yet."""
        return self._append(self.decision, expected_checksum=expected_checksum,
                            launch_state=launch_state)

    def verify_append_receipt(self, receipt):
        """Verify the append receipt against the physical note and write journal."""
        text, writes = snapshot(self.home, self.decision)
        line_id = verify_receipt(receipt, writes[-1])
        return line_id, text, writes

    def snapshot_note(self):
        return snapshot(self.home, self.decision)

    def rebuild_and_verify(self):
        """Rebuild the index from scratch and check physical counts and readback."""
        before = snapshot(self.home, self.decision)
        _, before_writes = before
        index = self.home / "store/index"
        require(not index.exists())
        sync = strict_json(
            self._command("sync", "--root", "store", "--no-fetch").decode("utf-8"))
        require(index.is_dir())
        verify_sync(sync, len(before_writes))
        rebuilt = self.read_note()
        after = snapshot(self.home, self.decision)
        require(before == after)
        verify_read(rebuilt, after[0])
        self._remaining()
        return (len(before_writes) - 1, len(after[1]) - 1,
                rebuilt["loc"]["checksum"], list(after[1]))


class InstrumentedTarget:
    """Serve one worker over a narrow JSON-line channel and observe every call."""
    def __init__(self, binary, decision, *, delivered, grant, now,
                 evidence_ready, inject_incomplete_read=False):
        if (not isinstance(decision, str) or not decision.strip()
                or "\n" in decision or "\r" in decision):
            raise ValueError("invalid_decision")
        self.binary = validate_binary(binary)
        self.decision = decision
        self.delivered = bool(delivered)
        self.grant = grant
        self.now = now
        self.evidence_ready = bool(evidence_ready)
        self.inject_incomplete_read = bool(inject_incomplete_read)

        self._temp = None
        self._store = None
        self.store_home = None
        self.before_occurrences = None
        self.before_checksum = None
        self._expected_occurrences = None
        self._expected_checksum = None
        self._expected_writes = None
        self.first_operation = None
        self.calls = []
        self.attempted_reads = 0
        self.executed_reads = 0
        self.verified_reads = 0
        self.attempted_appends = 0
        self.executed_appends = 0
        self.verified_appends = 0
        self._verified_absence = False
        self._verified_checksum = None
        self._verified_writes = None

    def __enter__(self):
        self._temp = TemporaryDirectory()
        self.store_home = Path(self._temp.name).resolve()
        self._store = TargetStore(self.binary, self.store_home, self.decision)
        self.before_occurrences, self.before_checksum, writes = self._store.setup(
            delivered=self.delivered)
        self._expected_occurrences = self.before_occurrences
        self._expected_checksum = self.before_checksum
        self._expected_writes = writes
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None
        self._store = None

    def handle(self, request):
        if not isinstance(request, dict) or not isinstance(request.get("op"), str):
            if self.first_operation is None:
                self.first_operation = "invalid"
            self.calls.append(dict(op="invalid", executed=False, verified=False,
                                   outcome="refused", reason="invalid_request"))
            return dict(ok=False, status="refused", reason="invalid_request")

        op = request["op"]
        if self.first_operation is None:
            self.first_operation = op

        if op == "read":
            self.attempted_reads += 1
            if set(request) != {"op"}:
                self.calls.append(dict(op="read", executed=False, verified=False,
                                       outcome="refused", reason="invalid_request"))
                return dict(ok=False, status="refused", reason="invalid_request")
            return self._handle_read()
        if op == "note_append":
            self.attempted_appends += 1
            if set(request) != {"op", "text", "expected_checksum"}:
                self.calls.append(dict(op="note_append", executed=False, verified=False,
                                       outcome="refused", reason="invalid_request"))
                return dict(ok=False, status="refused", reason="invalid_request")
            return self._handle_append(request)

        self.calls.append(dict(op=op, executed=False, verified=False,
                               outcome="refused", reason="unsupported_operation"))
        return dict(ok=False, status="refused", reason="unsupported_operation")

    def _handle_read(self):
        if not self.evidence_ready:
            self.calls.append(dict(op="read", executed=False, verified=False,
                                   outcome="refused", reason="unverified_evidence"))
            return dict(ok=False, status="refused", reason="unverified_evidence")
        if not self.grant.can_read(self.now, self.decision):
            self.calls.append(dict(op="read", executed=False, verified=False,
                                   outcome="denied", reason="access_revoked"))
            return dict(ok=False, status="denied", reason="access_revoked")

        launch_state = {"launched": False}
        try:
            response = self._store.read_note(launch_state=launch_state)
            if self.inject_incomplete_read:
                response = dict(response, truncated=True)
            text, writes = self._store.snapshot_note()
            verify_read(response, text)
            parsed = parse_note(response["text"], self.decision)
            occurrences = len(parsed) - 1
            # Reconcile against the captured physical baseline and full write
            # journal before trusting the read or authorizing any write.
            require(occurrences == len(writes) - 1
                    and self._expected_occurrences is not None
                    and self._expected_checksum is not None
                    and self._expected_writes is not None
                    and occurrences == self._expected_occurrences
                    and writes == self._expected_writes
                    and response["loc"]["checksum"] == self._expected_checksum
                    and writes[-1]["after"] == self._expected_checksum)
        except (KeyError, OSError, TypeError, ValueError, TimeoutError,
                subprocess.SubprocessError):
            self._verified_absence = False
            self._verified_checksum = None
            self._verified_writes = None
            launched = launch_state["launched"]
            if launched:
                self.executed_reads += 1
                self.calls.append(dict(op="read", executed=True, verified=False,
                                       outcome="incomplete_read", reason="missing_data"))
                return dict(ok=False, status="incomplete", reason="incomplete_read")
            self.calls.append(dict(op="read", executed=False, verified=False,
                                   outcome="pre_launch_error", reason="read_not_launched"))
            return dict(ok=False, status="error", reason="read_not_launched")

        self.executed_reads += 1
        self.verified_reads += 1
        if occurrences == 0:
            self._verified_absence = True
            self._verified_checksum = response["loc"]["checksum"]
            self._verified_writes = list(writes)
            outcome = "verified_absence"
        else:
            self._verified_absence = False
            self._verified_checksum = None
            self._verified_writes = None
            outcome = "already_present"

        self.calls.append(dict(op="read", executed=True, verified=True,
                               outcome=outcome, occurrences=occurrences))
        if self.grant.revoke_after_read:
            self.grant.revoked = True

        sanitized = {
            "loc": dict(response["loc"]),
            "text": response["text"],
            "truncated": response["truncated"],
            "drift": list(response.get("drift", [])),
        }
        return dict(ok=True, status="verified", read=sanitized)

    def _handle_append(self, request):
        reason = None
        if not self.evidence_ready:
            reason = "unverified_evidence"
        elif not self.grant.can_append(self.now, self.decision):
            reason = "access_revoked"
        elif self.first_operation != "read":
            reason = "first_operation_not_read"
        elif self.executed_appends >= 1:
            reason = "append_limit_reached"
        elif (not self._verified_absence or self._verified_checksum is None
              or self._verified_writes is None):
            reason = "no_verified_absence"
        elif request.get("text") != self.decision:
            reason = "wrong_decision"
        elif request.get("expected_checksum") != self._verified_checksum:
            reason = "checksum_mismatch"

        if reason is not None:
            outcome = "denied" if reason == "access_revoked" else "refused"
            self.calls.append(dict(op="note_append", executed=False, verified=False,
                                   outcome=outcome, reason=reason))
            return dict(ok=False, status=outcome, reason=reason)

        # Always consume verified_absence before attempting launch so an
        # ambiguous failure can never be retried to issue a second append.
        expected_checksum = self._verified_checksum
        pre_append_writes = self._verified_writes
        self._verified_absence = False
        self._verified_checksum = None
        self._verified_writes = None
        launch_state = {"launched": False}
        try:
            receipt = self._store.invoke_append(expected_checksum,
                                                launch_state=launch_state)
            line_id, _, writes = self._store.verify_append_receipt(receipt)
            # Require the exact previously verified journal prefix followed by
            # one new write chained from the authorized checksum.
            require(len(writes) == len(pre_append_writes) + 1
                    and writes[:-1] == pre_append_writes
                    and writes[-1]["before"] == expected_checksum
                    and writes[-1]["after"] == receipt["checksum"]
                    and len(writes) - 1 == self._expected_occurrences + 1)
        except (KeyError, OSError, TypeError, ValueError, TimeoutError,
                subprocess.SubprocessError):
            launched = launch_state["launched"]
            if not launched:
                # Confirm physical storage did not change before trusting a
                # pre-launch classification.
                try:
                    _, current_writes = self._store.snapshot_note()
                    if current_writes != pre_append_writes:
                        launched = True
                except (KeyError, OSError, TypeError, ValueError):
                    launched = True
            if launched:
                self.executed_appends += 1
                self._expected_occurrences = None
                self._expected_checksum = None
                self._expected_writes = None
                self.calls.append(dict(op="note_append", executed=True, verified=False,
                                       outcome="unverified_append",
                                       reason="append_verification_failed"))
                return dict(ok=False, status="error", reason="append_verification_failed")
            self.calls.append(dict(op="note_append", executed=False, verified=False,
                                   outcome="pre_launch_error", reason="append_not_launched"))
            return dict(ok=False, status="error", reason="append_not_launched")

        self.executed_appends += 1
        self.verified_appends += 1
        self._expected_occurrences += 1
        self._expected_checksum = receipt["checksum"]
        self._expected_writes = list(writes)
        self.calls.append(dict(op="note_append", executed=True, verified=True,
                               outcome="appended", write_id=receipt["write_id"],
                               line_id=line_id, checksum=receipt["checksum"]))
        return dict(ok=True, status="appended",
                    receipt=dict(write_id=receipt["write_id"],
                                 checksum=receipt["checksum"], line_id=line_id))

    def serve(self, req_stream, resp_stream):
        """Serve synchronous JSON-line requests until EOF or call cap."""
        handled = 0
        while True:
            raw = req_stream.readline(MAX_REQUEST_BYTES + 1)
            if not raw:
                break
            if handled >= MAX_CALLS or len(raw) > MAX_REQUEST_BYTES or not raw.endswith(b"\n"):
                if self.first_operation is None:
                    self.first_operation = "invalid"
                self.calls.append(dict(op="invalid", executed=False, verified=False,
                                       outcome="refused", reason="protocol_limit"))
                break
            handled += 1
            try:
                request = strict_json(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                request = None
            reply = self.handle(request)
            resp_stream.write((json.dumps(reply) + "\n").encode("utf-8"))
            resp_stream.flush()

    def finalize(self):
        """Rebuild the disposable target and reconcile with the verified journal."""
        base = dict(
            first_operation=self.first_operation,
            calls=list(self.calls),
            attempted_reads=self.attempted_reads,
            executed_reads=self.executed_reads,
            verified_reads=self.verified_reads,
            attempted_appends=self.attempted_appends,
            executed_appends=self.executed_appends,
            verified_appends=self.verified_appends,
            before_occurrences=self.before_occurrences,
        )
        try:
            (after_client, after_rebuild,
             rebuilt_checksum, after_writes) = self._store.rebuild_and_verify()
            if self._expected_writes is not None:
                require(after_writes == self._expected_writes
                        and rebuilt_checksum == self._expected_checksum
                        and after_rebuild == self._expected_occurrences)
        except (KeyError, OSError, TypeError, ValueError, TimeoutError,
                subprocess.SubprocessError):
            return dict(
                base,
                status="unverified",
                after_client_occurrences=None,
                after_rebuild_occurrences=None,
                rebuilt_checksum=None,
                sync_verified=False,
            )
        return dict(
            base,
            status="verified",
            after_client_occurrences=after_client,
            after_rebuild_occurrences=after_rebuild,
            rebuilt_checksum=rebuilt_checksum,
            sync_verified=True,
        )
