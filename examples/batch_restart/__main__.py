"""Exercise one real, disposable local batch across a launcher restart."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from examples.exograph_retry_executor.executor import Diagnostic, Local
from examples.exograph_retry_executor.reader import checksum, require
from integrations.exograph.batch_recovery import _batch_help
from integrations.exograph.batch_recovery.__main__ import BATCH, _files
from integrations.exograph.preflight.capabilities import _snapshot
from integrations.exograph.reconciliation.cross_check import WRITE_ID
from providers.contract import strict_json
from workers.append_recovery.__main__ import DEST, PLACE, PLAIN, Trial, WRITER
from workers.leases import LEASE_MINUTES, Leases

from .competing import compete, interpreter
from .launcher import DELIVERY


REORDERED = [BATCH[1], BATCH[0], BATCH[2]]


def readback(root, original, sent, observations=BATCH):
    """Test observer only. Reconstruct the exact suffix from the physical journal."""
    vault = root / "vaults" / PLACE["vault"]
    note = (vault / PLACE["note"]).read_bytes()
    records = {}
    for path in (vault / ".exograph/writes").rglob("*.jsonl"):
        for raw in path.read_bytes().splitlines(keepends=True):
            require(raw.endswith(b"\n"))
            row = strict_json(raw.decode())
            order = row["order"]
            require(type(order) is int and order not in records and WRITE_ID.fullmatch(row["id"])
                    and row["vault"] == PLACE["vault"] and row["note"] == PLACE["note"])
            records[order] = row

    seed = records[1]
    author = seed["author"]
    require(re.fullmatch("[a-f0-9]{8}", author) and seed["before"] is None
            and seed["after"] == checksum(original) and len(seed["lines"]) == 1
            and original.endswith((seed["lines"][0] + "\n").encode()))
    if not sent:
        require(len(records) == 1 and note == original)
        return 0, 0

    batch = records[2]
    lines = batch["lines"]
    require(len(records) == 2 and seed["id"] != batch["id"] and batch["author"] == author
            and batch["before"] == checksum(original) and batch["after"] == checksum(note)
            and len(lines) == len(observations)
            and original + ("\n".join(lines) + "\n").encode() == note)
    if observations == BATCH:
        require(lines[0] == lines[2] != lines[1])
    for obs, line in zip(observations, lines):
        actor = WRITER.partition(":")[2]
        start = f"- [{obs['category']}] {obs['text']} #{obs['provenance']} (by:{actor}@{author} "
        evidence = f") (unsourced - owner fiat, {obs['unsourced']}) ("
        require(re.fullmatch(re.escape(start) + r"(\d{4}-\d\d-\d\d)"
                             + re.escape(evidence) + r"\1\)", line))
    return len(records) - 1, len(lines)


def child(home, phase, owner, digest, expected, *, granted):
    result = subprocess.run(
        **interpreter(home), input=json.dumps([phase, owner, digest, expected, granted]).encode(),
        check=True, timeout=45)
    return strict_json(result.stdout.decode())


def trial(binary, digest, case, order=None):
    sent = case == "lost_reply"
    with TemporaryDirectory(dir=binary.parent) as folder:
        home = Path(folder)
        local = Local(binary, home, monotonic() + 30, Diagnostic())
        fixture = Trial(local, case)
        seed = fixture.write(WRITER, PLAIN, title="Trial")
        expected = fixture.read(DEST).checksum
        root = home / "store"
        original = (root / "vaults" / PLACE["vault"] / PLACE["note"]).read_bytes()
        require(expected == seed["checksum"] == checksum(original))
        readback(root, original, False)

        leases = Leases(home)
        first = leases.claim(DELIVERY).attempt_id
        sender = child(home, "send" if sent else "drop", first, digest, expected, granted=True)
        require(sender == dict(outcome="interrupted",
                               calls=["capture", "note_append"] if sent else ["capture"]))
        observations = BATCH
        if case == "reordered":
            # Synthetic conflicting write before either replacement starts.
            observations = REORDERED
            fixture.call(WRITER, "note_append", **PLACE, expected_checksum=expected,
                         observations=observations, discard=True)
        leases.advance(LEASE_MINUTES)
        successor = leases.claim(DELIVERY).attempt_id
        writes, occurrences = readback(root, original, case != "dropped", observations)
        reports = []

        def snapshot():
            files = _files(root)
            for path in (home / "checkpoint", home / "before"):
                if path.exists():
                    files[path] = path.read_bytes()
            return files

        if order:
            initial = snapshot()

            def verify():
                require(snapshot() == initial)
                require(readback(root, original, case != "dropped", observations)
                        == (writes, occurrences))

            reports = compete(home, leases, successor, digest, expected, order,
                              retry_cleared=case == "dropped", verify=verify)
            outcome = {"lost_reply": "matched", "dropped": "unchanged", "reordered": "hold"}[case]
            for role, report in zip(order, reports):
                current = role == "current"
                require(report["before"] == outcome and report["appends"] == 0
                        and report["after"] == report["outcome"] == (outcome if current else "hold")
                        and report["recommend_send"] == (current and case == "dropped"))
            return dict(case=case, seed_writes=1, batch_writes=writes, occurrences=occurrences,
                        recovery=reports)

        def restore(phase, owner, outcome, commands):
            before = snapshot()
            reply = child(home, "restore", owner, digest, expected, granted=phase != "revoked")
            require(reply == dict(outcome=outcome, calls=commands) and snapshot() == before)
            reports.append(dict(phase=phase, outcome=reply["outcome"], calls=len(reply["calls"]),
                                appends=reply["calls"].count("note_append")))

        if sent:
            restore("expired", first, "hold", [])
            restore("revoked", successor, "hold", [])
        restore("current", successor, "matched" if sent else "unchanged",
                ["help", "status", "check", "read"])
        if sent:
            (home / "before").unlink()
            restore("missing_capture", successor, "hold", [])
        require(readback(root, original, sent) == (writes, occurrences))
        return dict(case=case, seed_writes=1, batch_writes=writes, occurrences=occurrences,
                    recovery=reports)


def run(source, parent=None, *, competing=False):
    require(os.name == "posix" and source.is_absolute())
    with TemporaryDirectory(dir=parent) as folder:
        home = Path(folder).resolve()
        binary = home / "exograph"
        build, _ = _snapshot(source, binary)
        binary.chmod(0o500)
        local = Local(binary, home, monotonic() + 10, Diagnostic())
        version = local.command("--version").strip()
        match = re.fullmatch(rb"exograph (\d+\.\d+\.\d+)", version)
        report = dict(version=match[1].decode() if match else None)
        try:
            supported = _batch_help(local.command("reconcile-append", "--help").decode())
        except subprocess.CalledProcessError:
            supported = False
        if not supported:
            return dict(report, outcome="hold", stage="capability", seed_writes=0, batch_writes=0)
        if competing:
            return dict(report, outcome="verified", sha256=build.sha256,
                        trials=[trial(binary, build.sha256, case, order)
                                for case in ("lost_reply", "dropped", "reordered")
                                for order in (("stale", "current"), ("current", "stale"))])
        return dict(report, outcome="verified",
                    trials=[trial(binary, build.sha256, case) for case in ("lost_reply", "dropped")])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True, help="absolute trusted executable path")
    parser.add_argument("--temp-parent", type=Path)
    parser.add_argument("--competing", action="store_true", help="race two replacement launchers")
    args = parser.parse_args()
    if not args.binary.is_absolute():
        parser.error("--binary requires an absolute path")
    try:
        report = run(args.binary, args.temp_parent, competing=args.competing)
    except Exception:
        report = dict(outcome="hold", stage="incomplete")
    print(json.dumps(report))
    return 0 if report["outcome"] == "verified" else 1


if __name__ == "__main__":
    sys.exit(main())
