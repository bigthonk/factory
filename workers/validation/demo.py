"""Count real executions of a disposable check requested by concurrent processes.

Every project, edit and toolchain here is synthetic and lives in a temporary directory.
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

COALESCE = Path(__file__).with_name("coalesce.py")
LAUNCH = []  # Interpreter arguments before the script.
PATIENCE = 60
WORK_SECONDS = 1

# Each run leaves a line in the log, so executions are counted and not inferred. The check
# then works until the gate opens, which keeps concurrent requests overlapping on any machine.
CHECK = '''\
import os, sys, time
from pathlib import Path
gate, *flags = sys.argv[1:]
def note(word):
    with open("../log", "a") as file:
        file.write(f"{word} {os.getpid()}\\n")
note("start")
deadline = time.monotonic() + 60
home = Path.home()
while not os.path.exists("../" + gate):
    if time.monotonic() > deadline:
        sys.exit(97)
    time.sleep(0.01)
print("value", open("value.txt").read().strip(), "flags", flags,
      "feature", os.environ.get("FEATURE"))
print("home", home.name, home.exists())
print("a diagnostic", file=sys.stderr)
note("end")
sys.exit(int(open("exit.txt").read()))
'''


class Lab:
    """Fictional worktrees, a counter outside them and a shared state directory."""

    def __init__(self, base: Path):
        self.base = base
        # Nothing creates this folder. A program that wrote to its home would reveal itself,
        # because a variable that names an existing outside path makes a request unshared.
        self.home = base / "home"
        self.log = base / "log"
        self.log.touch()
        self.gate = base / "gate"
        self.state = base / "state"
        self.toolchain = base / "toolchain"
        self.set_toolchain("compiler 1")
        self.requests = []

    def set_toolchain(self, version):
        self.toolchain.write_text(f"#!/bin/sh\necho {version}\n")
        self.toolchain.chmod(0o755)

    def worktree(self, name, value="1", exit_code=0) -> Path:
        root = self.base / name
        root.mkdir()
        (root / "check.py").write_text(CHECK)
        (root / "value.txt").write_text(value)
        (root / "exit.txt").write_text(str(exit_code))
        return root

    def command(self, *flags):
        return [sys.executable, "check.py", self.gate.name, *flags]

    def ask(self, root, *flags, scope="demo", options=(), feature=None, command=None):
        """Start one caller in its own process, as a separate worker would."""
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home)}
        if feature is not None:
            env["FEATURE"] = feature
        errors = self.base / f"{len(self.requests)}.err"
        with open(errors, "w") as file:
            process = subprocess.Popen(
                [sys.executable, *LAUNCH, str(COALESCE), "--state", str(self.state),
                 "--scope", scope, "--root", str(root), "--tool", str(self.toolchain),
                 "--env", "FEATURE",
                 "--env", "HOME", *options, "--", *(command or self.command(*flags))],
                env=env, stdout=subprocess.PIPE, stderr=file)
        process.errors = errors
        self.requests.append(process)
        return process

    def lines(self, word):
        return [line.split()[1] for line in self.log.read_text().splitlines()
                if line.startswith(word)]

    def until(self, condition):
        deadline = time.monotonic() + PATIENCE
        while not condition():
            if time.monotonic() > deadline:
                raise AssertionError("the expected state was not reached in time")
            time.sleep(0.01)

    def until_started(self, count):
        self.until(lambda: len(self.lines("start")) >= count)

    def waiting(self):
        return sum('"waiting"' in process.errors.read_text() for process in self.requests)

    def until_waiting(self, count=1):
        self.until(lambda: self.waiting() >= count)

    def open_gate(self):
        self.gate.touch()

    def finish(self, process) -> dict:
        """Return the last status line with the exit code and output of the caller."""
        output, _ = process.communicate(timeout=PATIENCE)
        errors = process.errors.read_text()
        facts = json.loads(errors.splitlines()[-1].split(" ", 1)[1])
        return dict(facts, code=process.returncode, output=output.decode(), errors=errors)

    def close(self):
        self.open_gate()
        for process in self.requests:
            try:
                process.wait(PATIENCE)
            finally:
                process.stdout.close()


def scenario(name, prepare):
    """Overlap every request, let the check work for a while and count the executions."""
    with TemporaryDirectory() as folder:
        lab = Lab(Path(folder))
        try:
            asked = prepare(lab)
            lab.until(lambda: len(lab.lines("start")) + lab.waiting() >= len(lab.requests))
            time.sleep(WORK_SECONDS)
            lab.open_gate()
            results = [lab.finish(process) for process in asked]
        finally:
            lab.close()
        return {
            "scenario": name, "requests": len(lab.requests),
            "killed": len(lab.requests) - len(asked), "executed": len(lab.lines("start")),
            "exit_codes": [result["code"] for result in results],
            "sources": sorted(result["source"] for result in results),
            "longest_wait_seconds": max(result["waited_seconds"] for result in results),
        }


def identical(lab):
    return [lab.ask(lab.worktree(f"tree-{n}")) for n in range(4)]


def separate_state(lab):
    asked = []
    for n in range(4):
        lab.state = lab.base / f"state-{n}"
        asked.append(lab.ask(lab.worktree(f"tree-{n}")))
    return asked


def failing(lab):
    return [lab.ask(lab.worktree(f"tree-{n}", exit_code=3)) for n in range(4)]


def feature_flags(lab):
    return [lab.ask(lab.worktree(f"tree-{n}"), f"--feature={n % 2}") for n in range(4)]


def dirty_edit(lab):
    return [lab.ask(lab.worktree(f"tree-{n}", value=str(n % 2))) for n in range(4)]


def toolchain_change(lab):
    first = lab.ask(lab.worktree("tree-0"))
    lab.until_started(1)
    lab.set_toolchain("compiler 2")
    return [first, lab.ask(lab.worktree("tree-1"))]


def two_projects(lab):
    return [lab.ask(lab.worktree(f"tree-{n}"), scope=f"project-{n}") for n in range(2)]


def unknown_input(lab):
    asked = []
    for n in range(2):
        root = lab.worktree(f"tree-{n}")
        (root / "settings").symlink_to(lab.base / "elsewhere")
        asked.append(lab.ask(root))
    return asked


def dead_owner(lab):
    owner = lab.ask(lab.worktree("tree-0"))
    lab.until_started(1)
    waiter = lab.ask(lab.worktree("tree-1"))
    lab.until_waiting()
    owner.kill()
    owner.wait()
    os.kill(int(lab.lines("start")[0]), signal.SIGKILL)
    lab.until_started(2)
    return [waiter]


SCENARIOS = {
    "no shared state": separate_state,
    "identical": identical,
    "identical, failing": failing,
    "two feature flags": feature_flags,
    "two dirty edits": dirty_edit,
    "toolchain change": toolchain_change,
    "two projects": two_projects,
    "unknown input": unknown_input,
    "dead owner": dead_owner,
}


def main():
    for name, prepare in SCENARIOS.items():
        print(json.dumps(scenario(name, prepare)), flush=True)


if __name__ == "__main__":
    main()
