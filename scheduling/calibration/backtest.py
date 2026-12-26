"""Read-only replay of the two-window Runway planner on an operator trace."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import timedelta
from statistics import mean

from metrics.usage.usage import instant, mapping, text
from scheduling.quota.planner import Task, natural
from scheduling.runway.planner import EPOCH, WINDOWS, Runway

MAX_AGE = 5
HORIZON = 3


@dataclass(frozen=True)
class Poll:
    minute: int
    snapshots: list
    tasks: tuple[Task, ...] = ()
    completed: tuple[str, ...] = ()
    cancelled: tuple[str, ...] = ()


@dataclass(frozen=True, order=True)
class Window:
    pool: str
    name: str
    reset: int

    @property
    def start(self):
        return self.reset - WINDOWS[self.name]


@dataclass
class _Frame:
    poll: Poll
    proposed: dict
    completed: Counter
    forecasts: dict
    balances: dict
    deferred: list


def _replay(planner, polls):
    held = {}
    frames = {}
    last = -1
    for poll in polls:
        if not natural(poll.minute) or poll.minute <= last:
            raise ValueError("combine simultaneous claims in one ordered poll")
        last = poll.minute
        for row in poll.snapshots:
            mapping(row, "snapshot")
            if row.get("funding") in ("api", "credits"):
                continue
            provider = text(row, "provider")
            pool = text(row, "pool", False)
            if provider not in planner.permitted or (pool and planner.permitted[provider] != pool):
                raise ValueError("snapshot outside permitted pool")
            if row.get("cadence") not in (None, "fixed", "rolling"):
                raise ValueError("invalid cadence")
            text(row, "plan", False)
        tasks = {task.key: task for task in poll.tasks}
        if len(tasks) != len(poll.tasks):
            raise ValueError("duplicate task in poll")
        decisions = planner.poll(last, poll.tasks, poll.snapshots)
        for key in planner.expired:
            del held[key]
        proposed = {d.key: d.proposal for d in decisions if d.proposal}
        held.update(proposed)
        forecasts = {p: planner.forecast(p) for p in planner.pools}
        deferred = []
        for decision in decisions:
            task = tasks[decision.key]
            if decision.proposal or not task.backlog or len(task.offers) != 1:
                continue
            offer, = task.offers
            # Decision has no structured veto code. Match only an unambiguous
            # forecast veto, never an approval, dependency or capacity failure.
            for name in WINDOWS:
                if decision.reason == f"{offer.provider}: {name} forecast protects reserve":
                    deferred.append((task.key, offer, name))

        completed = Counter()
        for cancelled, keys in ((False, poll.completed), (True, poll.cancelled)):
            for key in keys:
                if not planner.settle(key, cancelled=cancelled):
                    raise ValueError("settlement without a current proposal")
                offer = held.pop(key)
                if not cancelled:
                    completed[offer.provider] += offer.amount
        balances = {p: planner.forecast(p) for p in planner.pools}
        frames[last] = _Frame(poll, proposed, completed, forecasts, balances, deferred)
    return frames


def _applicable(row, window):
    """Include ambiguous signals that block this limit in Runway."""
    if row.get("funding") in ("api", "credits"):
        return False
    if row.get("pool") is None:
        return True
    name = row.get("window")
    return row["pool"] == window.pool and (name not in WINDOWS or name == window.name)


def _regime_rows(frame, window):
    """Only scoped observations from this period can identify its plan."""
    start = EPOCH + timedelta(minutes=window.start)
    now = EPOCH + timedelta(minutes=frame.poll.minute)
    for row in frame.poll.snapshots:
        if (row.get("pool") != window.pool or row.get("window") != window.name
                or row.get("funding") != "allowance"):
            continue
        observed = instant(row, "observed_at", False)
        reset = instant(row, "resets_at", False)
        # A delayed refill can repeat the previous plan at the boundary.
        if reset is not None and reset <= start:
            continue
        if observed is not None and not start <= observed <= now:
            continue
        yield row, observed, reset


def _history(window, frames):
    """Check the entire observed regime, even if Runway rejected a change."""
    plans = set()
    moved = False
    end = EPOCH + timedelta(minutes=window.reset)
    for minute, frame in frames.items():
        if not window.start <= minute < window.reset:
            continue
        for row, observed, reset in _regime_rows(frame, window):
            if row.get("cadence") == "rolling":
                return None, "rolling"
            if observed is None:
                continue
            plans.add(row.get("plan"))
            if reset and reset != end:
                moved = True
    if not plans:
        return None, "missing"
    if len(plans) > 1:
        return None, "plan_changed"
    if moved:
        return None, "reset_changed"
    return plans.pop(), None


def _reading(frames, window, minute, *, forecast=False):
    frame = frames.get(minute)
    if frame is None:
        return None, "missing"
    if any(r.get("cadence") == "rolling" for r, _, _ in _regime_rows(frame, window)):
        return None, "rolling"
    readings = frame.forecasts if forecast else frame.balances
    value = readings[window.pool][window.name]
    if value is None:
        rows = [r for r in frame.poll.snapshots if _applicable(r, window)]
        if not rows:
            return None, "missing"
        for row in rows:
            # Runway dates ambiguous signals at the poll itself. Only a
            # reading tied to this limit can establish its age.
            if row.get("pool") != window.pool or row.get("window") != window.name:
                continue
            observed = instant(row, "observed_at", False)
            if observed and observed < EPOCH + timedelta(minutes=minute - MAX_AGE):
                return None, "stale"
        return None, "unverified"
    if minute + value.reset_in != window.reset:
        return None, "reset_changed"
    if not forecast and value.age:
        return None, "missing_exact_reading"
    return value, None


def _score(window, frames, policy, providers, holdout):
    end = window.reset
    origin = end - HORIZON
    period = "train" if end < holdout else "holdout" if origin >= holdout else "straddles"
    plan, problem = _history(window, frames)
    predicted, forecast_gap = _reading(frames, window, origin, forecast=True)
    close, close_gap = _reading(frames, window, end - 1)
    following = Window(window.pool, window.name, end + WINDOWS[window.name])
    _, reset_gap = _reading(frames, following, end)
    prediction = predicted.projected_unused if predicted else None
    if predicted and prediction is None:
        forecast_gap = "unknown_rate"
    observed = not (problem or close_gap or reset_gap)
    unused = max(0, close.remaining) if observed else None
    error = prediction - unused if observed and prediction is not None else None
    completed = {p: sum(f.completed[p] for m, f in frames.items()
                        if window.start <= m < end) for p in providers}
    reserve = policy.review_reserve + policy.priority_reserve
    return dict(pool=window.pool, providers=providers, window=window.name,
                reset=end, unit=policy.unit, plan=plan, period=period,
                regime_gap=problem, forecast_gap=forecast_gap, close_gap=close_gap,
                reset_gap=reset_gap, completed_units=completed, reserve=reserve,
                predicted=prediction, unused=unused, error=error,
                overestimate=max(0, error) if error is not None else None,
                reserve_violation=close.remaining < reserve if observed else None)


def _premature(frames, scores, pool, minute, key, offer):
    """Could one extra immediate settlement have left both margins intact?"""
    horizons = frames[minute].forecasts[pool]
    if any(f is None for f in horizons.values()):
        return None
    ends = {name: minute + f.reset_in for name, f in horizons.items()}
    for name, end in ends.items():
        score = scores.get(Window(pool, name, end))
        if score is None or score["unused"] is None:
            return None
    gap = False
    for now, frame in frames.items():
        if now < minute or now >= max(ends.values()):
            continue
        if key in frame.proposed and now < min(ends.values()):
            return False
        for name, end in ends.items():
            if now >= end:
                continue
            f = frame.forecasts[pool][name]
            if f is None or now + f.reset_in != end:
                gap = True
            elif f.free - offer.amount < f.reserve:
                return False
    return None if gap else True


def _summarize(rows):
    train = [r["error"] for r in rows if r["period"] == "train" and r["error"] is not None]
    test = [r for r in rows if r["period"] == "holdout" and r["error"] is not None]
    # Never recommend an increase. Two observations are a minimal repeat,
    # not a statistical guarantee. Freeze this margin before evaluating.
    margin = max(0, max(train)) if len(train) >= 2 else None
    advice = ("collect more resets" if margin is None else
              "discount projected unused" if margin else "retain current margin")
    summary = dict(train_n=len(train), error_range=[min(train), max(train)] if train else None,
                   advice=advice, discount=margin, holdout_n=len(test),
                   holdout_mae=None, discounted_mae=None, reserve_violations=None,
                   overestimates=None, missed_violations=None, discounted_misses=None)
    if test:
        summary.update(holdout_mae=mean(abs(r["error"]) for r in test),
                       reserve_violations=sum(r["reserve_violation"] for r in test),
                       overestimates=sum(r["error"] > 0 for r in test),
                       missed_violations=sum(r["reserve_violation"] and r["predicted"] >= r["reserve"]
                                             for r in test))
        if margin is not None:
            pairs = [(max(0, r["predicted"] - margin), r) for r in test]
            summary.update(discounted_mae=mean(abs(p - r["unused"]) for p, r in pairs),
                           discounted_misses=sum(r["reserve_violation"] and p >= r["reserve"]
                                                 for p, r in pairs))
    return summary


def backtest(polls, windows, *, pools, permitted, repo_slots, holdout):
    """Replay one trusted configuration. Expected windows expose absent data."""
    if not natural(holdout):
        raise ValueError("invalid holdout minute")
    planner = Runway(pools, permitted, repo_slots, max_age=MAX_AGE, near_reset=HORIZON)
    frames = _replay(planner, polls)
    scores = {}
    groups = defaultdict(list)
    for w in sorted(windows):
        providers = sorted(p for p, pool in permitted.items() if pool == w.pool)
        if (w in scores or w.name not in WINDOWS or not providers
                or not natural(w.reset) or w.reset < HORIZON):
            raise ValueError("invalid or duplicate window")
        row = _score(w, frames, pools[w.pool], providers, holdout)
        scores[w] = row
        if not row["regime_gap"]:
            groups[w.pool, w.name, row["plan"]].append(row)
    reports = [dict(pool=p, window=name, plan=plan, providers=rows[0]["providers"],
                    unit=rows[0]["unit"], **_summarize(rows))
               for (p, name, plan), rows in groups.items()]
    deferrals = []
    for minute, frame in frames.items():
        for key, offer, name in frame.deferred:
            pool = permitted[offer.provider]
            reset = minute + frame.forecasts[pool][name].reset_in
            result = _premature(frames, scores, pool, minute, key, offer)
            deferrals.append(dict(minute=minute, provider=offer.provider, pool=pool,
                                  window=name, reset=reset, premature=result))
    resolved = [d["premature"] for d in deferrals if d["premature"] is not None]
    return dict(windows=list(scores.values()), recommendations=reports, deferrals=deferrals,
                premature=sum(resolved) if resolved else None,
                unresolved=len(deferrals) - len(resolved))
