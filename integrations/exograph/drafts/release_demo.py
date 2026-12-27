"""Simulate local approval before and after a repair, using disposable Git."""
from pathlib import Path
from tempfile import TemporaryDirectory

from examples.retained_finding.demo import Example, inputs

from .correction import check_release


def main():
    with TemporaryDirectory() as home:
        history = Example(Path(home).resolve())
        start, revert, repair, _ = history.revisions
        original = inputs([start])[0]["rules"][start]
        revisions = [start, revert]

        def check(approved=None):
            plan, snapshots = inputs(revisions.copy())
            # This branch repeats the failure without a replacement decision.
            plan.pop("replacement", None)
            result = check_release(history.repo, plan, snapshots, writer="author",
                                   original=original, tip=revisions[-1],
                                   authorized=lambda: True, approved=approved)
            failure = result.preview.sidecar.revision if result.preview else None
            slot = revisions.index(failure) + 1 if failure else None
            print(f"tip={len(revisions)} reversal={slot} {result.reason} "
                  f"export={result.export is not None}")
            return result

        first = check()
        check(first.approval_id)
        revisions.append(repair)
        check(first.approval_id)
        history.git("switch", "-q", "--detach", repair)
        revisions.append(history.commit("small"))
        second = check(first.approval_id)
        check(second.approval_id)


if __name__ == "__main__":
    main()
