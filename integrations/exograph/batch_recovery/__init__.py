"""Read-only check of one approved local batch against its existing CLI baseline."""
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from examples.exograph_retry_executor.reader import checksum, require
from integrations.exograph.preflight.capabilities import Build
from integrations.exograph.reconciliation.cross_check import WRITE_ID
from providers.contract import strict_json


def _batch_help(text):
    return (text.startswith("exograph reconcile-append capture|check FILE ")
            and "1 to 50 observations in order" in text)


@dataclass(frozen=True, repr=False)
class _Attempt:
    binary: Path
    root: Path
    actor: str
    baseline: Path
    request: bytes
    stamps: tuple


def _stamp(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode))
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size


def _scope(binary, root, baseline):
    for path in (binary, root, baseline):
        require(path.is_absolute() and path.resolve(strict=True) == path)
    info = root.stat()
    saved = baseline.lstat()
    require(stat.S_ISDIR(info.st_mode) and root not in baseline.parents
            and saved.st_uid == os.geteuid() and saved.st_nlink == 1
            and not saved.st_mode & 0o077 and 0 < saved.st_size <= 150)
    return (info.st_dev, info.st_ino, _stamp(root / "exograph.toml"),
            _stamp(binary), _stamp(baseline))


def _draft(request):
    require(type(request) is bytes and len(request) <= 256 * 1024)
    draft = strict_json(request.decode())
    require(type(draft) is dict and set(draft) == {"vault", "note", "expected_checksum", "observations"}
            and re.fullmatch(r"sha256:[0-9a-f]{64}", draft["expected_checksum"]))
    for key in ("vault", "note"):
        path = Path(draft[key])
        require(path.parts and not path.is_absolute() and ".." not in path.parts
                and str(path) == draft[key])
    batch = draft["observations"]
    require(type(batch) is list and 2 <= len(batch) <= 50)
    for obs in batch:
        require(type(obs) is dict and set(obs) == {"category", "text", "provenance", "unsourced"}
                and obs["category"] in ("decision", "observation", "hypothesis")
                and obs["provenance"] in ("stated", "inferred", "hunch"))
        for field in ("text", "unsourced"):
            value = obs[field]
            require(type(value) is str and value and value.strip() == value
                    and len(value.splitlines()) == 1)
    return draft


def bind(binary, build, root, actor, baseline, request):
    """Pin the successful private capture before delivery. None means stop."""
    try:
        _draft(request)
        require(re.fullmatch(r"agent:[a-z0-9][a-z0-9-]*", actor))
        stamps = _scope(binary, root, baseline)
        require(os.access(binary, os.X_OK) and 0 < binary.stat().st_size <= 128 * 1024**2)
        host = os.uname()
        require(build == Build(sha256(binary.read_bytes()).hexdigest(), host.sysname, host.machine)
                and _scope(binary, root, baseline) == stamps)
        return _Attempt(binary, root, actor, baseline, request, stamps)
    except (OSError, RuntimeError, TypeError, ValueError, AttributeError):
        return None


def _author(status, actor, vault):
    server, author = status["server"], status["author"]
    require("error" not in status and server["identity_trust"] == "local"
            and server["chain"] == [actor] and author["chain"] == [actor]
            and author["actor"] == actor and author["origin"] == "record"
            and author["identity_trust"] == "local" and re.fullmatch("[0-9a-f]{8}", author["id"]))
    for key in ("vaults", "write_vaults"):
        require(type(server[key]) is list and vault in server[key])
    return author


def _readback(page, target, draft, author, answer):
    text, rows = page["text"], page["lines"]
    loc = dict(target, checksum=checksum(text.encode()))
    require(page["loc"] == loc and page["vaults"] == [target["vault"]]
            and page["truncated"] is False and page.get("cut", False) is False
            and page.get("incomplete", False) is False and page.get("more", False) is False
            and "next" not in page and page["drift"] == [] and "error" not in page
            and type(rows) is list and text.endswith("\n") and "\r" not in text)
    # This adapter accepts the worker's simple, final Observations section.
    # Count physical occurrences independently of the CLI's detailed rows.
    head, section = text.split("## Observations\n\n")
    lines = section.splitlines(keepends=True)
    first = head.count("\n") + 3
    require(head.endswith("\n") and len(rows) == len(lines) and first - 1 + len(lines) <= 2000)
    occurrences = []
    for number, (line, row) in enumerate(zip(lines, rows), first):
        require(line.startswith("- [") and line.endswith("\n"))
        line_id = sha256(line[2:-1].encode()).hexdigest()[:12]
        location = row["loc"]
        require(location == dict(loc, lines=[number, number], line_id=line_id)
                and all(type(n) is int for n in location["lines"])
                and WRITE_ID.fullmatch(row["write_id"])
                and int(row["write_id"].split(".")[1]) <= 2**32 - 1
                and row["author"]["origin"] == "record")
        occurrences.append(dict(line=number, line_id=line_id))

    original = draft["expected_checksum"]
    if answer == {"status": "unchanged"}:
        require(loc["checksum"] == original)
        return "unchanged"

    batch = draft["observations"]
    written = answer["written"]
    count = len(batch)
    require(set(answer) == {"status", "write_id", "written"} and answer["status"] == "matched"
            and loc["checksum"] != original and len(rows) >= count
            and written == occurrences[-count:] and all(type(w["line"]) is int for w in written))
    # Require exactly this suffix against the original bytes. Extra appends
    # (even unrelated ones) leave this narrower adapter without a verdict.
    prefix = head + "## Observations\n\n" + "".join(lines[:-count])
    require(checksum(prefix.encode()) == original
            and all(row["write_id"] != answer["write_id"] for row in rows[:-count]))
    day = rows[-1]["written"]
    require(date.fromisoformat(day).isoformat() == day)
    stamp = f"(by:{author['actor'].split(':')[1]}@{author['id']} {day})"
    for obs, row, line in zip(batch, rows[-count:], lines[-count:]):
        expected = (f"- [{obs['category']}] {obs['text']} #{obs['provenance']} {stamp}"
                    f" (unsourced - owner fiat, {obs['unsourced']}) ({day})\n")
        require(line == expected and row["write_id"] == answer["write_id"]
                and row["author"] == author and row["written"] == row["date"] == day
                and row["sources"] == [] and all(row[k] == obs[k] for k in
                                                  ("category", "provenance", "unsourced")))
    return "matched"


def check(attempt, *, authorized):
    """Return only matched, unchanged or hold to the owner of this attempt."""
    try:
        require(type(attempt) is _Attempt)
        draft = _draft(attempt.request)
        target = {k: draft[k] for k in ("vault", "note")}
        flags = ("--root", attempt.root, "--as", attempt.actor)
        deadline = monotonic() + 30

        def validate():
            require(authorized(attempt) is True
                    and _scope(attempt.binary, attempt.root, attempt.baseline) == attempt.stamps
                    and monotonic() < deadline)

        def run(*args, data=b""):
            validate()
            result = subprocess.run(
                [attempt.binary, *args], cwd=home, env={"HOME": home, "TMPDIR": home},
                input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                check=True, timeout=deadline - monotonic())
            require(len(result.stdout) <= 256 * 1024)
            return result.stdout.decode()

        with TemporaryDirectory() as home:
            require(_batch_help(run("reconcile-append", "--help")))
            status = strict_json(run("call", *flags, "status", '{"verbosity":"detailed"}'))
            author = _author(status, attempt.actor, target["vault"])
            answer = strict_json(run("reconcile-append", "check", attempt.baseline, *flags,
                                     data=attempt.request))
            require(answer.get("status") in ("unchanged", "matched"))
            query = json.dumps(dict(target, verbosity="detailed", max_lines=2000))
            page = strict_json(run("call", *flags, "read", query))
            outcome = _readback(page, target, draft, author, answer)
            validate()
            return outcome
    except Exception:
        # A refusal, timeout, invalid answer or failed policy lookup is
        # inconclusive. Diagnostics can contain private note or launch data.
        return "hold"
