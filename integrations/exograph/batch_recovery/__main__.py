"""Optional synthetic trials using one explicitly trusted local CLI."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from examples.exograph_retry_executor.executor import Diagnostic, Local
from examples.exograph_retry_executor.reader import require
from integrations.exograph.preflight.capabilities import Build
from providers.contract import strict_json
from workers.append_recovery.__main__ import PLACE, PLAIN, Trial, WRITER

from . import _batch_help, bind, check


BATCH = [dict(category="decision", text=PLAIN, provenance=p, unsourced="Synthetic fixture")
         for p in ("stated", "inferred", "stated")]


def _files(home):
    # Only the test observer, outside recovery, sees the disposable files.
    return {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}


def run(binary, case, expected):
    with TemporaryDirectory() as folder:
        home = Path(folder).resolve()
        local = Local(binary, home, monotonic() + 30, Diagnostic())
        trial = Trial(local, case)
        seed = trial.write(WRITER, "Seed", title="Trial")
        version = seed["checksum"]
        draft = dict(PLACE, expected_checksum=version, observations=BATCH)
        request = json.dumps(draft).encode()
        baseline = home / "before"
        root = home / "store"
        capture = subprocess.run(
            [binary, "reconcile-append", "capture", baseline, "--root", root, "--as", WRITER],
            cwd=home, env={"HOME": folder, "TMPDIR": folder}, input=request,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=local.remaining())
        require(strict_json(capture.stdout.decode()) == {"status": "captured"})
        # The demo trusts its explicitly supplied executable. A launcher
        # provides the approved digest independently of the assigned path.
        host = os.uname()
        build = Build(sha256(binary.read_bytes()).hexdigest(), host.sysname, host.machine)
        attempt = bind(binary, build, root, WRITER, baseline, request)
        require(attempt is not None)

        # Inject competing histories before checking. No receipt is given to check.
        histories = {"lost_reply": [BATCH], "split": [BATCH[:1], BATCH[1:]],
                     "reordered": [[BATCH[1], BATCH[0], BATCH[2]]], "dropped": []}
        for observations in histories[case]:
            receipt = trial.call(WRITER, "note_append", **PLACE, expected_checksum=version,
                                 observations=observations)
            version = receipt["checksum"]
        before = _files(home)
        outcome = check(attempt, authorized=lambda current: current is attempt)
        after = _files(home)
        changes = sum(before.get(p) != after.get(p) for p in before.keys() | after.keys())
        require(changes == 0 and outcome == expected)
        return dict(case=case, outcome=outcome, setup_appends=len(histories[case]),
                    changed_files=changes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    binary = parser.parse_args().binary
    try:
        require(binary.is_absolute())
        binary = binary.resolve(strict=True)
        with TemporaryDirectory() as folder:
            local = Local(binary, Path(folder), monotonic() + 5, Diagnostic())
            help_text = local.command("reconcile-append", "--help")
            require(_batch_help(help_text.decode()))
    except Exception:
        parser.exit(1, '{"case":"capability","outcome":"hold","setup_appends":0}\n')
    for case, expected in (("lost_reply", "matched"), ("split", "hold"),
                           ("reordered", "hold"), ("dropped", "unchanged")):
        try:
            print(json.dumps(run(binary, case, expected)))
        except Exception:
            parser.exit(1, "Incomplete disposable trial. Hold for review.\n")


if __name__ == "__main__":
    main()
