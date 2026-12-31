"""Accept an approved Exograph investigation, run its local test and keep the evidence."""
import fcntl
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from dispatcher.plan import plan
from integrations.exograph.investigations.evidence import TESTS, result, seal, source_digests
from integrations.exograph.investigations.request import (
    LIMIT, RequestError, canonical, check_content, content, digest, is_id, load_config,
    parse_json, parse_request, unknown_observations,
)
from integrations.exograph.investigations.checks import check_history, reading, verify

__all__ = ["Desk", "authorize", "decision", "load_config", "verify"]
MARKER = "FACTORY_INVESTIGATION"
SCHEMA = {
    "requests": """CREATE TABLE requests (
        id TEXT PRIMARY KEY, content TEXT NOT NULL, queue_item TEXT NOT NULL UNIQUE)""",
    "attempts": """CREATE TABLE attempts (
        request_id TEXT NOT NULL, number INTEGER NOT NULL, running INTEGER NOT NULL,
        home TEXT NOT NULL, evidence TEXT NOT NULL, PRIMARY KEY (request_id, number))""",
}


def decision(status, request_id, reasons=(), **details):
    return dict(version=1, request_id=request_id, status=status, reasons=list(reasons), **details)


def _queue_reasons(queue, item):
    planned = plan(queue)
    if any(row["issue"] == item for row in planned["assigned"]):
        return []
    return next((["queue:" + reason["code"] for reason in row["reasons"]]
                 for row in planned["deferred"] if row["issue"] == item), ["queue:not_queued"])


def authorize(request, project, config, reserved):
    """Check one request against the operator's current files. Return (denied, held, approval)."""
    policy, denied, held = config.policy, [], []
    if project != policy["project"]:
        denied.append("project_not_allowed")
    if request["max_attempts"] > policy["max_attempts"]:
        denied.append("attempt_limit")
    settings = policy["tests"].get(request["test_id"])
    if settings is None:
        return denied + ["test_not_allowed"], held, None
    if unknown_observations(request):
        denied.append("unknown_observation")
    if reserved + request["max_attempts"] > policy["attempt_quota"]:
        held.append("quota_exhausted")

    rows = [row for row in config.approvals
            if row["request_id"] == request["id"] and row["approver"] in policy["approvers"]]
    matching = [row for row in rows if row["digest"] == digest(
        content(project, row["queue_item"], request, settings))]
    if any(row["decision"] == "reject" for row in matching):
        return denied + ["approval_rejected"], held, None
    if not matching:
        approved = any(row["decision"] == "approve" for row in rows)
        return denied, held + ["approval_mismatch" if approved else "approval_required"], None
    if len({row["queue_item"] for row in matching}) > 1:
        return denied, held + ["approval_ambiguous"], None
    return denied, held + _queue_reasons(config.queue, matching[0]["queue_item"]), matching[0]


class Desk:
    """One project's private record of accepted requests and every attempt."""

    def __init__(self, state):
        self.state = Path(state).resolve()
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._transaction() as db:
            # Never recreate a missing table, which would forget attempts and limits.
            if self._schema(db) == ({}, 0):
                for statement in SCHEMA.values():
                    db.execute(statement)
                db.execute("PRAGMA user_version = 1")
            self._load(db)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.state / "journal.sqlite")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @contextmanager
    def _runner(self):
        """Yield the lock to the only runner, or None. The test process holds it too."""
        with (self.state / "runner.lock").open("w") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield None
            else:
                yield file

    @staticmethod
    def _schema(db):
        found = db.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL")
        return dict(found.fetchall()), db.execute("PRAGMA user_version").fetchone()[0]

    def _load(self, db):
        """Check the whole journal. Return {request id: (approved content, evidence so far)}.

        Call this first in every transaction. Nothing may rely on an unchecked record.
        """
        if self._schema(db) != (SCHEMA, 1):
            raise ValueError("the journal is damaged or from another version")
        journal, total = {}, 0
        with reading("journal"):
            for name, text, item in db.execute("SELECT * FROM requests").fetchall():
                saved = check_content(parse_json(text.encode("ascii")))
                rows = db.execute("SELECT number, running, home, evidence FROM attempts "
                                  "WHERE request_id = ? ORDER BY number", (name,)).fetchall()
                history = check_history([row[3].encode("ascii") for row in rows])
                sound = ((saved["request"]["id"], saved["queue_item"]) == (name, item)
                         and text == canonical(saved))
                for (number, running, home, _), evidence in zip(rows, history):
                    sound = (sound and number == evidence["attempt"]
                             and all(evidence[key] == saved[key] for key in saved)
                             and re.fullmatch("attempt-[0-9a-f]{32}", home) and (
                                 running == 0 or running == 1 and number == len(rows)
                                 and evidence["execution"] == "interrupted"))
                if not sound:
                    raise ValueError("the journal is damaged")
                journal[name], total = (saved, history), total + len(rows)
            counts = db.execute("SELECT COUNT(*), COUNT(DISTINCT home), "
                                "COALESCE(SUM(running), 0) FROM attempts").fetchone()
            if counts[:2] != (total, total) or counts[2] > 1:
                raise ValueError("the journal is damaged")
        return journal

    @staticmethod
    def _finished(request, attempts):
        """An observation is final. Without one, a retry may use what is left of the limit."""
        return bool(attempts) and (attempts[-1]["observation"] is not None
                                   or len(attempts) >= request["max_attempts"])

    def _reserved(self, journal, project, request_id):
        """Attempts that other requests have used or may still use."""
        return sum(len(attempts) if self._finished(saved["request"], attempts)
                   else saved["request"]["max_attempts"]
                   for name, (saved, attempts) in journal.items()
                   if name != request_id and saved["project"] == project)

    def intake(self, value, project, config):
        """Map a request to its queue item once. A redelivery gets the same answer."""
        try:
            request = parse_request(value)
        except RequestError as error:
            name = value.get("id") if type(value) is dict else None
            return decision("denied", name if is_id(name) else None, ["invalid_request"],
                            detail=str(error))
        if MARKER in os.environ:
            return decision("denied", request["id"], ["recursive_request"])
        with self._transaction() as db:
            journal = self._load(db)
            if request["id"] in journal:
                saved, _ = journal[request["id"]]
                if (saved["project"], saved["request"]) != (project, request):
                    return decision("denied", request["id"], ["request_id_reused"])
                return decision("accepted", request["id"], queue_item=saved["queue_item"],
                                duplicate=True)
            denied, held, approval = authorize(
                request, project, config, self._reserved(journal, project, request["id"]))
            if approval and any(saved["queue_item"] == approval["queue_item"]
                                for saved, _ in journal.values()):
                denied.append("queue_item_taken")
            if denied or held:
                return decision("denied" if denied else "held", request["id"], denied + held)
            item = approval["queue_item"]
            settings = config.policy["tests"][request["test_id"]]
            db.execute("INSERT INTO requests VALUES (?, ?, ?)",
                       (request["id"], canonical(content(project, item, request, settings)), item))
            return decision("accepted", request["id"], queue_item=item, duplicate=False)

    def run(self, request_id, config):
        """Make at most one attempt. Return its result, or a decision that nothing ran."""
        if MARKER in os.environ:
            return decision("denied", request_id, ["recursive_request"])
        with self._runner() as lock:
            if lock is None:
                return decision("held", request_id, ["runner_busy"])
            with self._transaction() as db:
                journal = self._load(db)
                # Nobody else holds the lock, so an attempt still marked running was abandoned.
                for (home,) in db.execute("SELECT home FROM attempts WHERE running").fetchall():
                    shutil.rmtree(self.state / home, ignore_errors=True)
                db.execute("UPDATE attempts SET running = 0")
                if request_id not in journal:
                    return decision("denied", request_id, ["request_unknown"])
                saved, attempts = journal[request_id]
                if self._finished(saved["request"], attempts):
                    return result(attempts[-1], digest(attempts[-1]))
                denied, held, approval = authorize(
                    saved["request"], saved["project"], config,
                    self._reserved(journal, saved["project"], request_id))
                if approval and approval["digest"] != digest(saved):
                    held.append("approval_mismatch")
                if denied or held:
                    return decision("denied" if denied else "held", request_id, denied + held)
                number, home = len(attempts) + 1, f"attempt-{uuid4().hex}"
                known = (saved, dict(id=approval["id"], digest=approval["digest"]), number,
                         f"sha256:{digest(attempts[-1])}" if attempts else None,
                         source_digests(saved["test"]["id"]))
                # Assume the worst first, so a crash leaves an honest record of this attempt.
                db.execute("INSERT INTO attempts VALUES (?, ?, 1, ?, ?)", (
                    request_id, number, home, canonical(seal(*known, "interrupted", None, None))))
            evidence = seal(*known, *self._execute(saved["test"], self.state / home, lock))
            with self._transaction() as db:
                journal = self._load(db)
                row = db.execute(
                    "SELECT running, home, evidence FROM attempts WHERE request_id = ? AND number = ?",
                    (request_id, number)).fetchone()
                placeholder = canonical(seal(*known, "interrupted", None, None))
                if (request_id not in journal or row is None or row[0] != 1 or row[1] != home
                        or row[2] != placeholder):
                    raise ValueError("the running attempt is no longer this attempt")
                updated = db.execute(
                    """UPDATE attempts SET running = 0, evidence = ?
                       WHERE request_id = ? AND number = ? AND running = 1 AND home = ?""",
                    (canonical(evidence), request_id, number, home))
                if updated.rowcount != 1:
                    raise ValueError("the journal does not hold this attempt")
                stored = db.execute(
                    "SELECT evidence, running FROM attempts WHERE request_id = ? AND number = ?",
                    (request_id, number)).fetchone()
                if stored is None or stored[0] != canonical(evidence) or stored[1] != 0:
                    raise ValueError("the journal does not hold this result")
            return result(evidence, digest(evidence))

    @staticmethod
    def _execute(test, home, lock):
        """Run the registered script in an empty home. It never sees any request text.

        The script exits when its standard input closes, so it cannot outlive this process for
        long. Until it exits it shares the lock, so no other attempt can start.
        """
        seconds = test["timeout_seconds"]
        try:
            try:
                home.mkdir(mode=0o700)
                child = subprocess.Popen(
                    [sys.executable, "-I", "-B", str(TESTS[test["id"]].script), test["subject"],
                     str(seconds)],
                    cwd=home, env={"HOME": str(home), "PATH": os.defpath, MARKER: "1"},
                    pass_fds=(lock.fileno(),), start_new_session=True,
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                return "not_started", None, None
            try:
                status = "completed" if child.wait(timeout=seconds) == 0 else "error"
            except subprocess.TimeoutExpired:
                status = "timeout"
            finally:
                if child.returncode is None:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
                child.stdin.close()
            return status, _rows(home / "trace.jsonl"), _rows(home / "saved.jsonl")
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def history(self, request_id):
        """Return the evidence for every attempt, oldest first."""
        with self._transaction() as db:
            _, attempts = self._load(db).get(request_id, (None, []))
            if db.execute("SELECT 1 FROM attempts WHERE request_id = ? AND running",
                          (request_id,)).fetchone():
                raise ValueError("an attempt is running or was interrupted, so use run first")
            return attempts

    def export(self, request_id, directory):
        """Write the latest result and the evidence for every attempt to a new directory."""
        attempts = self.history(request_id)
        if not attempts:
            raise ValueError("no attempt has been made, so there is no result")
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=True)
        (directory / "evidence").mkdir(mode=0o700)
        for evidence in attempts:
            path = directory / "evidence" / f"{digest(evidence)}.json"
            path.write_text(canonical(evidence), encoding="ascii")
        latest = result(attempts[-1], digest(attempts[-1]))
        (directory / "result.json").write_text(json.dumps(latest, indent=2) + "\n",
                                               encoding="ascii")
        return latest


def _rows(path):
    """Read a small strict JSONL file of objects. Return None if it is absent or damaged."""
    try:
        with path.open("rb") as file:
            data = file.read(LIMIT + 1)
        rows = [parse_json(line) for line in data.splitlines()]
    except (OSError, ValueError, RecursionError):
        return None
    return rows if len(data) <= LIMIT and all(type(row) is dict for row in rows) else None
