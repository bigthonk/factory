"""Print the private drafts for four tips of the public synthetic Git history."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from examples.retained_finding.demo import Example, inputs

from .correction import propose


def main():
    with TemporaryDirectory() as home:
        history = Example(Path(home).resolve())
        revisions = history.revisions
        original = inputs(revisions[:1])[0]["rules"][revisions[0]]
        for end in range(1, len(revisions) + 1):
            proposal = propose(history.repo, *inputs(revisions[:end]),
                               writer="author", original=original,
                               selected=revisions[1] if end >= 2 else None,
                               authorized=lambda: True)
            print(json.dumps(json.loads(proposal.to_json())))


if __name__ == "__main__":
    main()
