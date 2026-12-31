"""Compare continuous operation with fresh schedulers and ledgers at handoff."""
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from workers.leases import Leases

from .replay import Tick, trial


@contextmanager
def workspace():
    with TemporaryDirectory() as home:
        root = Path(home) / "leases"
        root.mkdir(mode=0o700)
        lease = Leases(root).claim("synthetic-retry")
        env = dict(PATH=os.defpath, HOME=home, GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")
        for args in (("init", "-q", "-b", "main"),
                     ("commit", "-q", "--allow-empty", "-m", "base")):
            subprocess.run(["git", "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.invalid", *args],
                           env=env, cwd=lease.workspace, check=True)
        yield root, lease.attempt_id


FIRST = Tick(296, 12, 30, 300, 0, False, "spare-only", 5, 120, offer=False)
OFFER = replace(FIRST, minute=297, offer=True, arrival=15)
PRIORITY = replace(FIRST, minute=298, priority=True, held=1, offer=True)
TIGHT = Tick(299, 11, 29, 300, 0, False, "spare-only", 4, 120)
RESET = Tick(300, 12, 29, 600, 0, False, "spare-only", 5, 120)
RETRY = replace(RESET, minute=301, mode="reserved")
FINAL = replace(RETRY, minute=302, completions=("explore-1", "explore-2", "explore-2"))
DUPLICATE = replace(FINAL, minute=303)
SCENARIO = (FIRST, OFFER, PRIORITY, TIGHT, RESET, RETRY, FINAL, DUPLICATE)


def dispatch(leases, attempt, run, tick):
    # One lease minute between consecutive observations in this scenario.
    if tick != FIRST:
        leases.advance(1)
    if not leases.heartbeat(attempt):
        raise PermissionError("inactive lease")
    run.advance(tick)


def simulate(interrupted):
    with workspace() as (root, attempt):
        if interrupted:
            for i, tick in enumerate(SCENARIO):
                leases = Leases(root)
                with trial(leases, attempt, create=i == 0) as run:
                    dispatch(leases, attempt, run, tick)
            with trial(Leases(root), attempt) as run:
                return run.report()
        leases = Leases(root)
        with trial(leases, attempt, create=True) as run:
            for tick in SCENARIO:
                dispatch(leases, attempt, run, tick)
            return run.report()


if __name__ == "__main__":
    continuous = simulate(False)
    interrupted = simulate(True)
    if continuous != interrupted:
        raise RuntimeError("restart changed the replay")
    print(json.dumps(dict(identical=True, report=interrupted), indent=2))
