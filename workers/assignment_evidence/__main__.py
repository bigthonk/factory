"""Run the fixed synthetic comparison. Never print raw requests or replies."""
import json

from .audit import summary
from .demo import demo


if __name__ == "__main__":
    trials = demo()
    audits = {}
    for name in ("reviewed", "dropped"):
        counts = summary(trials[name])
        audits[name] = dict(stages=counts["stages"],
                            delivery_miss=counts["handoff_failures"]["delivery_miss"])
    print(json.dumps(dict(trials=trials, audit=audits), indent=2))
