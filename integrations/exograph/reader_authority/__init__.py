"""Opt-in, in-process Exograph authority check for one untrusted worker brief."""
import re
import time

from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.client.model import AuthenticationError, Denied
from integrations.exograph.preflight import Query, Status
from integrations.exograph.worker_read.snapshot import (
    Snapshot, WORD, note_path, supported_path, validate_catalog,
)
from providers.memory.access import ISSUED
from providers.memory.settings import MemoryConfig, resolve_secret


class _Reader(HostedClient):
    def authority(self, audit, policy):
        # The typed status() drops principal and defaults absent lists to ().
        # Keep the original tool body, including absence, for access-audit.
        if not self._session:
            return "indeterminate"
        body = self._read("status", {}, lambda value: value, None)
        report = dict(adapter_intent="read-only", adapter_enforcement="unverified",
                      identity_trust=None, missing_reads=None, writable_reads=None,
                      write_count=None, unexpected_writes=None, warnings=[])
        code = audit.compare(report, policy, body)
        if type(code) is not int:
            return "indeterminate"
        if code == 1:
            return "policy_mismatch"
        if (code != 0 or report["identity_trust"] != "credential"
                or report["warnings"] != [] or report["missing_reads"] != []
                or report["writable_reads"] != []
                or any(type(report[key]) is not int or report[key] != 0
                       for key in ("write_count", "unexpected_writes"))):
            return "indeterminate"

        # Bind even a clean comparison to this exact reply. The upstream
        # policy allows extra reads, but this disposable reader does not.
        server = body["server"]
        if ("error" in body or "cut" in body or "cut" in server or "config_error" in server
                or server.get("identity_trust") != "credential"
                or server.get("principal") != policy["organisation"]
                or server.get("chain") != policy["chain"] or server.get("write_vaults") != []
                or type(server.get("vaults")) is not list):
            return "indeterminate"
        if server["vaults"] != policy["required_reads"]:
            return "policy_mismatch"
        return "match"


def _lookup(query, config, audit, policy, broker, catalog):
    secret = resolve_secret(config, broker, time.time, ISSUED)
    try:
        settings = ClientConfig(enabled=True, endpoint=config.endpoint, timeout=1,
                                allow_loopback_http=config.allow_loopback_fixture)
        client = _Reader(settings, secret.reveal)
        deadline = time.monotonic() + 5
        try:
            client.open()
            state = client.authority(audit, policy)
            if state != "match":
                return state, None
            if time.monotonic() >= deadline:
                return "indeterminate", None
            document = client.read(note=note_path(query.repository), vault=config.vault)
            brief = Snapshot(document, query, config.vault, catalog).brief(query, catalog)
            if brief.status not in (Status.OK, Status.NO_HITS) or brief.warnings:
                return "indeterminate", None
            # Recheck in the same session after retrieval, before release.
            state = client.authority(audit, policy)
        finally:
            closed = client.close()
        if state != "match":
            return state, None
        if not closed or ISSUED.found_in(brief.text) or config.vault in brief.text:
            return "indeterminate", None
        if time.monotonic() >= deadline or time.time() >= secret.expires_at:
            return "indeterminate", None
        if brief.status == Status.NO_HITS:
            return "no_hits", None
        return "match", (("memory_brief", brief.text),)
    finally:
        secret.clear()


def preflight(query, config=MemoryConfig(), *, expected_endpoint=None, policy_path=None,
              audit=None, broker=None, catalog=None, handoff=None):
    """Call a trusted launcher's handoff(untrusted) once, only on a fresh match.

    Supply the trusted Exograph access-audit Python module, never a saved
    report. The callback is responsible for lease checks and child isolation.
    Only fixed outcomes leave this function, even on external errors.
    """
    if type(config) is not MemoryConfig:
        return "indeterminate"
    if config.mode == "disabled":
        return "disabled"
    if not expected_endpoint or not policy_path or audit is None or not callable(handoff):
        return "indeterminate"
    if config.mode != "retrieval_only" or config.endpoint != expected_endpoint:
        return "policy_mismatch"
    try:
        policy = audit.policy_file(policy_path)
        if (policy["allowed_writes"] != [] or policy["required_reads"] != [config.vault]
                or policy["chain"][-1] != config.identity):
            return "policy_mismatch"
        if (type(query) is not Query or not all(map(supported_path, query.paths))
                or not all(re.fullmatch(WORD, word) for word in (query.issue, query.revision))):
            return "indeterminate"
        note_path(query.repository)
        validate_catalog(catalog)
        state, payload = _lookup(query, config, audit, policy, broker, catalog)
    except (AuthenticationError, Denied) as error:
        return "indeterminate" if error.http_status == 429 else "denied"
    except Exception:
        # Audit, policy, broker and transport errors can contain private data.
        return "indeterminate"
    if state != "match":
        return state
    try:
        handoff(payload)
    except Exception:
        return "handoff_unknown"
    return "handed_off"
