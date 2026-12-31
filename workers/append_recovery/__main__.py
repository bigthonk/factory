"""Opt-in, isolated Exograph 0.2.0 trials. No live configuration or credentials."""
import argparse
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from examples.exograph_retry_executor.executor import Diagnostic, Local
from examples.exograph_retry_executor.reader import checksum, require, verify_sync
from integrations.exograph.append import Approval, Destination, Record, Snapshot
from integrations.exograph.worker_write.service import CONFIG, VAULT, WRITERS
from providers.contract import strict_json

from . import Attempt, Decision, Handoff
from .checkpoint import Checkpoint


DEST = Destination("team", "repositories/sample/export/issues/7.jsonl")
PLACE = dict(vault=VAULT, note="repositories/sample/export/issues/7.md")
SCOPE = "disposable/team/smoke/writer-a"
WRITER, PEER = WRITERS
ENTRY = Record("attempt-7", "proof-7", WRITER, "Keep input order.")
PLAIN = ENTRY.content
MARKED = f"{ENTRY.attempt} {ENTRY.evidence} {PLAIN}"
DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
LINE = re.compile(
    r"- \[decision\] (" + re.escape(PLAIN) + "|" + re.escape(MARKED)
    + r") #stated \(by:(writer-[ab])@([0-9a-f]{8}) " + DATE
    + r"\) \(unsourced - owner fiat, Synthetic fixture\) \(" + DATE + r"\)")


def observations(text):
    """Strict decoder just for the two possible synthetic observation texts."""
    header, separator, tail = text.partition("## Observations\n\n")
    require(separator and "- [decision]" not in header and tail.endswith("\n"))
    for number, line in enumerate(tail[:-1].split("\n"), header.count("\n") + 3):
        match = LINE.fullmatch(line)
        require(match)
        yield number, line, match[1], "agent:" + match[2], match[3]


class Trial:
    def __init__(self, local, case):
        self.local, self.case = local, case
        self.config = local.home / "store/exograph.toml"
        self.config.parent.mkdir()
        self.config.write_text(CONFIG, encoding="utf-8")
        self.sends = []
        self.hidden = False

    def call(self, actor, tool, *, discard=False, **args):
        data = self.local.command("call", "--root", "store", "--as", actor, tool,
                                  json.dumps(args), discard=discard)
        if not discard:
            return strict_json(data.decode())

    def write(self, actor, text, *, discard=False, **options):
        observation = dict(category="decision", text=text, provenance="stated",
                           unsourced="Synthetic fixture")
        return self.call(actor, "note_append", observations=[observation], discard=discard,
                         **PLACE, **options)

    def read(self, destination):
        require(destination == DEST)
        try:
            page = self.call(WRITER, "read", **PLACE)
        except subprocess.CalledProcessError as error:
            # 0.2.0 can hide a note from a former team member as not_found.
            self.hidden = strict_json(error.stdout.decode())["error"]["code"] == "not_found"
            raise PermissionError from None
        text = page["text"]
        version = checksum(text.encode())
        require(page["loc"] == dict(PLACE, checksum=version) and page["vaults"] == [VAULT]
                and page["truncated"] is False and page.get("cut", False) is False
                and "next" not in page and page["drift"] == [] and "error" not in page)
        records = tuple(Record(ENTRY.attempt, ENTRY.evidence, actor, PLAIN)
                        for _, _, value, actor, _ in observations(text) if value == MARKED)
        return Snapshot(DEST, version, records)

    def append(self, destination, record, *, expected):
        require(destination == DEST and record == ENTRY)
        self.sends.append(expected)
        if len(self.sends) == 2:
            require(self.case == "dropped")
            self.write(WRITER, MARKED, expected_checksum=expected)
            return
        require(len(self.sends) == 1)
        if self.case == "competitor":
            self.write(PEER, MARKED, expected_checksum=expected)
        elif self.case != "dropped":
            value = PLAIN if self.case == "prior_identical" else MARKED
            self.write(WRITER, value, expected_checksum=expected, discard=True)
            if self.case == "access_lost":
                # Remove the first agent's team membership in this fixture only.
                changed = CONFIG.replace('owner = "team:smoke"\nteams = ["smoke"]',
                                         'owner = "person:ada"\nteams = []', 1)
                self.config.write_text(changed, encoding="utf-8")
        raise TimeoutError

    def verify(self, expected):
        """Independent observer after recovery. No results go back to the worker."""
        root = self.local.home / "store"
        vault = root / "vaults" / VAULT
        note = vault / PLACE["note"]
        data = note.read_bytes()
        rows = list(observations(data.decode()))
        require([(value, actor) for _, _, value, actor, _ in rows] == expected)
        require(not (root / "index").exists())
        report = self.local.command("sync", "--root", "store", "--no-fetch")
        verify_sync(strict_json(report.decode()), len(rows))
        require((root / "index").is_dir() and note.read_bytes() == data)
        page = self.call(PEER, "search", query=PLAIN, mode="literal", scope=["notes"],
                         vault=[VAULT], verbosity="detailed")
        require(page["more"] is False and page["vaults"] == [VAULT]
                and not page.get("incomplete") and not page.get("partial_match")
                and len(page["hits"]) == len(rows))
        journal = {}
        for path in (vault / ".exograph/writes").glob("*/*.jsonl"):
            for raw in path.read_bytes().splitlines():
                row = strict_json(raw.decode())
                require(row["order"] not in journal)
                journal[row["order"]] = row
        require(len(journal) == len(rows))
        hits = sorted(page["hits"], key=lambda hit: hit["loc"]["lines"])
        ids, writes = set(), set()
        for order, (hit, (number, line, _, actor, author)) in enumerate(zip(hits, rows), 1):
            loc, cited, row = hit["loc"], hit["line"], journal[order]
            line_id = loc["line_id"]
            require(re.fullmatch("[0-9a-f]{12}", line_id)
                    and loc == dict(PLACE, checksum=checksum(data), lines=[number, number],
                                    line_id=line_id)
                    and cited["loc"] == loc and hit["text"] == [line]
                    and hit["by"]["actor"] == cited["author"]["actor"] == actor
                    and cited["author"]["id"] == row["author"] == author
                    and row["note"] == PLACE["note"] and row["vault"] == VAULT
                    and row["lines"] == [line] and row["id"] == cited["write_id"]
                    and row["id"] not in writes)
            ids.add(line_id)
            writes.add(row["id"])
        if self.case == "prior_identical":
            require(rows[0][1] == rows[1][1] and len(ids) == 1)
        return dict(physical=len(rows), citations=len(hits), distinct_line_ids=len(ids),
                    distinct_writes=len(writes))


def run(binary, case, decision):
    with TemporaryDirectory() as folder:
        local = Local(binary, Path(folder), monotonic() + 30, Diagnostic())
        require(local.command("--version").strip() == b"exograph 0.2.0")
        trial = Trial(local, case)
        seed = trial.write(WRITER, PLAIN, title="Trial")
        before = trial.read(DEST)
        require(before.checksum == seed["checksum"] and before.records == ())
        attempt = Attempt(SCOPE, before, ENTRY)
        approvals = {ENTRY.attempt: Approval(DEST, ENTRY, True)}
        client = Handoff(local.home / "ledger.sqlite", "sample/export", 7, approvals.get,
                         trial, scope=SCOPE)
        if case == "replacement":
            current = "first"

            def owns(owner, repository, issue):
                return (owner, repository, issue) == (current, "sample/export", 7)

            require(Checkpoint(client, current, owns).send_once(attempt) == "review")
            del client, attempt
            current = "next"
            for scope in (SCOPE + "-renamed", SCOPE, SCOPE):
                successor = Handoff(local.home / "ledger.sqlite", "sample/export", 7,
                                    approvals.get, trial, scope=scope)
                result = Checkpoint(successor, current, owns).restore(ENTRY.attempt, ENTRY.evidence)
                require(result.status == ("hold" if scope != SCOPE else "already_recorded"))
        else:
            require(client.send_once(attempt) == "review")
            result = client.recover(attempt)
        require(trial.hidden == (case == "access_lost") and trial.sends == [before.checksum])
        expected = before.checksum if decision == "retry_original" else None
        require(result == Decision(decision, expected))
        if result.status == "retry_original":
            require(client.send_once(attempt) == "verified")
            require(trial.sends == [before.checksum] * 2)
        value = PLAIN if case == "prior_identical" else MARKED
        author = PEER if case == "competitor" else WRITER
        counts = trial.verify([(PLAIN, WRITER), (value, author)])
        return dict(case=case, decision=result.status, retries=len(trial.sends) - 1, **counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    binary = parser.parse_args().binary
    if not binary.is_absolute() or not binary.is_file():
        parser.error("supply an absolute path to a trusted Exograph executable")
    for case, decision in (("prior_identical", "hold"), ("dropped", "retry_original"),
                           ("lost_reply", "already_recorded"), ("competitor", "hold"),
                           ("access_lost", "hold"), ("replacement", "already_recorded")):
        try:
            print(json.dumps(run(binary, case, decision)))
        except Exception:
            parser.exit(1, f"{case}: incomplete trial\n")


if __name__ == "__main__":
    main()
