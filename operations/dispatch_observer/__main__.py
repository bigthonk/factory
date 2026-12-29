"""Observe dispatch once from authorized local JSON files. Print a JSON report."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile
import time

from dispatcher.plan import unique
from operations.restart_reconciliation.__main__ import read as read_private
from .freshness import MEMORY, summarize
from .observer import observe
from .roster import refresh


def read(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def replace(directory, path, data, stamp=None):
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8",
                                     delete=False) as out:
        try:
            json.dump(data, out, sort_keys=True)
            out.flush()
            if stamp is not None:
                os.utime(out.fileno(), ns=(stamp, stamp))
            os.fsync(out.fileno())
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def run(args):
    directory = args.state_dir
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("expected a private directory")
    # Serialize the complete read/compare/replace transaction, including
    # first use. Locking the replaced file would leave a race at rename.
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = directory / "claims.json"
        try:
            state = read_private(path)
            seen = os.stat(path).st_mtime_ns
        except FileNotFoundError:
            state, seen = dict(version=1, heartbeat=None, projects={}), None
        export = read(args.export)
        pulse = read(args.heartbeat) if args.heartbeat else None
        before = state
        if args.roster_source or (isinstance(state, dict) and state.get("version") == 2):
            source = read_private(args.roster_source) if args.roster_source else None
            state, report = refresh(export, pulse, state, args.minute, source)
        else:
            state, report = observe(export, pulse, state, args.minute)
        # Callers that build their own arguments predate these two options.
        check = getattr(args, "probe", None)
        try:
            memory = read_private(directory / MEMORY)
        except FileNotFoundError:
            memory = None
        wanted = bool(check) or getattr(args, "freshness", False)
        stamp = None
        if wanted or memory is not None:
            # Once a sidecar exists every observation keeps it current, so no
            # sighting is missed. Validate it and the probe before either write.
            # The stamp is a whole second later than the file it replaces, so it
            # survives coarse file times and differs for every observation.
            stamp = max(time.time_ns() // 10**9, (seen or 0) // 10**9 + 1) * 10**9
            section, memory = summarize(export, report, read(check) if check else None,
                                        args.minute, before, state, memory, seen, stamp)
            if wanted:
                report["freshness"] = section
            # Sidecar first, naming the stamp the claims file is about to carry.
            # If the next write fails, the two no longer pair and the following
            # run confirms nothing until newer evidence arrives.
            replace(directory, directory / MEMORY, memory)
        replace(directory, path, state, stamp)
        os.fsync(lock)
        return report
    finally:
        os.close(lock)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, help="saved integrations.queue_export stdout")
    parser.add_argument("--heartbeat", type=Path, help="omit for missing telemetry")
    parser.add_argument("--roster-source", type=Path, help="enable private attempt inventory capture")
    parser.add_argument("--freshness", action="store_true", help="add a freshness report")
    parser.add_argument("--probe", type=Path,
                        help="recorded reachability outcome, implies --freshness")
    parser.add_argument("--state-dir", type=Path, required=True, help="dedicated private directory")
    parser.add_argument("--minute", type=int, required=True, help="independent current minute")
    args = parser.parse_args()
    try:
        report = run(args)
    except (ValueError, OSError, RecursionError, OverflowError):
        parser.error("invalid observation, minute or private state directory")
    print(json.dumps(report, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
