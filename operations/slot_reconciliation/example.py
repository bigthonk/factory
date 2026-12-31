"""Produce one of two synthetic inventories using the real progress batch."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from operations.worker_progress.batch import batch


def progress(workers, minute):
    with TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        roster = root / "roster"
        roster.touch(mode=0o600)
        with roster.open("w") as stream:
            for line, worker in enumerate(workers, 1):
                workspace = root / str(line)
                git = workspace / ".git"
                git.mkdir(parents=True)
                head = "a" * 40
                (git / "HEAD").write_text(head)
                info = workspace.stat()
                owner = root / f"owner-{line}"
                owner.touch(mode=0o600)
                launch = dict(pid=line, instance="worker")
                export = dict(
                    attempt_id=worker["attempt_id"], generation=worker["generation"],
                    workspace=dict(device=info.st_dev, inode=info.st_ino),
                    lease=dict(state="active", expires=25), observed=minute,
                    launch=launch, heartbeat=dict(launch, observed=minute),
                    stage="implement", started_ns=60_000_000_000, base_head=head,
                    artifacts=[], run_id=None, ci=None, ownership_replies=[9, 10])
                owner.write_text(json.dumps(export))
                entry = dict(workspace=str(workspace), owner=str(owner),
                             attempt=worker["attempt_id"], generation=worker["generation"])
                print(json.dumps(entry), file=stream)
        return batch(roster, minute)


def snapshot(minute):
    if minute not in (20, 21):
        raise ValueError("expected minute 20 or 21")
    first = dict(repository="example/widgets", issue="7", attempt_id="a", generation=1)
    other = dict(first, repository="example/parts")
    pending = dict(first, issue="8", attempt_id="b")
    reused = dict(first, issue="9", attempt_id="c")
    workers = [first, pending]
    holds = [first, other, pending]
    if minute == 21:
        restarted = dict(reused, generation=2)
        newcomer = dict(first, issue="10", attempt_id="d")
        holds.extend([restarted, newcomer])
        workers.extend([restarted, newcomer])
    else:
        holds.append(reused)

    def source(rows):
        return dict(observed=minute, complete=True, rows=rows)

    duplicate = dict(pending, queued_at=12)
    return dict(
        progress=dict(source(workers), batch=progress(workers, minute)),
        leases=source([dict(row, state="active", expires=25) for row in holds]),
        resumes=source([duplicate, dict(other, queued_at=4), duplicate, dict(reused, queued_at=6)]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("minute", type=int, choices=(20, 21))
    print(json.dumps(snapshot(parser.parse_args().minute), indent=2))
