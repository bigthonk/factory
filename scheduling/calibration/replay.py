"""Synthetic trace with two training resets and a held-out burst and idle spell."""
import json

from scheduling.calibration.backtest import Poll, Window, backtest
from scheduling.quota.planner import Offer, Pool, Task
from scheduling.runway.replay import samples


def replay():
    def tick(minute, short, weekly, **events):
        reset = (minute // 300 + 1) * 300
        week = 1200 if minute < 1200 else 11280
        return Poll(minute, samples(minute, short, weekly, reset, week), **events)

    def work(key, amount=2):
        return Task(key, "blue", 1, (Offer("codex", "turns", amount),))

    review = Task("review", "blue", 1, (Offer("gemini", "turns", 1),), kind="review")
    extra = Task("extra", "blue", 2, (Offer("gemini", "turns", 1),),
                 kind="regression", backlog=True, approved=True)
    polls = [
        tick(296, 10, 60),
        tick(297, 10, 60, tasks=(work("first"),)),
        tick(299, 8, 58, completed=("first",)),
        tick(300, 9, 58),
        tick(596, 9, 58),
        tick(597, 9, 58),
        tick(599, 8, 57),
        tick(600, 7, 57),
        tick(896, 7, 57),
        tick(897, 7, 57, tasks=(work("build"), review, work("third", 5))),
        tick(898, 5, 55, completed=("build", "review")),
        tick(899, 5, 55, tasks=(work("carry", 1),)),
        tick(900, 11, 55, completed=("carry",)),
        tick(1196, 11, 55),
        tick(1197, 9, 53, tasks=(extra,)),
        tick(1199, 9, 53),
        tick(1200, 10, 60),
        Poll(1497, samples(1491, 10, 60, 1500, 11280)),
        tick(1499, 10, 60),
        tick(1500, 10, 60),
    ]
    windows = [Window("shared", "5h", end) for end in range(300, 1501, 300)]
    windows.append(Window("shared", "week", 1200))
    return backtest(polls, windows, pools={"shared": Pool("turns", 4, 1, 2)},
                    permitted={"codex": "shared", "gemini": "shared"},
                    repo_slots={"blue": 4}, holdout=601)


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
