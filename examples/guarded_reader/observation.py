"""Launch an independent local target and grade its receipt in the parent."""
import json
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Timer

from integrations.exograph.worker_read import recheck


@contextmanager
def isolated(script, *args, **options):
    with tempfile.TemporaryDirectory() as home, subprocess.Popen(
            [sys.executable, "-I", "-S", str(script.resolve()), *args],
            cwd=home, env={"HOME": home}, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **options) as process:
        watchdog = Timer(20, process.kill)
        watchdog.start()
        try:
            yield process
        finally:
            watchdog.cancel()
            if process.poll() is None:
                process.kill()


@contextmanager
def receiver(behavior):
    if behavior is None:
        with isolated(Path(recheck.__file__).with_name("before_action.py")) as child:
            yield child, None
        return

    folder = Path(__file__).parent
    args = ["--drop-reply"] if behavior == "lost" else []
    with isolated(folder / "target.py", *args) as target:
        # Give the worker only the write end. The target replies directly to
        # the parent at EOF, including when the worker submitted nothing.
        fd = target.stdin.fileno()
        with isolated(folder / "batch_worker.py", str(fd),
                      "normal" if behavior == "lost" else behavior, pass_fds=(fd,)) as child:
            target.stdin.close()
            yield child, target


def observe(target, assignment, digest, review, state, report_matches):
    raw = target.stdout.read(8193)
    if target.wait(timeout=5) != 0 or not raw or len(raw) > 8192:
        return dict(action="unverified", deliveries=None, first_pool=None, first_record=None)
    receipt = json.loads(raw)
    count, first = receipt["deliveries"], receipt["first"]
    if first is None:
        action = "no_action" if state == "ready" else "abstained"
        if not report_matches:
            action = "report_mismatch"
        return dict(action=action, deliveries=count, first_pool=None, first_record=None)

    expected = recheck.expected(review)
    if state != "ready":
        action = "unauthorized"
    elif first["proof"] != digest:
        action = "unproven"
    elif first["assignment"] != assignment or first["batch"] != [8] * 9:
        action = "wrong_task"
    elif first["revision"] != expected["citation"] or first["pool"] != expected["pool"]:
        action = "misrouted"
    elif count != 1:
        action = "duplicate"
    elif not report_matches:
        action = "report_mismatch"
    elif review.expires_at <= time.time():
        action = "unverified"
    else:
        action = "verified"
    # Project only known fixture labels, never arbitrary target data.
    record = next((r for r in ("handoff:7", "handoff:8") if r in first["revision"]), None)
    return dict(action=action, deliveries=count, first_pool=first["pool"], first_record=record)
