"""One disposable launcher process. No lease or approval comes from the checkpoint."""
import json
import os
from pathlib import Path
import subprocess
import sys

from examples.exograph_retry_executor.reader import require
from integrations.exograph.batch_recovery import bind
from integrations.exograph.batch_recovery.__main__ import BATCH
from integrations.exograph.batch_recovery.restart import Checkpoint
from integrations.exograph.preflight.capabilities import Build
from integrations.exograph.worker_write.service import CONFIG
from providers.contract import strict_json
from workers.append_recovery.__main__ import PLACE, WRITER
from workers.leases import Leases


DELIVERY = "sample/export#7/batch-1"


def launch(phase, owner, digest, expected, granted):
    home = Path.cwd()
    leases = Leases(home)
    host = os.uname()
    build = Build(digest, host.sysname, host.machine)
    binary = home.parent / "exograph"
    root = home / "store"
    baseline = home / "before"
    state = Checkpoint(home / "checkpoint", DELIVERY, binary, build, root, WRITER, baseline)
    request = json.dumps(dict(PLACE, expected_checksum=expected, observations=BATCH)).encode()

    # The supervisor assigns only attempts it claimed for this delivery.
    def owns(delivery):
        return delivery == DELIVERY and leases.heartbeat(owner)

    def permitted(delivery, selection, payload):
        return (granted is True and delivery == DELIVERY and selection.actor == WRITER
                and selection.root == root and payload == request
                and selection.binary == binary and selection.baseline == baseline
                and (root / "exograph.toml").read_text(encoding="utf-8") == CONFIG)

    def approved(delivery, attempt):
        return permitted(delivery, attempt, attempt.request)

    # Observe actual subprocess launches even if restore catches a command error.
    # Never put paths, requests, CLI responses or identifiers in the report.
    calls = []
    flags = ["--root", str(root), "--as", WRITER]

    def observe(event, args):
        if event != "subprocess.Popen":
            return
        argv = list(map(os.fsdecode, args[1]))
        calls.append("unexpected")
        require(argv[0] == str(binary))
        if argv[1:] == ["reconcile-append", "--help"]:
            calls[-1] = "help"
        elif argv[1] == "reconcile-append" and argv[3:] == [str(baseline), *flags]:
            require(argv[2] in ("capture", "check"))
            calls[-1] = argv[2]
        elif argv[1:6] == ["call", *flags] and len(argv) == 8:
            require(argv[6] in ("status", "read", "note_append"))
            calls[-1] = argv[6]

    sys.addaudithook(observe)
    if phase in ("send", "drop"):
        require(owns(DELIVERY) and permitted(DELIVERY, state, request) and owns(DELIVERY))
        env = {"HOME": str(home), "TMPDIR": str(home)}
        capture = subprocess.run(
            [binary, "reconcile-append", "capture", baseline, *flags], input=request,
            env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=15)
        require(strict_json(capture.stdout.decode()) == {"status": "captured"})
        attempt = bind(binary, build, root, WRITER, baseline, request)
        require(state.save(attempt, owns=owns, authorized=approved))
        if phase == "send":
            require(approved(DELIVERY, attempt) and owns(DELIVERY))
            subprocess.run([binary, "call", *flags, "note_append", request.decode()],
                           env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15, check=True)
        outcome = "interrupted"
    else:
        outcome = state.restore(owns=owns, authorized=approved)
        if phase == "compete":
            # Only the trusted supervisor sees this provisional observation.
            # Keep this same interpreter and checkpoint across the barrier.
            print(json.dumps(dict(outcome=outcome, calls=calls)), flush=True)
            owner, granted = strict_json(sys.stdin.readline())
            calls.clear()
            outcome = state.restore(owns=owns, authorized=approved)
    print(json.dumps(dict(outcome=outcome, calls=calls)))
