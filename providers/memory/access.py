"""Open, use and tear down one attempt's access to memory.

`connect(endpoint, secret)` returns a session with `info()`, `search`, `read`,
`links`, `append` and `close()`. `append` raises `Rejected` only when the server
refused before changing anything. Any other error leaves the result unclear.
The secret is cleared before `close()`, which may block and cannot use it. This
module has no network client of its own.
"""
import hashlib
import json
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional, Tuple

from providers.memory import launch
from providers.memory.matrix import Host, choose_path
from providers.memory.settings import (
    Attempt,
    Fingerprints,
    MemoryConfig,
    Problem,
    Rejected,
    check_lifetime,
    is_time,
    resolve_secret,
)

BRIEF_BYTES = 16 * 1024
PROPOSAL_BYTES = 16 * 1024
APPROVER = re.compile(r"person:[a-z0-9][a-z0-9._-]*")

# Every adapter in this process uses this one, so a credential that one of them
# received is recognized by all the others, whatever their mode or settings.
ISSUED = Fingerprints()


@dataclass(frozen=True)
class SessionInfo:
    """Who the server says the credential is, and which vaults it reaches."""

    chain: Tuple[str, ...]
    trust: str
    vaults: Tuple[str, ...]
    write_vaults: Tuple[str, ...]

    def __post_init__(self):
        for names in (self.chain, self.vaults, self.write_vaults):
            if not isinstance(names, tuple) or not all(isinstance(name, str) for name in names):
                raise ValueError("a session must report tuples of names")


@dataclass(frozen=True)
class Proposal:
    """A write that an operator can approve. The attempt is a claim beside the identity."""

    endpoint: str
    identity: str
    vault: str
    attempt: Attempt
    note: str
    lines: Tuple[str, ...]

    def __post_init__(self):
        if not isinstance(self.lines, tuple) or not self.lines:
            raise ValueError("a proposal needs a tuple of lines")
        texts = (self.note,) + self.lines
        if not all(isinstance(text, str) and text.strip() for text in texts):
            raise ValueError("a proposal needs a note and nonblank lines")
        if sum(len(text.encode("utf-8", "replace")) for text in texts) > PROPOSAL_BYTES:
            raise ValueError("the proposal is too large")

    @property
    def texts(self):
        """Everything an approver or server would see, for the credential check."""
        target = (self.endpoint, self.identity, self.vault, self.note)
        return target + self.lines + tuple(asdict(self.attempt).values())

    @property
    def digest(self):
        text = json.dumps(asdict(self), sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(text.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Approval:
    digest: str
    approver: str
    expires_at: float


@dataclass(frozen=True)
class WriteResult:
    status: str  # written, pending, not_written or uncertain
    reason: Optional[str] = None


class Reader:
    """Retrieval calls only, always against the configured vault."""

    def __init__(self, session, vault):
        self._session, self._vault = session, vault

    def search(self, query):
        return self._session.search(vault=self._vault, query=query)

    def read(self, note):
        return self._session.read(vault=self._vault, note=note)

    def links(self, note):
        return self._session.links(vault=self._vault, note=note)


class MemoryAdapter:
    """Creates one independent `Access` per attempt.

    `broker(secret_ref)` returns a `Secret` or None. `retrieve(reader, attempt)`
    returns the brief as text. `approve(proposal)` returns an `Approval` or None
    and belongs to the operator, never to a worker.
    """

    def __init__(self, config, broker, connect, retrieve, approve=None, clock=time.time, system="/"):
        if type(config) is not MemoryConfig:
            raise TypeError("config must be a MemoryConfig")
        self.config, self.broker, self.connect = config, broker, connect
        self.retrieve, self.approve, self.clock = retrieve, approve, clock
        self.system = system
        self._live, self._lock, self._closed = {}, threading.Lock(), False
        self._sent = set()  # kept when an attempt is closed and opened again
        self._issued = ISSUED

    def open(self, attempt, checkout, home, host=Host()):
        if type(attempt) is not Attempt or self._issued.found_in(*asdict(attempt).values()):
            raise ValueError("attempt must be an Attempt that holds no memory credential")
        access = Access(self, attempt)
        with self._lock:
            if self._closed:
                raise RuntimeError("the memory adapter is closed")
            if attempt.id in self._live:
                raise ValueError("this attempt already has memory access")
            self._live[attempt.id] = access
        try:
            access._start(checkout, home, host)
        except BaseException:
            access.close()
            raise
        return access

    def cancel(self, attempt_id):
        """Stop one attempt, including one still opening. False if it is not live."""
        with self._lock:
            access = self._live.get(attempt_id)
        return access is not None and access._stop("cancelled")

    def close(self):
        with self._lock:
            self._closed, live = True, list(self._live.values())
        # Every credential first, because closing one session may block.
        for access in [access for access in live if access._revoke("cancelled")]:
            access._hang_up()

    def build_environment(self, ambient, pass_names=()):
        """For builds and tests that Factory starts. Never holds a memory credential."""
        if launch.TOKEN_VARIABLE in pass_names:
            raise ValueError("a build cannot have the memory credential")
        return self._without_credentials(launch.base_environment(ambient, pass_names))

    def _without_credentials(self, environment):
        if self._issued.found_in(*environment, *environment.values()):
            raise ValueError("a variable already holds a memory credential")
        return environment

    def _forget(self, access):
        with self._lock:
            if self._live.get(access.attempt.id) is access:
                del self._live[access.attempt.id]


class Access:
    """State is `opening`, then one of these until it is closed.

    ready      memory is available on `path`, either `direct` or `handoff`
    disabled   the operator turned memory off
    degraded   memory failed for `reason`; the worker can run without it
    refused    the client could load a server Factory did not name; do not start it
    cancelled  the attempt was cancelled
    """

    def __init__(self, adapter, attempt):
        self._adapter, self.attempt = adapter, attempt
        self._config = adapter.config  # fixed here, whatever the adapter is given later
        self.state, self.reason = "opening", None
        self.path, self.path_reasons = "none", ()
        self.verified = False  # the server confirmed the configured identity
        self.found = ()  # files behind `personal_server_configured`
        self._arguments, self._settings, self._brief = (), {}, None
        self._secret = None  # for a direct client, until this closes
        self._lent = self._session = None  # only while Factory itself is connected
        self._closed, self._home = False, None
        self._lock = threading.Lock()  # guards the fields above, never held during a call
        self._turn = threading.Lock()  # one session at a time

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        """Drop the credential and session. Safe to call twice and from any thread."""
        self._stop(None)

    def _stop(self, state):
        if not self._revoke(state):
            return False
        self._hang_up()
        return True

    def _revoke(self, state):
        """End access and clear its credentials, without waiting for a callback."""
        with self._lock:
            if self._closed:
                return False
            self._closed = True
            if state:
                self.state, self.reason, self._brief = state, state, None
            for secret in (self._secret, self._lent):
                if secret:
                    secret.clear()  # also useless to a callback that is still running
            self._secret = self._lent = None
        return True

    def _hang_up(self):
        """Close the session, which may block, and free the attempt's name."""
        with self._lock:
            session, self._session = self._session, None
        _close_quietly(session)
        self._adapter._forget(self)

    def _settle(self, state, reason=None, path="none"):
        with self._lock:
            if not self._closed:
                self.state, self.reason, self.path = state, reason, path

    def _start(self, checkout, home, host):
        config, provider = self._config, self.attempt.provider
        self._arguments, self._settings = launch.isolation(provider)
        # Absolute, because a relative path would mean another place to the worker.
        checkout, home = Path(checkout).resolve(), Path(home).resolve()
        self._home = str(home)
        # Checked before any credential is requested, and in every mode. Turning
        # memory off must not leave a worker with someone's personal memory.
        self.found = tuple(launch.personal_servers(provider, checkout, home, self._adapter.system))
        if self.found:
            return self._settle("refused", "personal_server_configured")
        if config.mode == "disabled":
            return self._settle("disabled")
        path, reasons = choose_path(provider, host)
        if config.mode == "approved_write":
            # A client that holds a writing credential can skip the approval.
            path, reasons = "handoff", reasons + ("writes_stay_with_factory",)
        brief = None
        try:
            with self._connected() as (session, info, secret):
                if path == "direct" and (info.write_vaults or set(info.vaults) != {config.vault}):
                    # The client could use everything the credential allows.
                    path, reasons = "handoff", ("credential_too_broad",)
                if path == "handoff":
                    reader = Reader(session, config.vault)
                    brief = self._call(self._adapter.retrieve, reader, self.attempt)
                    if not isinstance(brief, str) or len(brief.encode("utf-8", "replace")) > BRIEF_BYTES:
                        raise Problem("brief_invalid")
                    if self._adapter._issued.found_in(brief):
                        raise Problem("credential_in_brief")
                else:
                    with self._lock:
                        if self._closed:
                            raise Problem("cancelled")
                        self._secret = secret.copy()  # a cancellation can clear it
        except Problem as problem:
            return self._settle("degraded", problem.reason)
        with self._lock:
            if self._closed:
                return
            if path == "direct":
                self._arguments, self._settings = launch.direct(provider, config.endpoint)
            self._brief, self.path_reasons = brief, reasons
            self.state, self.path = "ready", path

    def _call(self, function, *args, otherwise="memory_unavailable"):
        """Run a callback. Keep its reason code and drop everything else it raised."""
        value = problem = None
        try:
            value = function(*args)
        except Problem as error:
            problem = error.reason
        except Exception:
            problem = otherwise
        if self._closed:
            problem = "cancelled"
        if problem:
            raise Problem(problem)
        return value

    @contextmanager
    def _connected(self):
        """A verified session, for as long as this block and no longer."""
        with self._turn:
            if self._closed:  # possibly while waiting for the turn
                raise Problem("cancelled")
            config, adapter = self._config, self._adapter
            secret = resolve_secret(config, adapter.broker, adapter.clock, adapter._issued)
            session, shared = None, False
            try:
                with self._lock:
                    if self._closed:
                        raise Problem("cancelled")
                    self._lent = secret  # a cancellation can clear it
                # The attempt and settings were written before this credential existed.
                if adapter._issued.found_in(config.endpoint, config.vault, config.identity,
                                            *asdict(self.attempt).values()):
                    raise Problem("credential_in_metadata")
                session = self._connect(secret)
                with self._lock:
                    if self._closed:
                        raise Problem("cancelled")
                    self._session, shared = session, True  # a cancellation can close it
                info = self._call(session.info)
                if not isinstance(info, SessionInfo):
                    raise Problem("session_invalid")
                if info.trust != "credential" or info.chain != (config.identity,):
                    raise Problem("identity_mismatch")
                if config.vault not in info.vaults:
                    raise Problem("vault_not_granted")
                self.verified = True
                yield session, info, secret
            finally:
                with self._lock:
                    self._lent = None
                    secret.clear()  # before the close, which may block
                    if shared:  # None if a cancellation already took it
                        session, self._session = self._session, None
                _close_quietly(session)

    def _connect(self, secret):
        if self._closed:
            raise Problem("cancelled")
        problem = None
        try:
            session = self._adapter.connect(self._config.endpoint, secret)
        except Problem as error:
            problem = error.reason
        except Exception:
            problem = "memory_unavailable"
        if problem or session is None:
            raise Problem(problem or "memory_unavailable")
        return session

    @property
    def arguments(self):
        """Client arguments. An error if they hold a credential issued by now."""
        if self._adapter._issued.found_in(*self._arguments):
            raise ValueError("the client arguments hold a memory credential")
        return self._arguments

    @property
    def brief(self):
        """Untrusted data on the handoff path, dropped if it holds a credential issued by now."""
        with self._lock:
            if self._brief and self._adapter._issued.found_in(self._brief):
                self._brief = None
                self.state, self.reason, self.path = "degraded", "credential_in_brief", "none"
            return self._brief

    def environment(self, ambient, pass_names=()):
        """The worker's environment. Only a direct connection adds a credential.

        HOME is the directory that was checked, whatever the ambient one says.
        """
        blocked = set(self._settings) | {launch.TOKEN_VARIABLE} | set(launch.REDIRECTS)
        if set(pass_names) & blocked:
            raise ValueError("pass_names cannot replace a memory setting or move the client's home")
        result = launch.base_environment(ambient, pass_names)
        result.update(self._settings, HOME=self._home)
        self._adapter._without_credentials(result)
        # Last, and under the lock, so a cancelled attempt never gets a credential.
        with self._lock:
            if self._closed:
                raise RuntimeError("memory access is closed")
            if self.state == "refused":
                raise RuntimeError("do not start this worker: " + self.reason)
            if self._secret:
                check_lifetime(self._secret, self._adapter.clock())
                result[launch.TOKEN_VARIABLE] = self._secret.reveal()
        return result

    def redact(self, text):
        """Remove every credential any adapter in this process handled from client output.

        Works after closing too, so late output can still be cleaned.
        """
        return self._adapter._issued.redact(text)

    def untrusted(self):
        """The brief as an entry for `providers.contract.Request.untrusted`."""
        brief = self.brief
        return (("memory_brief", brief),) if brief else ()

    def record(self):
        """What a log may hold. No endpoint, credential reference or brief."""
        config = self._config

        def clean(row):
            return {name: self.redact(text) for name, text in row.items()}

        return {
            "mode": config.mode,
            "state": self.state,
            "reason": self.reason,
            "path": self.path,
            "path_reasons": list(self.path_reasons),
            "authenticated": clean({"identity": config.identity, "vault": config.vault}) if self.verified else None,
            "attempt": clean(asdict(self.attempt)),
        }

    def propose(self, note, lines):
        """Describe a write. Nothing is sent, and the vault and identity are not choices."""
        config = self._config
        if config.mode != "approved_write":
            raise PermissionError("this memory mode does not write")
        if isinstance(lines, list):
            lines = tuple(lines)
        return Proposal(config.endpoint, config.identity, config.vault, self.attempt, note, lines)

    def commit(self, proposal):
        """Send an approved proposal at most once. An unclear result is never repeated."""
        config = self._config
        if config.mode != "approved_write":
            raise PermissionError("this memory mode does not write")
        if type(proposal) is not Proposal:
            raise TypeError("commit takes a Proposal")
        expected = (config.endpoint, config.identity, config.vault, self.attempt)
        if (proposal.endpoint, proposal.identity, proposal.vault, proposal.attempt) != expected:
            raise ValueError("the proposal belongs to another attempt or server")
        digest = proposal.digest
        with self._lock:
            if self._closed or self.state == "refused":
                raise RuntimeError("memory access is closed")
        with self._adapter._lock:
            if digest in self._adapter._sent:
                raise ValueError("this proposal was already sent or is being sent")
            self._adapter._sent.add(digest)
        result = None
        try:
            result = self._send(proposal, digest)
        except Problem as problem:
            waiting = problem.reason == "approval_missing"
            result = WriteResult("pending" if waiting else "not_written", problem.reason)
        finally:
            if result is not None and result.status in ("pending", "not_written"):
                with self._adapter._lock:
                    self._adapter._sent.discard(digest)
        return result

    def _send(self, proposal, digest):
        adapter = self._adapter
        if adapter._issued.found_in(*proposal.texts):  # before anyone is asked to look at it
            raise Problem("credential_in_payload")
        approval = self._call(adapter.approve, proposal, otherwise="approval_missing") if adapter.approve else None
        if approval is None:
            raise Problem("approval_missing")
        valid = (
            isinstance(approval, Approval)
            and approval.digest == digest
            and isinstance(approval.approver, str)
            and APPROVER.fullmatch(approval.approver)
            and is_time(approval.expires_at)
        )
        if not valid:
            raise Problem("approval_invalid")
        with self._connected() as (session, info, secret):
            if proposal.vault not in info.write_vaults:
                raise Problem("vault_not_granted")
            if adapter._issued.found_in(*proposal.texts):  # now including this session's
                raise Problem("credential_in_payload")
            if not approval.expires_at > adapter.clock():
                raise Problem("approval_expired")
            if self._closed:
                raise Problem("cancelled")
            try:
                session.append(
                    vault=proposal.vault, note=proposal.note, lines=proposal.lines,
                    claimed=asdict(proposal.attempt),
                )
            except Rejected as error:
                return WriteResult("not_written", error.reason)
            except Problem as error:
                return WriteResult("uncertain", error.reason)
            except Exception:
                return WriteResult("uncertain", "memory_unavailable")
        return WriteResult("written")


def _close_quietly(session):
    if session is not None:
        try:
            session.close()
        except Exception:
            pass
