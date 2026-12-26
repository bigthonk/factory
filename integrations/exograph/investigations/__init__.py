"""Accept an approved Exograph investigation, run its local test and keep the evidence."""
import fcntl
import hashlib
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
from integrations.exograph.investigations.evidence import HERE, TESTS, result, seal
from integrations.exograph.investigations.request import (
    LIMIT, RequestError, canonical, check_test, content, digest, is_id, is_text, load_config,
    load_json, parse_request, read_file,
)

MARKER = "FACTORY_INVESTIGATION"
ROOT = HERE.parents[2]
EVIDENCE_LIMIT = 1024 * 1024  # A request, a trace and saved records, all escaped to ASCII.
SOURCES = ("integrations/exograph/append/__init__.py",
           "integrations/exograph/investigations/evidence.py")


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
    if set(request["outcome_rules"]) - set(TESTS[request["test_id"]].observations):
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
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, content TEXT NOT NULL, queue_item TEXT NOT NULL UNIQUE)""")
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                request_id TEXT NOT NULL REFERENCES requests (id), number INTEGER NOT NULL,
                running INTEGER NOT NULL, home TEXT NOT NULL, evidence TEXT NOT NULL,
                PRIMARY KEY (request_id, number))""")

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
    def _accepted(db, request_id):
        row = db.execute("SELECT content FROM requests WHERE id = ?", (request_id,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _attempts(db, request_id):
        return [json.loads(row[0]) for row in db.execute(
            "SELECT evidence FROM attempts WHERE request_id = ? ORDER BY number", (request_id,))]

    @staticmethod
    def _finished(request, attempts):
        """An observation is final. Without one, a retry may use what is left of the limit."""
        return bool(attempts) and (attempts[-1]["observation"] is not None
                                   or len(attempts) >= request["max_attempts"])

    def _reserved(self, db, project, request_id):
        """Attempts that other requests have used or may still use."""
        total = 0
        for other, text in db.execute("SELECT id, content FROM requests").fetchall():
            saved = json.loads(text)
            if other != request_id and saved["project"] == project:
                attempts = self._attempts(db, other)
                total += (len(attempts) if self._finished(saved["request"], attempts)
                          else saved["request"]["max_attempts"])
        return total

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
            saved = self._accepted(db, request["id"])
            if saved:
                if (saved["project"], saved["request"]) != (project, request):
                    return decision("denied", request["id"], ["request_id_reused"])
                return decision("accepted", request["id"], queue_item=saved["queue_item"],
                                duplicate=True)
            denied, held, approval = authorize(
                request, project, config, self._reserved(db, project, request["id"]))
            if approval and db.execute("SELECT 1 FROM requests WHERE queue_item = ?",
                                       (approval["queue_item"],)).fetchone():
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
                # Nobody else holds the lock, so an attempt still marked running was abandoned.
                for (home,) in db.execute("SELECT home FROM attempts WHERE running").fetchall():
                    shutil.rmtree(self.state / home, ignore_errors=True)
                db.execute("UPDATE attempts SET running = 0")
                saved = self._accepted(db, request_id)
                if not saved:
                    return decision("denied", request_id, ["request_unknown"])
                attempts = self._attempts(db, request_id)
                if self._finished(saved["request"], attempts):
                    return result(attempts[-1], digest(attempts[-1]))
                denied, held, approval = authorize(
                    saved["request"], saved["project"], config,
                    self._reserved(db, saved["project"], request_id))
                if approval and approval["digest"] != digest(saved):
                    held.append("approval_mismatch")
                if denied or held:
                    return decision("denied" if denied else "held", request_id, denied + held)
                number, home = len(attempts) + 1, f"attempt-{uuid4().hex}"
                known = (saved, dict(id=approval["id"], digest=approval["digest"]), number,
                         f"sha256:{digest(attempts[-1])}" if attempts else None,
                         _source_digests(saved["test"]["id"]))
                # Assume the worst first, so a crash leaves an honest record of this attempt.
                db.execute("INSERT INTO attempts VALUES (?, ?, 1, ?, ?)", (
                    request_id, number, home, canonical(seal(*known, "interrupted", None, None))))
            evidence = seal(*known, *self._execute(saved["test"], self.state / home, lock))
            with self._transaction() as db:
                db.execute("""UPDATE attempts SET running = 0, evidence = ?
                              WHERE request_id = ? AND number = ?""",
                           (canonical(evidence), request_id, number))
            return result(evidence, digest(evidence))

    @staticmethod
    def _execute(test, home, lock):
        """Run the registered script in an empty home. It never sees any request text.

        The script exits when its standard input closes, so it cannot outlive this process for
        long. Until it exits it shares the lock, so no other attempt can start.
        """
        seconds = test["timeout_seconds"]
        home.mkdir(mode=0o700)
        try:
            child = subprocess.Popen(
                [sys.executable, "-I", "-B", str(TESTS[test["id"]].script), test["subject"],
                 str(seconds)],
                cwd=home, env={"HOME": str(home), "PATH": os.defpath, MARKER: "1"},
                pass_fds=(lock.fileno(),), start_new_session=True,
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
            if db.execute("SELECT 1 FROM attempts WHERE request_id = ? AND running",
                          (request_id,)).fetchone():
                raise ValueError("an attempt is running or was interrupted, so use run first")
            return self._attempts(db, request_id)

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


def _source_digests(test_id):
    names = (*SOURCES, TESTS[test_id].script.relative_to(ROOT).as_posix())
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in names}


def _rows(path):
    """Read a small JSONL file of objects. Return None if it is absent or damaged."""
    try:
        with path.open("rb") as file:
            data = file.read(LIMIT + 1)
        rows = [json.loads(line) for line in data.decode("ascii").splitlines()]
    except (OSError, ValueError, RecursionError):
        return None
    return rows if len(data) <= LIMIT and all(type(row) is dict for row in rows) else None


def _check_evidence(raw):
    """Validate the fields that others are derived from, then recompute the whole file."""
    evidence = json.loads(raw.decode("ascii"))
    request, test, approval = (dict(evidence[key]) for key in ("request", "test", "approval"))
    parse_request(request)
    if test.pop("id") != request["test_id"]:
        raise ValueError("evidence is for a different test")
    check_test(request["test_id"], test)
    agreed = content(evidence["project"], evidence["queue_item"], request, test)
    if not is_text(agreed["project"]) or not is_text(agreed["queue_item"]):
        raise ValueError("evidence names no project or queue item")
    if set(approval) != {"id", "digest"} or not is_id(approval["id"]):
        raise ValueError("evidence names no approval")
    if approval["digest"] != digest(agreed):
        raise ValueError("the approval covers different content")
    number, previous = evidence["attempt"], evidence["previous"]
    if type(number) is not int or not 1 <= number <= request["max_attempts"]:
        raise ValueError("invalid attempt number")
    if (previous is None) != (number == 1):
        raise ValueError("the attempt history is incomplete")
    sources = evidence["sources"]
    if set(sources) != set(_source_digests(request["test_id"])) or not all(map(_is_hash,
                                                                               sources.values())):
        raise ValueError("evidence does not identify its sources")
    trace, saved = evidence["trace"], evidence["saved"]
    if not all(rows is None or type(rows) is list and all(type(row) is dict for row in rows)
               for rows in (trace, saved)):
        raise ValueError("invalid trace or saved records")
    rebuilt = seal(agreed, approval, number, previous, sources, evidence["execution"], trace, saved)
    if raw != canonical(rebuilt).encode("ascii"):
        raise ValueError("the outcome does not follow from the evidence")
    return evidence, agreed


def _is_hash(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def verify(directory):
    """Recompute an exported result from its evidence alone, back to the first attempt."""
    directory = Path(directory)
    latest = load_json(directory / "result.json")
    try:
        reference, later, outcomes = latest["result_refs"][0], None, []
        while reference is not None:
            name = reference[len("sha256:"):]
            if reference != f"sha256:{name}" or not _is_hash(name):
                raise ValueError("invalid reference")
            raw = read_file(directory / "evidence" / f"{name}.json", EVIDENCE_LIMIT)
            if hashlib.sha256(raw).hexdigest() != name:
                raise ValueError("evidence does not match its reference")
            evidence, agreed = _check_evidence(raw)
            if later is None:
                if canonical(latest) != canonical(result(evidence, name)):
                    raise ValueError("the result does not match its evidence")
            elif (evidence["attempt"] != later[0]["attempt"] - 1 or agreed != later[1]
                    or evidence["observation"] is not None):
                raise ValueError("the attempt history is inconsistent")
            outcomes.insert(0, evidence["outcome"])
            reference, later = evidence["previous"], (evidence, agreed)
    except (KeyError, IndexError, TypeError, AttributeError, UnicodeError, RecursionError):
        raise ValueError("malformed export") from None
    return dict(verified=True, request_id=latest["request_id"], outcome=latest["outcome"],
                attempts=outcomes)
