"""Factory-managed, read-only Exograph handoff. Never launch a provider here."""
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.client.model import ProtocolError
from integrations.exograph.preflight import Query
from providers.memory.access import ISSUED
from providers.memory.settings import Attempt, MemoryConfig, Problem, resolve_secret
from workers.memory import State, Supervisor

from .snapshot import Snapshot, WORD, note_path, supported_path, validate_catalog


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


def _relative(path):
    return (type(path) is str and "\0" not in path and "\\" not in path
            and not re.match(r"[a-zA-Z]:", path)
            and all(part not in ("", ".", "..") for part in path.split("/")))


def _task(row):
    if (not isinstance(row, dict) or set(row) != {
            "repository", "issue", "revision", "paths", "attempt", "provider", "model"}
            or type(row["repository"]) is not str or not row["repository"].strip()
            or type(row["paths"]) is not list or not all(map(_relative, row["paths"]))):
        raise ValueError("invalid task envelope")
    return Attempt(row["attempt"], row["issue"], row["revision"], row["provider"], row["model"])


@contextmanager
def _authorized(call, config, broker):
    """Keep credential resolution and status checks inside the reader."""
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
            yield client, info
        finally:
            client.close()
    finally:
        secret.clear()


def _read(call, config, broker, query, catalog, skipped_paths, project):
    with _authorized(call, config, broker) as (client, info):
        with call.io():
            document = client.read(note=note_path(query.repository), vault=config.vault,
                                   cancel=call.cancellation)

    if project is not None:
        text = project(info, document)
        if type(text) is not str or text.count("\n") != document.text.count("\n"):
            raise ProtocolError("bad_answer")
        document = replace(document, text=text)
    snapshot = Snapshot(document, query, config.vault, catalog)
    if skipped_paths:
        snapshot.warnings.add("unsupported_path")
    brief = snapshot.brief(query, catalog)
    if ISSUED.found_in(brief.text, *brief.warnings):
        raise PermissionError
    return brief


def preflight(task, config=MemoryConfig(), *, catalog=None, broker=None, supervisor=None,
              owns=lambda attempt_id: True, project=None):
    """Return evidence for one attempt. Only the operator supplies the keyword arguments.

    Reuse a Supervisor for consecutive attempts under the same credential. A broker
    receives the configured secret_ref and returns a providers.memory.settings.Secret.
    An optional trusted project(status, document) translates stamped lines to
    local note text, preserving line numbers for supersession. Never send the
    raw document to a worker.
    """
    attempt = _task(task)
    if type(config) is not MemoryConfig or config.mode not in ("disabled", "retrieval_only"):
        raise ValueError("expected disabled or retrieval_only provider settings")
    if config.mode == "disabled":
        return Result("disabled", "disabled", "disabled")
    if not all(re.fullmatch(WORD, v) for v in (attempt.issue, attempt.revision)):
        raise ValueError("invalid issue or revision")
    paths = tuple(filter(supported_path, task["paths"]))
    skipped = len(paths) != len(task["paths"])
    query = Query(task["repository"], attempt.issue, attempt.revision, paths)
    note_path(query.repository)
    validate_catalog(catalog)
    session = (supervisor or Supervisor()).session(attempt.id, owns)
    report = session.preflight(lambda call: _read(call, config, broker, query, catalog, skipped, project))
    coverage = "unknown"
    if report.state == State.READY:
        coverage = "complete"
    elif report.brief:
        coverage = "partial"
    return Result(report.state.value, report.reason, coverage, report.text,
                  report.brief.warnings if report.brief else (), report.continue_task)
