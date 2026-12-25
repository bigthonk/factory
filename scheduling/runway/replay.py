"""Two fictional five-hour expiries inside one weekly window."""
from datetime import timedelta

from scheduling.quota.planner import Offer, Pool, Task
from scheduling.runway.planner import EPOCH, Runway


def stamp(minute):
    return (EPOCH + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")


def samples(minute, short, weekly, reset=300, week_reset=10080):
    return [
        dict(provider="codex", pool="shared", funding="allowance", units="turns",
             source="simulated", observed_at=stamp(minute), remaining=str(amount),
             resets_at=stamp(end), window=window)
        for window, amount, end in (("5h", short, reset), ("week", weekly, week_reset))
    ]


def simulation():
    return Runway({"shared": Pool("turns", workers=4, review_reserve=1, priority_reserve=2)},
                  {"codex": "shared", "gemini": "shared"}, {"blue": 4})


def replay():
    planner = simulation()
    build = Task("build", "blue", 1, (Offer("codex", "turns", 2),))
    review = Task("review", "blue", 1, (Offer("gemini", "turns", 1),),
                  kind="review", dependencies=("build",))
    extra = Task("regression", "blue", 2, (Offer("gemini", "turns", 2),),
                 kind="regression", backlog=True, approved=True)
    trace = []

    def poll(now, rows, *tasks):
        decisions = planner.poll(now, tasks, rows)
        for d in decisions:
            action = "propose" if d.proposal else "defer"
            trace.append(f"{now} {action} {d.key} ({d.reason})")
        return planner.forecast("shared")["5h"]

    def score(label, forecast, closing):
        # No further use between the final observation and the reset.
        predicted = forecast.projected_unused
        actual = closing.remaining
        trace.append(f"{label} (turns) forecast={predicted} unused={actual} "
                     f"absolute_error={abs(predicted - actual)}")

    poll(295, samples(295, 10, 30))
    burst = poll(297, samples(297, 8, 28), extra, build)
    trace.append(f"burst reserve in {burst.depletion_in} min, reset in {burst.reset_in} min "
                 f"({burst.outlook}), committed={burst.committed}")
    planner.settle("build")
    poll(298, samples(298, 3, 23), review)
    planner.settle("review")
    last = samples(299, 3, 23)
    score("burst", burst, poll(299, last, extra))
    poll(300, last, extra)
    poll(301, samples(301, 10, 23, 600))
    trace.append(f"301 confirmed refill, free={planner.unused()['shared']}")

    poll(596, samples(596, 10, 23, 600))
    idle = poll(597, samples(597, 10, 23, 600), extra)
    planner.settle("regression")
    score("idle", idle, poll(599, samples(599, 10, 23, 600)))
    poll(600, samples(600, 10, 23, 900))
    trace.append(f"600 weekly free={planner.forecast('shared')['week'].free}")
    return "\n".join(trace)


if __name__ == "__main__":
    print(replay())
