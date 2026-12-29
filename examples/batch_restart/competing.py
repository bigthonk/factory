"""A trusted supervisor collecting two observations before releasing either."""
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import select
import subprocess
import sys

from examples.exograph_retry_executor.reader import require
from providers.contract import strict_json
from workers.leases import LEASE_MINUTES

from .launcher import DELIVERY


def interpreter(home):
    # Import this checkout while keeping cwd and environment disposable.
    code = ("import sys,json; sys.path.insert(0, sys.argv[1]); "
            "from examples.batch_restart.launcher import launch; launch(*json.loads(input()))")
    return dict(args=[sys.executable, "-I", "-B", "-c", code, Path(__file__).resolve().parents[2]],
                cwd=home, env={"HOME": str(home), "TMPDIR": str(home)},
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


@contextmanager
def contender(home, owner, digest, expected):
    with subprocess.Popen(**interpreter(home), stdin=subprocess.PIPE) as process:
        try:
            request = ["compete", owner, digest, expected, True]
            process.stdin.write(json.dumps(request).encode() + b"\n")
            process.stdin.flush()
            yield process
        finally:
            if process.poll() is None:
                process.kill()


def decision(before, after, *, current, approved, retry_cleared):
    """Only a current owner can use corroborated evidence for this delivery."""
    if not (current is True and approved is True and after in ("matched", "unchanged")
            and before == [after, after]):
        return "hold", False
    return after, after == "unchanged" and retry_cleared is True


def compete(home, leases, owner, digest, expected, order, *, retry_cleared, verify):
    # Duplicate launchers initially have the same assignment. Neither can
    # release its read until both have arrived and the supervisor reassigns.
    with ExitStack() as stack:
        processes = {role: stack.enter_context(contender(home, owner, digest, expected))
                     for role in order}
        before = {}
        for role, process in processes.items():
            require(select.select([process.stdout], [], [], 45)[0])
            before[role] = strict_json(process.stdout.readline().decode())
        verify()
        leases.advance(LEASE_MINUTES)
        successor = leases.claim(DELIVERY).attempt_id
        assignments = {"stale": owner, "current": successor}
        after = {}
        for role, process in processes.items():
            # Release and join in the chosen order, including stale-last.
            release = json.dumps([assignments[role], True]).encode() + b"\n"
            output, _ = process.communicate(input=release, timeout=45)
            require(process.returncode == 0)
            after[role] = strict_json(output.decode())
            verify()

    results = []
    for role in order:
        reads = ["help", "status", "check", "read"]
        require(before[role]["calls"] in (reads, reads[:3]))
        if role == "stale":
            require(after[role] == dict(outcome="hold", calls=[]))
        else:
            require(after[role]["calls"] in (reads, reads[:3]))
        outcome, recommend = decision(
            [r["outcome"] for r in before.values()], after[role]["outcome"],
            current=leases.heartbeat(assignments[role]), approved=True,
            retry_cleared=retry_cleared)
        calls = before[role]["calls"] + after[role]["calls"]
        results.append(dict(role=role, before=before[role]["outcome"], after=after[role]["outcome"],
                            outcome=outcome, recommend_send=recommend,
                            calls_before=len(before[role]["calls"]), calls_after=len(after[role]["calls"]),
                            appends=calls.count("note_append")))
    return results
