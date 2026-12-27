"""Build a synthetic window from the existing outcomes example."""
import json
from pathlib import Path


SAMPLE = (Path(__file__).resolve().parents[2] / "integrations" / "exograph"
          / "outcomes" / "sample.json")
SCOPE = dict(project="p0", repository="sample/pools", vault="demo")


def sample(number, value):
    data = json.loads(SAMPLE.read_text(encoding="utf-8"))
    trial = data["trials"][0]
    # New issue and edit. Do not reuse launch receipts from the original.
    for key in ("selected", "entry", "assignment", "snapshot"):
        del trial[key]
    for row in (data, data["landing"], *data["memory"], *data["events"]):
        row["issue"] = str(number)
    for row in (data["acceptance"], data["landing"], trial["check"]):
        row["revision"] = f"merge-{number}"
    change = f"pull-{number}"
    data["events"][2]["change"] = data["landing"]["change"] = change
    data["events"][3]["changes"] = [change]
    trial["actions"][0]["change"] = change
    trial["check"]["observed"] = value
    return dict(trial=1, outcome=data)


def fixture():
    original = json.loads(SAMPLE.read_text(encoding="utf-8"))
    replacement = dict(**SCOPE, writer="author", evidence="limit-r2", artifact="pool-choice",
                       expected="large", original="merge-11", revision="merge-16",
                       value="medium", correction="limit-r3", authorized=True)
    return dict(revisions=[f"merge-{n}" for n in range(11, 18)],
                originals=[dict(trial=1, outcome=original)],
                samples=[sample(17, "large"), sample(14, "absent"), sample(12, "large"),
                         sample(16, "medium"), sample(15, None)],
                replacements=[replacement])


if __name__ == "__main__":
    print(json.dumps(fixture(), indent=2))
