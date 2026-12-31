"""Continue the 13-row synthetic quota replay after the first reader exits."""
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
import json
from multiprocessing import get_context

from scheduling.resume_gate.gate import Reading
from .bounded import compare_poll
from .quota_replay import fixture


def observations(snapshot):
    minute = snapshot.observed
    limited = snapshot.resumes[0].scope
    readings = {c.scope: Reading(c.scope, minute, "available", True)
                for c in snapshot.resumes + snapshot.backlog}
    readings[limited] = Reading(limited, minute, "quota_exhausted", True, reset=65)
    return readings


def _poll(snapshot, cursor=None):
    return compare_poll(snapshot, snapshot.observed, observations(snapshot),
                        queue_id="demo", limit=13, cursor=cursor)


def replay():
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        first = pool.submit(_poll, fixture(60)).result()
    # Simulate taking the independent review slot in the first process.
    second = _poll(replace(fixture(61), review_slots=0), first["cursor"])

    # A later free build slot must not duplicate the now claimed proposal.
    rows = [first, second]
    for minute in (62, 63):
        snapshot = replace(fixture(minute), review_slots=0)
        dispatcher = snapshot.bundle["projects"]["demo/berry"]["dispatcher"]["data"]
        dispatcher["claims"].append(dict(issue="work-01", reads=[], writes=["parts/1"]))
        rows.append(_poll(snapshot, rows[-1]["cursor"]))
    return dict(passes=rows, restart_minute=61, model_calls=0)


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
