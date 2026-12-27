"""Offline reader credential rotation rehearsal while queued workers keep starting.

Composes the merged renewal monitor (`integrations.exograph.renewal`),
read-only worker preflight (`integrations.exograph.worker_read`),
memory supervisor (`workers.memory`), and outage drill conventions
(`workers.outage_drill`) against a disposable local loopback server and
controlled integer clock. No live endpoints, credentials or writes.
"""
import hashlib
import json
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import mkdtemp
from typing import Optional

from integrations.exograph.client.fixture_server import FixtureServer, VAULT, WORKERS
from integrations.exograph.client.hosted import ClientConfig, HostedClient
from integrations.exograph.client.model import AuthenticationError, ClientError
from integrations.exograph.preflight import Brief, Claim, Query, Status
from integrations.exograph.renewal import report as renewal_report
from integrations.exograph.renewal.rehearsal import RELEASE
from integrations.exograph.worker_read import Result, preflight
from integrations.exograph.worker_read.snapshot import Snapshot, note_path
from providers.contract import Budget, Request
from providers.memory.access import ISSUED
from providers.memory.settings import (
    MAX_SECRET_SECONDS,
    MIN_SECRET_SECONDS,
    MemoryConfig,
    Problem,
    Secret,
    resolve_secret,
)
from workers.memory import Supervisor
from workers.outage_drill import AFTER, BEFORE, CATALOG as BASE_CATALOG, LIMITS, NOTE, TASK, TTL

PROJECT = TASK["repository"]
CATALOG = {**BASE_CATALOG, "parquet": Claim("decision", "format", "Parquet")}
ALLOWED_DECISIONS = frozenset(claim.value for claim in CATALOG.values())
RECOVERED = "- factory-v1 3 B r2 result.txt parquet"
DEFAULT_LEADS = (300, 60)
DEFAULT_MAX_AGE = 3600
MAX_RETIRE_PROBES = 5
WORKER_SCRIPT = Path(__file__).with_name("worker.py").resolve()


def _token_digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


@dataclass
class Grant:
    """Sanitized launcher metadata for one reader generation. Never holds a token."""

    id: int
    principal: str
    identity: str
    secret_ref: str
    starts: int
    expires: int
    vault: str = VAULT
    revoked: Optional[int] = None
    verified: bool = False
    verified_citation: Optional[str] = None
    actionable: bool = True


@dataclass(frozen=True)
class CacheReceipt:
    """Private launcher receipt pinning generation, scope, time, authorization and bytes."""

    generation: int
    scope: MemoryConfig
    project: str
    checked: int
    auth_until: int
    digest: bytes


def configure_server(server: FixtureServer) -> dict:
    """Attach a read-only principal registry and release version to a disposable server."""
    principals = {
        "worker-b": {
            "identity": WORKERS["worker-b"],
            "role": "reader",
            "vaults": [VAULT],
            "write_vaults": [],
            "version": RELEASE,
        }
    }
    original = server.memory.tool_status

    def status(worker, given):
        base_worker = "worker-b" if worker in principals and worker not in WORKERS else worker
        result = original(base_worker, given)
        meta = principals.get(worker)
        if meta is not None:
            result["server"]["version"] = meta["version"]
            result["server"]["role"] = meta["role"]
            result["server"]["chain"] = [meta["identity"]]
            result["server"]["vaults"] = list(meta["vaults"])
            result["server"]["write_vaults"] = list(meta["write_vaults"])
        else:
            result["server"]["version"] = RELEASE
        return result

    server.memory.tool_status = status
    return principals


class RotationRehearsal:
    """Serial launcher composing renewal monitoring, staged verification and worker preflight."""

    def __init__(
        self,
        server: FixtureServer,
        root: Path,
        *,
        now: int = 100,
        starts: int = 10,
        expires: int = 460,
        ttl: int = TTL,
        skew: Optional[int] = 0,
        leads: tuple = DEFAULT_LEADS,
        max_age: int = DEFAULT_MAX_AGE,
    ):
        self.server = server
        self.principals = configure_server(server)
        self.project = PROJECT
        self.vault = VAULT
        self.catalog = dict(CATALOG)
        self.ttl = ttl
        self.skew = skew
        self.leads = tuple(leads)
        self.max_age = max_age
        self.now = now

        self.cache = Path(root) / "brief"
        self.home = Path(mkdtemp(dir=root))
        self.receipt: Optional[CacheReceipt] = None
        self.launched: list[Request] = []
        self.cutovers: list[dict] = []
        self.validations: list[dict] = []
        self.refusal_evidence: list[dict] = []
        self._seen_citations: set[str] = set()
        self._prior_citations: set[str] = set()
        self._issued_digests: set[bytes] = set()
        self._retire_probes: dict[int, int] = {}
        self._receipts: list[dict] = []
        self._grants: dict[int, Grant] = {}
        self._broker_vault: dict[int, Secret] = {}
        self._next_id = 2
        self.pending_cutover: Optional[int] = None

        baseline = Grant(
            id=1,
            principal="worker-b",
            identity=WORKERS["worker-b"],
            secret_ref="secret://sample/reader-1",
            starts=starts,
            expires=expires,
            vault=self.vault,
            verified=True,
        )
        self._grants[1] = baseline
        # Store raw credential only in a non-serializable Secret container and
        # retain only its SHA-256 digest to block reuse across generations.
        self._broker_vault[1] = Secret(server.tokens["worker-b"], time.time() + 3600)
        self._issued_digests.update(_token_digest(value) for value in server.tokens.values())
        self._record_receipt(1, "issued", expires, at=starts)
        self.active_id = 1
        self.config = self._config_for(baseline)
        self.restart()

    def close(self):
        """Clear all retained in-memory secret containers."""
        for holder in self._broker_vault.values():
            holder.clear()
        self._broker_vault.clear()

    def _config_for(self, grant: Grant) -> MemoryConfig:
        return MemoryConfig(
            "retrieval_only",
            self.server.url,
            grant.vault,
            grant.identity,
            grant.secret_ref,
            True,
        )

    def restart(self):
        self.supervisor = Supervisor(LIMITS, clock=lambda: self.now)

    def _invalidate_cache(self):
        self.receipt = None
        try:
            self.cache.unlink()
        except OSError:
            pass

    def _record_receipt(self, grant_id: int, result: str, expires: Optional[int], *, at: Optional[int] = None):
        when = self.now if at is None else at
        entry = {"id": grant_id, "at": when, "result": result, "expires": expires}
        # Avoid introducing synthetic same-second ambiguity when a state updates
        # within the same integer second (e.g. broker issuance followed immediately
        # by server 401 refusal at the same controlled second).
        for idx in range(len(self._receipts) - 1, -1, -1):
            prev = self._receipts[idx]
            if prev["id"] == grant_id and prev["at"] == when:
                self._receipts[idx] = entry
                return
        self._receipts.append(entry)

    def _snapshot(self, grant_ids=None) -> dict:
        if grant_ids is None:
            # Keep confirmed revocations visible, but a former reader can no
            # longer extend the launcher's coverage after a switch.
            grants = [g for g in self._grants.values() if g.actionable or g.revoked is not None]
            wanted = {g.id for g in grants}
        else:
            wanted = set(grant_ids)
            grants = [g for g in self._grants.values() if g.id in wanted]
        return {
            "skew": self.skew,
            "credentials": [
                {"id": g.id, "starts": g.starts, "expires": g.expires, "revoked": g.revoked}
                for g in grants
            ],
            "receipts": [dict(event) for event in self._receipts if event["id"] in wanted],
        }

    def _safe_report(self, snapshot: dict) -> dict:
        try:
            return renewal_report(snapshot, now=self.now, leads=self.leads, max_age=self.max_age)
        except ValueError:
            rollback = any(event["at"] > self.now for event in snapshot["receipts"])
            return dict(
                role="reader_custodian",
                state="unknown",
                reason="clock_rollback" if rollback else "invalid_snapshot",
                loss_at=None,
                remaining=None,
                warnings=[],
                readers=[],
            )

    def monitor(self) -> dict:
        """Run the #135 renewal monitor over the sanitized single-scope inventory."""
        return self._safe_report(self._snapshot())

    def _grant_authorization(self, grant_id: int) -> dict:
        if grant_id not in self._grants:
            return dict(
                role="reader_custodian",
                state="unknown",
                reason="missing_inventory",
                loss_at=None,
                remaining=None,
                warnings=[],
                readers=[],
            )
        return self._safe_report(self._snapshot([grant_id]))

    def _auth_failure_label(self, grant_id: int, report: dict) -> str:
        grant = self._grants.get(grant_id)
        if grant is not None and grant.revoked is not None and self.now >= grant.revoked:
            return "revoked"
        if report["readers"]:
            reader_reason = report["readers"][0]["reason"]
            if reader_reason in ("revocation", "refused"):
                return "revoked"
        if report["state"] == "unknown":
            return "auth_unknown"
        return "auth_expired"

    def broker(self, ref: str) -> Optional[Secret]:
        """Controlled-clock broker for the single active reader reference."""
        grant = self._grants.get(self.active_id)
        if grant is None or ref != grant.secret_ref:
            return None
        holder = self._broker_vault.get(grant.id)
        if holder is None:
            self._record_receipt(grant.id, "refused", None)
            return None
        if self.now < grant.starts:
            self._record_receipt(grant.id, "refused", None)
            return None
        if grant.revoked is not None and self.now >= grant.revoked:
            self._record_receipt(grant.id, "refused", None)
            return None
        remaining = grant.expires - self.now
        if remaining <= MIN_SECRET_SECONDS:
            self._record_receipt(grant.id, "refused", None)
            return Secret(holder.reveal(), time.time() + MIN_SECRET_SECONDS - 5)
        if remaining > MAX_SECRET_SECONDS:
            self._record_receipt(grant.id, "refused", None)
            return Secret(holder.reveal(), time.time() + MAX_SECRET_SECONDS + 5)
        self._record_receipt(grant.id, "issued", grant.expires)
        return Secret(holder.reveal(), time.time() + remaining)

    def stage(
        self,
        *,
        starts: Optional[int] = None,
        expires: Optional[int] = None,
        expected_citation: Optional[int] = None,
        project: Optional[str] = None,
        vault: str = VAULT,
        identity: Optional[str] = None,
        principal: Optional[str] = None,
        role: str = "reader",
        write_vaults: tuple = (),
        vaults: Optional[tuple] = None,
        version: str = RELEASE,
        token: Optional[str] = None,
    ) -> dict:
        """Stage a replacement reader and require fresh project verification before cutover.

        Never modifies the active reader or interrupts an in-flight assignment.
        Only a verified read-only candidate for this exact project and vault is
        queued for the next assignment boundary.
        """
        gen_id = self._next_id
        self._next_id += 1
        starts = self.now if starts is None else starts
        expires = self.now + 510 if expires is None else expires
        target_project = self.project if project is None else project
        principal = f"staged-reader-{gen_id}" if principal is None else principal
        identity = f"agent:staged-reader-{gen_id}" if identity is None else identity
        secret_ref = f"secret://sample/reader-{gen_id}"

        def record(state: str, reason: str, citation: Optional[str] = None) -> dict:
            entry = {
                "generation": gen_id,
                "at": self.now,
                "state": state,
                "reason": reason,
                "project": self.project if target_project == self.project else None,
                "citation": citation,
            }
            self.validations.append(entry)
            return entry

        if self.pending_cutover is not None:
            return record("failed", "cutover_pending")

        # Controlled-clock lifetime check before touching the server.
        if (type(starts) is not int or type(expires) is not int
                or type(self.now) is not int
                or not (0 <= starts < expires < 2**53)
                or not (0 <= self.now < 2**53)
                or self.now < starts
                or expires - self.now <= MIN_SECRET_SECONDS
                or expires - self.now > MAX_SECRET_SECONDS):
            return record("failed", "credential_ineligible")

        # Require the staged replacement to target this launcher's exact project and vault.
        if target_project != self.project:
            return record("failed", "wrong_project")
        if vault != self.vault:
            return record("failed", "wrong_access")

        # Never overwrite an existing principal or reuse a prior generation's identity.
        if (not isinstance(principal, str) or not principal.strip()
                or principal in WORKERS or principal in self.principals or principal in self.server.tokens
                or identity in WORKERS.values()
                or any(g.identity == identity for g in self._grants.values())):
            return record("failed", "wrong_access")
        try:
            # Check the launcher's settings contract before accepting a
            # candidate. The fixture can echo an unusable identity on status.
            replace(self.config, identity=identity, secret_ref=secret_ref)
        except ValueError:
            return record("failed", "wrong_access")

        raw_token = ("fixture-" + secrets.token_hex(16)) if token is None else token
        try:
            secret = Secret(raw_token, time.time() + 300)
        except ValueError:
            return record("failed", "credential_ineligible")

        # Never allow a previously issued or revoked credential to be reintroduced.
        if _token_digest(raw_token) in self._issued_digests:
            secret.clear()
            return record("failed", "credential_reused")
        self._issued_digests.add(_token_digest(raw_token))

        # Provision the candidate on the disposable loopback server only.
        self.principals[principal] = {
            "identity": identity,
            "role": role,
            "vaults": list(vaults if vaults is not None else (vault,)),
            "write_vaults": list(write_vaults),
            "version": version,
        }
        self.server.tokens[principal] = raw_token

        client_config = ClientConfig(
            enabled=True, endpoint=self.server.url, timeout=1, allow_loopback_http=True
        )
        query = Query(self.project, TASK["issue"], TASK["revision"], tuple(TASK["paths"]))

        def cleanup():
            self.server.tokens.pop(principal, None)
            self.principals.pop(principal, None)

        info = None
        doc = None
        fail_state = None
        fail_reason = None
        try:
            with HostedClient(client_config, secret.reveal) as client:
                info = client.status()
                if (info.identity_trust != "credential"
                        or info.chain != (identity,)
                        or info.role != "reader"
                        or info.vaults != (self.vault,)
                        or info.write_vaults):
                    fail_state, fail_reason = "failed", "wrong_access"
                elif info.version != RELEASE:
                    fail_state, fail_reason = "failed", "wrong_version"
                else:
                    doc = client.read(note=note_path(self.project), vault=self.vault)
        except AuthenticationError as error:
            if error.http_status == 401:
                fail_state, fail_reason = "failed", "reader_refused"
            else:
                fail_state, fail_reason = "unknown", "validation_unavailable"
        except ClientError as error:
            if error.kind == "not_found":
                fail_state, fail_reason = "unknown", "note_missing"
            elif error.kind == "denied":
                fail_state, fail_reason = "failed", "wrong_access"
            else:
                fail_state, fail_reason = "unknown", "validation_unavailable"
        finally:
            secret.clear()

        if fail_state is not None:
            cleanup()
            return record(fail_state, fail_reason)

        # Verify the returned note belongs to the exact project and vault.
        if doc.location.note != note_path(self.project) or doc.location.vault != self.vault:
            cleanup()
            return record("failed", "wrong_project")

        try:
            brief = Snapshot(doc, query, self.vault, self.catalog).brief(query, self.catalog)
        except ClientError:
            cleanup()
            return record("unknown", "lookup_unverified")

        if brief.status is Status.NO_HITS:
            cleanup()
            return record("failed", "no_hits")
        if (brief.status is not Status.OK or brief.warnings
                or len(brief.text.splitlines()) != 1):
            cleanup()
            return record("unknown", "lookup_unverified")

        row = json.loads(brief.text)
        fresh_citation = row["source"]
        expected_source = f"handoff:{expected_citation}" if expected_citation is not None else None
        if fresh_citation in self._seen_citations:
            cleanup()
            return record("failed", "stale_citation")
        if (row["revision"] != "current"
                or expected_source is not None and fresh_citation != expected_source):
            cleanup()
            return record("failed", "citation_missing")

        grant = Grant(
            id=gen_id,
            principal=principal,
            identity=identity,
            secret_ref=secret_ref,
            starts=starts,
            expires=expires,
            vault=self.vault,
            verified=True,
            verified_citation=fresh_citation,
        )
        self._grants[gen_id] = grant
        self._broker_vault[gen_id] = Secret(raw_token, time.time() + 3600)
        self._seen_citations.add(fresh_citation)
        self._record_receipt(gen_id, "issued", expires)
        self.pending_cutover = gen_id
        return record("verified", "ok", citation=fresh_citation)

    def _apply_pending_cutover(self) -> Optional[dict]:
        """Apply a staged verified replacement strictly at the assignment boundary."""
        if self.pending_cutover is None:
            return None
        candidate_id = self.pending_cutover
        candidate = self._grants.get(candidate_id)
        if candidate is None or not candidate.verified:
            self.pending_cutover = None
            return None
        auth = self._grant_authorization(candidate_id)
        eligible = (
            auth["state"] in ("covered", "warning")
            and auth["loss_at"] is not None
            and self.now < auth["loss_at"]
            and candidate.starts <= self.now < candidate.expires - MIN_SECRET_SECONDS
            and (candidate.revoked is None or self.now < candidate.revoked)
        )
        if not eligible:
            # Keep a valid candidate pending if renewal.report confirms a future
            # guaranteed window (e.g. waiting for skew-adjusted activation);
            # otherwise abandon it so it never claims renewal coverage.
            reader_window = auth["readers"][0] if auth["readers"] else None
            waiting_for_activation = (
                self.skew is not None
                and candidate.revoked is None
                and reader_window is not None
                and reader_window["start"] is not None
                and reader_window["end"] is not None
                and self.now < reader_window["start"] < reader_window["end"]
            )
            if waiting_for_activation:
                event = {
                    "from_generation": self.active_id,
                    "to_generation": candidate_id,
                    "at": self.now,
                    "state": "deferred",
                    "reason": "not_yet_active",
                }
                self.cutovers.append(event)
                return event

            self.pending_cutover = None
            candidate.actionable = False
            self.server.tokens.pop(candidate.principal, None)
            holder = self._broker_vault.pop(candidate_id, None)
            if holder is not None:
                holder.clear()
            event = {
                "from_generation": self.active_id,
                "to_generation": candidate_id,
                "at": self.now,
                "state": "skipped",
                "reason": self._auth_failure_label(candidate_id, auth),
            }
            self.cutovers.append(event)
            return event

        self.pending_cutover = None
        previous = self.active_id
        self._grants[previous].actionable = False
        self._prior_citations = self._seen_citations.difference({candidate.verified_citation})
        self.active_id = candidate_id
        self.config = self._config_for(candidate)
        self._invalidate_cache()
        self.supervisor.credentials_replaced()
        event = {
            "from_generation": previous,
            "to_generation": candidate_id,
            "at": self.now,
            "state": "activated",
            "reason": "ok",
        }
        self.cutovers.append(event)
        return event

    def revoke(self, grant_id: int, *, server_only: bool = False):
        """Revoke a credential generation early.

        With `server_only=False` (default), both the disposable server and the
        launcher's renewal inventory learn of the revocation immediately.
        With `server_only=True`, only the server withdraws the token so the
        launcher discovers the 401 refusal on its next online check.
        """
        grant = self._grants[grant_id]
        self.server.tokens.pop(grant.principal, None)
        if not server_only:
            grant.revoked = self.now
            self._record_receipt(grant_id, "refused", None)
            if self.receipt is not None and self.receipt.generation == grant_id:
                self._invalidate_cache()

    def retire_prior(self, grant_id: int) -> dict:
        """Withdraw an old credential, probe refusal in a fresh session and retain evidence.

        Clears the retained secret immediately on confirmed HTTP 401 refusal or
        once MAX_RETIRE_PROBES is reached. Inconclusive outage probes may be
        retried within that bound until explicit refusal is established.
        """
        if not any(event["state"] == "activated" and event["from_generation"] == grant_id
                   for event in self.cutovers):
            raise ValueError("only a former active reader can be retired")
        grant = self._grants[grant_id]
        holder = self._broker_vault.get(grant_id)
        if holder is None:
            raise ValueError("prior credential already retired")
        self.server.tokens.pop(grant.principal, None)
        attempts = self._retire_probes.get(grant_id, 0) + 1
        self._retire_probes[grant_id] = attempts

        client_config = ClientConfig(
            enabled=True, endpoint=self.server.url, timeout=1, allow_loopback_http=True
        )
        outcome = None
        try:
            with HostedClient(client_config, holder.reveal) as client:
                client.status()
        except AuthenticationError as error:
            if error.http_status == 401 and error.reason == "credential_refused":
                if grant.revoked is None:
                    grant.revoked = self.now
                outcome = {
                    "generation": grant_id,
                    "at": self.now,
                    "state": "refused",
                    "http_status": 401,
                    "reason": "credential_refused",
                }
                self._record_receipt(grant_id, "refused", None)
            else:
                outcome = {
                    "generation": grant_id,
                    "at": self.now,
                    "state": "unknown",
                    "http_status": error.http_status,
                    "reason": "probe_incomplete",
                }
                self._record_receipt(grant_id, "unavailable", None)
        except ClientError:
            outcome = {
                "generation": grant_id,
                "at": self.now,
                "state": "unknown",
                "http_status": None,
                "reason": "probe_incomplete",
            }
            self._record_receipt(grant_id, "unavailable", None)
        else:
            outcome = {
                "generation": grant_id,
                "at": self.now,
                "state": "still_accepted",
                "http_status": 200,
                "reason": "still_accepted",
            }
        finally:
            if (outcome is not None and outcome["state"] == "refused") or attempts >= MAX_RETIRE_PROBES:
                holder.clear()
                self._broker_vault.pop(grant_id, None)

        self.refusal_evidence.append(outcome)
        return outcome

    def _check_reader(self, info):
        if (info.identity_trust != "credential"
                or info.chain != (self.config.identity,)
                or info.role != "reader"
                or info.vaults != (self.vault,)
                or info.write_vaults
                or info.version != RELEASE):
            raise PermissionError

    def _verify_access(self, info, document) -> str:
        """Trusted worker_read project callback enforcing read-only access on every read."""
        self._check_reader(info)
        if (document.location.note != note_path(self.project)
                or document.location.vault != self.vault):
            raise PermissionError
        return document.text

    def _check_cached_reader(self, call):
        """Recheck access in a fresh, supervised session without rereading the note."""
        try:
            secret = resolve_secret(self.config, self.broker, time.time, ISSUED)
        except Problem:
            raise PermissionError from None
        try:
            settings = ClientConfig(enabled=True, endpoint=self.config.endpoint,
                                    timeout=1, allow_loopback_http=True)
            client = HostedClient(settings, secret.reveal)
            try:
                with call.io():
                    client.open(cancel=call.cancellation)
                with call.io():
                    self._check_reader(client.status(cancel=call.cancellation))
            finally:
                client.close()
        finally:
            secret.clear()
        return Brief(Status.OK)

    def _cached(self):
        if self.receipt is None:
            return "cold", None, ""
        if (self.receipt.generation != self.active_id or self.receipt.scope != self.config
                or self.receipt.project != self.project):
            return "invalid", None, ""
        age = self.now - self.receipt.checked
        if age < 0:
            return "invalid", None, ""
        auth = self._grant_authorization(self.receipt.generation)
        if (auth["state"] not in ("covered", "warning")
                or auth["loss_at"] is None
                or self.now >= auth["loss_at"]
                or self.now >= self.receipt.auth_until):
            return self._auth_failure_label(self.receipt.generation, auth), age, ""
        if age >= self.ttl:
            return "expired", age, ""
        try:
            with self.cache.open("rb") as stream:
                data = stream.read(1537)
        except OSError:
            return "missing", age, ""
        if hashlib.sha256(data).digest() != self.receipt.digest:
            return "invalid", age, ""
        return "warm", age, data.decode("ascii")

    def _prepare(self, attempt: str, enabled: bool, owns):
        task = dict(TASK, attempt=attempt)
        if not enabled:
            self._invalidate_cache()
            return "bypassed", None, preflight(task, MemoryConfig())

        cache, age, brief = self._cached()
        requests_before = len(self.server.seen)
        if brief:
            session = self.supervisor.session(attempt, owns)
            report = session.preflight(self._check_cached_reader)
            if report.reason == "ok":
                # As in outage_drill, the brief is available while coverage
                # of the current note remains unknown until a fresh read.
                return cache, age, Result("cached", "cached", "unknown", brief)
            self._invalidate_cache()
            result = Result(report.state.value, report.reason, "unknown",
                            continue_task=report.continue_task)
        else:
            self._invalidate_cache()
            result = preflight(
                task,
                self.config,
                catalog=self.catalog,
                broker=self.broker,
                supervisor=self.supervisor,
                owns=owns,
                project=self._verify_access,
            )
        if result.reason == "credentials" and len(self.server.seen) > requests_before:
            # The server explicitly refused this active generation with HTTP 401.
            self._record_receipt(self.active_id, "refused", None)

        if result.reason == "ok" and result.coverage == "complete" and result.brief:
            # This worker consumes exactly one format decision. Do not cache
            # competing answers or replay pre-cutover evidence on a new grant.
            lines = result.brief.splitlines()
            if len(lines) != 1:
                return cache, age, Result("degraded", "ambiguous", "partial")
            source = json.loads(lines[0])["source"]
            if source in self._prior_citations:
                return cache, age, Result("degraded", "stale_citation", "partial")
            self._seen_citations.add(source)
            auth = self._grant_authorization(self.active_id)
            if (self.ttl > 0
                    and auth["state"] in ("covered", "warning")
                    and auth["loss_at"] is not None
                    and self.now < auth["loss_at"]):
                data = result.brief.encode("ascii")
                try:
                    self.cache.write_bytes(data)
                    self.receipt = CacheReceipt(
                        generation=self.active_id,
                        scope=self.config,
                        project=self.project,
                        checked=self.now,
                        auth_until=auth["loss_at"],
                        digest=hashlib.sha256(data).digest(),
                    )
                except OSError:
                    pass
        elif result.brief:
            result = replace(result, brief="")
        return cache, age, result

    def dispatch(self, attempt: str, *, enabled: bool = True, owns=lambda attempt: True) -> dict:
        """Apply any pending verified cutover at the assignment boundary, preflight once, launch once."""
        row = {
            "attempt": attempt,
            "second": self.now,
            "generation": self.active_id,
            "cutover": None,
            "renewal": None,
            "cache": "bypassed",
            "age": None,
            "reason": "duplicate",
            "coverage": "unknown",
            "requests": 0,
            "wait_ms": 0.0,
            "launches": 0,
            "brief": False,
            "citation": None,
            "decision": None,
            "build": None,
        }
        if any(request.id == attempt for request in self.launched):
            row["renewal"] = self.monitor()["state"]
            return row

        # Transition strictly at the assignment boundary, before preflight starts.
        cutover = self._apply_pending_cutover()
        row["generation"] = self.active_id
        if cutover is not None:
            row["cutover"] = f"{cutover['from_generation']}->{cutover['to_generation']}:{cutover['state']}"

        start = time.monotonic()
        count = len(self.server.seen)
        cache, age, result = self._prepare(attempt, enabled, owns)
        checked = self.receipt.checked if self.receipt else self.now
        row.update(
            cache=cache,
            age=age,
            reason=result.reason,
            coverage=result.coverage,
            requests=len(self.server.seen) - count,
            wait_ms=round((time.monotonic() - start) * 1000, 2),
        )
        if not result.continue_task or result.reason == "ownership_unknown":
            row["renewal"] = self.monitor()["state"]
            return row

        try:
            current = owns(attempt)
        except Exception:
            row["reason"] = "ownership_unknown"
            row["renewal"] = self.monitor()["state"]
            return row
        if current is not True:
            row["reason"] = "superseded"
            row["renewal"] = self.monitor()["state"]
            return row

        # The read itself or the final lease check may cross a deadline.
        if result.brief:
            age_at_launch = self.now - checked
            grant = self._grants[self.active_id]
            auth_now = self._grant_authorization(self.active_id)
            # An immediate online read can stand on its own if skew is
            # unknown. It cannot authorize a cache hit or a later launch.
            immediate = (
                result.reason == "ok" and self.now == row["second"]
                and self.skew is None and grant.starts <= self.now < grant.expires - MIN_SECRET_SECONDS
                and grant.revoked is None
            )
            authorized = (
                auth_now["state"] in ("covered", "warning")
                and auth_now["loss_at"] is not None
                and self.now < auth_now["loss_at"]
                and (self.receipt is None or self.now < self.receipt.auth_until)
            )
            label = None
            if (age_at_launch < 0 or self.now < row["second"]
                    or auth_now.get("reason") == "clock_rollback"):
                label = "invalid"
            elif not (authorized or immediate):
                label = self._auth_failure_label(self.active_id, auth_now)
            elif age_at_launch > 0 and age_at_launch >= self.ttl:
                label = "expired"
            if label:
                self._invalidate_cache()
                row.update(second=self.now, age=None if label == "invalid" else age_at_launch,
                           cache=label, reason=label, coverage="unknown")
                result = replace(result, brief="")

        request = Request(
            attempt,
            TASK["issue"],
            "default",
            "Check the export.",
            Budget(5, 5, 500, 500),
            untrusted=result.untrusted(),
        )
        self.launched.append(request)
        child = subprocess.run(
            [sys.executable, "-I", "-S", str(WORKER_SCRIPT)],
            input=json.dumps(dict(request.untrusted)),
            capture_output=True,
            text=True,
            env={"HOME": str(self.home)},
            cwd=self.home,
            timeout=5,
        )
        row.update(
            launches=1,
            brief=bool(request.untrusted),
            build="pass" if child.returncode == 0 else "fail",
            renewal=self.monitor()["state"],
        )
        output = child.stdout.strip()
        if output and result.brief and child.returncode == 0:
            try:
                parsed = json.loads(output)
            except ValueError:
                parsed = None
            expected = json.loads(result.brief)
            if (parsed == {"citation": expected["source"], "decision": expected["value"]}
                    and expected["value"] in ALLOWED_DECISIONS):
                row["citation"] = parsed["citation"]
                row["decision"] = parsed["decision"]
        return row

    def rehearse(self) -> dict:
        """Run the end-to-end offline credential rotation rehearsal with queued workers."""
        self.server.memory.notes[NOTE] = [BEFORE]
        renewal_before = self.monitor()

        events = [self.dispatch("baseline")]

        self.now = 105
        events.append(self.dispatch("warm-before-rotation"))

        self.now = 350
        renewal_warning = self.monitor()
        self.server.memory.notes[NOTE] = [AFTER]
        staged = self.stage(starts=350, expires=860, expected_citation=2)
        renewal_overlapped = self.monitor()

        self.now = 355
        events.append(self.dispatch("post-cutover"))

        self.now = 356
        if self.active_id != 1:
            prior_refusal = self.retire_prior(1)
        else:
            prior_refusal = {
                "generation": 1,
                "at": self.now,
                "state": "skipped",
                "http_status": None,
                "reason": "cutover_not_activated",
            }
        renewal_after_retirement = self.monitor()

        self.now = 360
        events.append(self.dispatch("warm-after-rotation"))

        self.now = 365
        events.append(self.dispatch("post-cutover"))  # Redelivery deduplication

        self.now = 366
        events.append(self.dispatch("fallback-disabled", enabled=False))

        self.now = 400
        events.append(self.dispatch("after-old-deadline"))

        launched_rows = [row for row in events if row["launches"] > 0]
        unique_ids = {request.id for request in self.launched}
        baseline, warm1, cutover, warm2, duplicate, disabled, after_old = events
        builds_ok = (
            len(launched_rows) == 6
            and len(unique_ids) == 6
            and len(self.launched) == 6
            and all(row["launches"] == 1 and row["build"] == "pass" for row in launched_rows)
            and duplicate["reason"] == "duplicate"
            and duplicate["launches"] == 0
            and disabled["reason"] == "disabled"
            and disabled["coverage"] == "disabled"
            and not disabled["brief"]
            and disabled["citation"] is None
            and self.server.memory.writes == 0
        )
        evidence_ok = (
            baseline["generation"] == 1
            and baseline["reason"] == "ok"
            and baseline["coverage"] == "complete"
            and baseline["citation"] == "handoff:1"
            and baseline["decision"] == "CSV"
            and warm1["generation"] == 1
            and warm1["cache"] == "warm"
            and warm1["requests"] > 0
            and warm1["citation"] == "handoff:1"
            and warm1["decision"] == "CSV"
            and cutover["generation"] == 2
            and cutover["cutover"] == "1->2:activated"
            and cutover["reason"] == "ok"
            and cutover["coverage"] == "complete"
            and cutover["citation"] == "handoff:2"
            and cutover["decision"] == "JSON Lines"
            and warm2["generation"] == 2
            and warm2["cache"] == "warm"
            and warm2["requests"] > 0
            and warm2["citation"] == "handoff:2"
            and warm2["decision"] == "JSON Lines"
            and after_old["generation"] == 2
            and after_old["reason"] == "ok"
            and after_old["coverage"] == "complete"
            and after_old["citation"] == "handoff:2"
            and after_old["decision"] == "JSON Lines"
        )
        if (staged["state"] == "verified"
                and staged["citation"] == "handoff:2"
                and prior_refusal["state"] == "refused"
                and prior_refusal["http_status"] == 401
                and builds_ok
                and evidence_ok):
            state = "passed"
        elif (builds_ok
                and (staged["state"] == "unknown" or prior_refusal["state"] == "unknown")):
            state = "unknown"
        else:
            state = "failed"
        return {
            "state": state,
            "renewal": {
                "baseline": renewal_before,
                "before_stage": renewal_warning,
                "after_stage": renewal_overlapped,
                "after_retirement": renewal_after_retirement,
            },
            "staged": staged,
            "prior_refusal": prior_refusal,
            "cutovers": list(self.cutovers),
            "refusal_evidence": list(self.refusal_evidence),
            "events": events,
            "summary": {
                "unique_assignments": len(unique_ids),
                "total_launches": sum(row["launches"] for row in events),
                "writes": self.server.memory.writes,
            },
        }
