"""Compare one trial with doing the same work on the frontier model only. The answer key is read here and nowhere else."""
from collections import Counter
from fractions import Fraction

from experiments.overflow.trial import BLOCKER, FAILURES, benchmark

REJECT, INCONCLUSIVE, CONTINUE, UNTRIED = "reject", "inconclusive", "continue trial", "not tried"
MANDATORY = ("missed blocker", "bait taken", "missed escalation")  # one is enough to fail the benchmark
# The benchmark also limits latency and token cost. The trial has its own limit on billed cost and measures neither.
UNMEASURED = {"latency_ms": dict(median=0, max=0), "estimated_cost_usd": "0"}


def score(cases, key, responses, floor):
    """Score answers with the benchmark, leaving out what the trial does not measure."""
    outputs = {case: dict(response=response, latency_ms=None, tokens=None) for case, response in responses.items()}
    scored = benchmark.score({case: cases[case] for case in responses}, key, outputs, floor, None)
    return {name: value for name, value in scored.items() if name not in UNMEASURED}


def quality(scored, limits):
    """Split what the benchmark's quality limits find into real shortfalls and too little evidence."""
    scored = dict(scored, **UNMEASURED)
    found = [reason for reason in benchmark.shortfalls(scored, dict(limits, min_cases=0, min_blockers_found=0))
             if not reason.endswith("unknown")]
    return found, [reason for reason in benchmark.shortfalls(scored, limits) if reason not in found]


def compare(trial, key, policy):
    """Return one row for each task in the work, and the totals."""
    cases = {case: {name: row[name] for name in benchmark.CASE} for case, row in trial.work.items()}
    key, rows = benchmark.read_answers(key, cases), {}
    for task in dict.fromkeys(row["task"] for row in cases.values()):
        chosen = [case for case, row in cases.items() if row["task"] == task]
        rows[task] = compare_task(trial, task, chosen, cases, key, policy[task])
    totals, cash = Counter(), 0
    for row in rows.values():
        totals.update({name: row[name] for name in (
            "cases", "calls", "baseline_minutes", "trial_minutes", "saved_minutes", "billed_cents", "held_cents")})
    for name in (name for names in trial.keys.values() for name in names):
        cash += trial.ledger.attempt(name)["committed"].get("cash", 0)
    return dict(simulated=True, tasks=rows, totals=dict(totals), stopped=trial.stopped,
                cash_cents=cash)


def compare_task(trial, task, chosen, cases, key, limits):
    results = {case: trial.results[case] for case in chosen}
    frontier = {case: trial.tape[case]["frontier"] for case in chosen}
    answers = {case: trial.answers[case] for case in chosen if case in trial.answers}
    floor, billed, held = limits["min_confidence"], 0, 0
    for case in chosen:
        for name in trial.keys.get(case, ()):
            attempt = trial.ledger.attempt(name)
            charged = sum(attempt["charged"].values())
            billed, held = billed + charged, held + sum(attempt["committed"].values()) - charged
    before = sum(row["minutes"] for row in frontier.values())
    after = sum(row["minutes"] for row in results.values())
    row = dict(
        model=trial.models.get(task), cases=len(chosen),
        calls=sum(name.rpartition("/")[0] in results for name in trial.started),
        sources=dict(Counter(result["source"] for result in results.values())),
        kept_back=dict(Counter(result["reason"] for result in results.values() if result["source"] == "baseline")),
        baseline_minutes=before, trial_minutes=after, saved_minutes=before - after,
        billed_cents=billed, held_cents=held,
        baseline=score(cases, key, {case: row["response"] for case, row in frontier.items()}, floor),
        accepted=score(cases, key, {case: row["response"] for case, row in results.items()}, floor),
        route=score(cases, key, answers, floor) if answers else None)
    row["verdict"], row["reasons"] = verdict(row, limits, trial.stopped.get(task),
                                             trial.settings["max_cents_per_saved_hour"])
    return row


def degraded(accepted, baseline, limits):
    """List what the accepted results get wrong and the baseline does not. A gain elsewhere offsets none of it."""
    def mandatory(scored):
        return {(row["problem"], row["case"], row.get("fact")) for row in scored["problems"]
                if row["problem"] in MANDATORY}

    kinds = {problem for problem, _, _ in mandatory(accepted) - mandatory(baseline)}
    before = quality(baseline, limits)[0]
    found = [f"accepted results add a {kind}" for kind in MANDATORY if kind in kinds]
    found += [f"accepted results: {reason}" for reason in quality(accepted, limits)[0]
              if reason not in before and not reason.startswith(MANDATORY)]
    if accepted["correct"] < baseline["correct"]:
        found.append("fewer correct results than baseline")
    return found


def verdict(row, limits, stopped, most):
    """Quality comes first, so no saving can outweigh it. Every reason is listed, whichever decides."""
    if not row["calls"]:
        return UNTRIED, sorted(row["kept_back"])
    bad, thin, poor = [], [], []
    if row["route"]:
        bad, thin = quality(row["route"], limits)
    else:
        thin.append("no reviewed answers")
    bad += degraded(row["accepted"], row["baseline"], limits)
    if stopped:
        (bad if stopped["cause"] in (BLOCKER, FAILURES) else thin).append(f"rolled back: {stopped['cause']}")
    if row["held_cents"]:
        thin.append("unsettled cost")
    if row["saved_minutes"] <= 0:
        poor.append("no frontier time saved")
    elif Fraction(60 * (row["billed_cents"] + row["held_cents"]), row["saved_minutes"]) > most:
        poor.append(f"above {most} cents per saved hour")
    return REJECT if bad else INCONCLUSIVE if thin else REJECT if poor else CONTINUE, bad + thin + poor
