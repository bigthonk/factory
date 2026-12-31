"""Offline rehearsal for one synthetic assignment and one retrieval-only reader."""
import hashlib
import json
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import mkdtemp

from integrations.exograph.client.fixture_server import VAULT, WORKERS
from integrations.exograph.preflight import Claim
from integrations.exograph.worker_read import Result, preflight
from integrations.exograph.worker_read.snapshot import note_path
from providers.contract import Budget, Request
from providers.memory.settings import MemoryConfig, Secret
from workers.memory import Limits, Supervisor


TASK = dict(repository="sample/export", issue="B", revision="r2",
            paths=["result.txt"], provider="codex", model="sample")
NOTE = note_path(TASK["repository"])
CATALOG = {"csv": Claim("decision", "format", "CSV"),
           "jsonl": Claim("decision", "format", "JSON Lines")}
BEFORE = "- factory-v1 1 B r2 result.txt csv"
AFTER = "- factory-v1 2 B r2 result.txt jsonl"
TTL = 10
LIMITS = Limits(preflight_seconds=0.5, preflight_tries=1, cooldown_seconds=5)


@dataclass(frozen=True)
class Receipt:
    scope: MemoryConfig
    checked: int
    digest: bytes


class Drill:
    """One serial launcher. Only its memory supervisor is restarted."""

    def __init__(self, server, root):
        self.server = server
        self.reader = server.tokens["worker-b"]
        self.config = MemoryConfig("retrieval_only", server.url, VAULT,
                                   WORKERS["worker-b"], "secret://sample/reader", True)
        self.cache = root / "brief"
        self.receipt = None
        self.home = Path(mkdtemp(dir=root))
        self.launched = []
        self.now = 0
        self.restart()

    def restart(self):
        self.supervisor = Supervisor(LIMITS, clock=lambda: self.now)

    def broker(self, ref):
        if ref == self.config.secret_ref:
            return Secret(self.reader, time.time() + 300)

    def _cached(self):
        # A private receipt pins both the original time and the exact bytes
        # observed by this launcher. Never trust a timestamp from the file.
        if self.receipt is None:
            return "cold", None, ""
        if self.receipt.scope != self.config:
            return "invalid", None, ""
        age = self.now - self.receipt.checked
        if age < 0:
            return "invalid", None, ""
        if age >= TTL:
            return "expired", age, ""
        try:
            with self.cache.open("rb") as stream:
                data = stream.read(1537)  # worker_read caps the brief at 1536 bytes
        except OSError:
            return "missing", age, ""
        if hashlib.sha256(data).digest() != self.receipt.digest:
            return "invalid", age, ""
        return "warm", age, data.decode("ascii")

    def _prepare(self, attempt, enabled, owns):
        task = dict(TASK, attempt=attempt)
        if not enabled:
            self.receipt = None
            return "bypassed", None, preflight(task, MemoryConfig())

        cache, age, brief = self._cached()
        if brief:
            return cache, age, Result("cached", "cached", "unknown", brief)

        self.receipt = None
        result = preflight(task, self.config, catalog=CATALOG, broker=self.broker,
                           supervisor=self.supervisor, owns=owns)
        if result.reason == "ok" and result.coverage == "complete" and result.brief:
            data = result.brief.encode("ascii")
            try:
                self.cache.write_bytes(data)
                self.receipt = Receipt(self.config, self.now, hashlib.sha256(data).digest())
            except OSError:
                pass  # The current read still succeeded.
        elif result.brief:
            # The shared hook may return partial or stale evidence.
            result = replace(result, brief="")
        return cache, age, result

    def dispatch(self, attempt, *, enabled=True, owns=lambda attempt: True):
        """Preflight once per new assignment. Launch is outside all memory retries."""
        row = dict(attempt=attempt, second=self.now, cache="bypassed", age=None,
                   reason="duplicate", coverage="unknown", requests=0, wait_ms=0,
                   launches=0, brief=False, citation=None, build=None)
        if any(request.id == attempt for request in self.launched):
            return row
        start = time.monotonic()
        count = len(self.server.seen)
        cache, age, result = self._prepare(attempt, enabled, owns)
        checked = self.receipt.checked if self.receipt else self.now
        row.update(cache=cache, age=age, reason=result.reason, coverage=result.coverage,
                   requests=len(self.server.seen) - count,
                   wait_ms=round((time.monotonic() - start) * 1000, 2))
        if not result.continue_task or result.reason == "ownership_unknown":
            return row
        try:
            current = owns(attempt)
        except Exception:
            row["reason"] = "ownership_unknown"
            return row
        if current is not True:
            row["reason"] = "superseded"
            return row

        # The final ownership check may have crossed the expiry boundary.
        age_at_launch = self.now - checked
        if result.brief and not 0 <= age_at_launch < TTL:
            self.receipt = None
            reason = "invalid" if age_at_launch < 0 else "expired"
            row.update(second=self.now, age=None if age_at_launch < 0 else age_at_launch,
                       cache=reason, reason=reason, coverage="unknown")
            result = replace(result, brief="")

        request = Request(attempt, TASK["issue"], "default", "Check the export.",
                          Budget(5, 5, 500, 500), untrusted=result.untrusted())
        self.launched.append(request)
        child = subprocess.run(
            [sys.executable, "-I", "-S", str(Path(__file__).with_name("build.py").resolve())],
            input=json.dumps(dict(request.untrusted)), capture_output=True, text=True,
            env={"HOME": str(self.home)}, cwd=self.home, timeout=5)
        row.update(launches=1, brief=bool(request.untrusted),
                   build="pass" if child.returncode == 0 else "fail")
        citation = child.stdout.strip()
        if citation in ("handoff:1", "handoff:2"):
            row["citation"] = citation
        return row

    def rehearse(self):
        self.server.memory.notes[NOTE] = [BEFORE]
        rows = [self.dispatch("healthy")]

        def unavailable(handler, message):
            self.server.reply(handler, 503)
            return True

        self.server.intercept = unavailable
        self.now = TTL - 1
        rows.append(self.dispatch("warm"))
        self.now = TTL
        rows.append(self.dispatch("outage"))
        self.now += 1
        rows.append(self.dispatch("cooldown"))

        self.server.memory.notes[NOTE] = [AFTER]
        self.server.intercept = None
        self.now = TTL + LIMITS.cooldown_seconds
        rows.append(self.dispatch("recovery"))
        rows.append(self.dispatch("outage"))  # Redelivery after recovery
        self.now += 1
        rows.append(self.dispatch("disabled", enabled=False))
        return rows
