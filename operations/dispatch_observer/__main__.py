"""Observe dispatch once from authorized local JSON files. Print a JSON report."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile

from dispatcher.plan import unique
from .observer import observe


def read(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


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
            info = path.lstat()
        except FileNotFoundError:
            state = dict(version=1, heartbeat=None, projects={})
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("expected a private snapshot")
            state = read(path)
        export = read(args.export)
        pulse = read(args.heartbeat) if args.heartbeat else None
        state, report = observe(export, pulse, state, args.minute)
        with tempfile.NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8",
                                         delete=False) as out:
            try:
                json.dump(state, out, sort_keys=True)
                out.flush()
                os.fsync(out.fileno())
                os.replace(out.name, path)
            finally:
                Path(out.name).unlink(missing_ok=True)
        return report
    finally:
        os.close(lock)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, help="saved integrations.queue_export stdout")
    parser.add_argument("--heartbeat", type=Path, help="omit for missing telemetry")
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
