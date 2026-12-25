"""Factory-managed, read-only Exograph handoff. Never launch a provider here."""
import re
import time
from dataclasses import dataclass, field

from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.preflight import Query
from providers.memory.access import ISSUED
from providers.memory.settings import Attempt, MemoryConfig, Problem, resolve_secret
from workers.memory import State, Supervisor

from .snapshot import Snapshot, WORD, note_path, valid_path, validate_catalog


@dataclass(frozen=True)
class Result:
    state: str
    reason: str
    coverage: str
    brief: str = field(default="", repr=False)
    warnings: tuple = ()
    continue_task: bool = True

    @property
    def degraded(self):
        return self.state not in ("ready", "disabled")

    def untrusted(self):
        """Append only this to providers.contract.Request.untrusted."""
        return (("memory_brief", self.brief),) if self.brief else ()

    def to_dict(self):
        return dict(state=self.state, reason=self.reason, degraded=self.degraded,
                    coverage=self.coverage, cited=self.brief.count("\n"),
                    warnings=list(self.warnings), brief=self.brief, continue_task=self.continue_task)


def _task(row):
    if (not isinstance(row, dict) or set(row) != {
            "repository", "issue", "revision", "paths", "attempt", "provider", "model"}
            or type(row["paths"]) is not list or not all(map(valid_path, row["paths"]))):
        raise ValueError("invalid task envelope")
    attempt = Attempt(row["attempt"], row["issue"], row["revision"], row["provider"], row["model"])
    if not all(re.fullmatch(WORD, v) for v in (attempt.issue, attempt.revision)):
        raise ValueError("invalid issue or revision")
    query = Query(row["repository"], attempt.issue, attempt.revision, tuple(row["paths"]))
    note_path(query.repository)
    return attempt, query


def _read(call, config, broker, query, catalog):
    try:
        secret = resolve_secret(config, broker, time.time, ISSUED)
    except Problem:
        raise PermissionError from None
    try:
        settings = ClientConfig(enabled=True, endpoint=config.endpoint, timeout=1,
                                allow_loopback_http=config.allow_loopback_fixture)
        client = HostedClient(settings, secret.reveal)
        try:
            with call.io():
                client.open(cancel=call.cancellation)
            with call.io():
                info = client.status(cancel=call.cancellation)
            if (info.identity_trust != "credential" or info.chain != (config.identity,)
                    or config.vault not in info.vaults):
                raise PermissionError
            with call.io():
                document = client.read(note=note_path(query.repository), vault=config.vault,
                                       cancel=call.cancellation)
        finally:
            client.close()
    finally:
        secret.clear()

    brief = Snapshot(document, query, config.vault).brief(query, catalog)
    if ISSUED.found_in(brief.text, *brief.warnings):
        raise PermissionError
    return brief


def preflight(task, config=MemoryConfig(), *, catalog=None, broker=None, supervisor=None,
              owns=lambda attempt_id: True):
    """Return evidence for one attempt. Only the operator supplies the keyword arguments.

    Reuse a Supervisor for consecutive attempts under the same credential. A broker
    receives the configured secret_ref and returns a providers.memory.settings.Secret.
    """
    attempt, query = _task(task)
    if type(config) is not MemoryConfig or config.mode not in ("disabled", "retrieval_only"):
        raise ValueError("expected disabled or retrieval_only provider settings")
    if config.mode == "disabled":
        return Result("disabled", "disabled", "disabled")
    validate_catalog(catalog)
    session = (supervisor or Supervisor()).session(attempt.id, owns)
    report = session.preflight(lambda call: _read(call, config, broker, query, catalog))
    coverage = "unknown"
    if report.state == State.READY:
        coverage = "complete"
    elif report.brief:
        coverage = "partial"
    return Result(report.state.value, report.reason, coverage, report.text,
                  report.brief.warnings if report.brief else (), report.continue_task)
