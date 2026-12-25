"""Compare one trial with doing the same work on the frontier model only. The answer key is read here and nowhere else."""
from collections import Counter
from fractions import Fraction

from experiments.overflow.trial import BLOCKER, FAILURES, benchmark

REJECT, INCONCLUSIVE, CONTINUE, UNTRIED = "reject", "inconclusive", "continue trial", "not tried"
FREE = {"input": "0", "output": "0"}  # score() also wants latency and tokens, which the trial measures itself


def score(cases, key, responses, floor):
    outputs = {case: dict(response=response, latency_ms=0, tokens=dict(input=0, output=0))
               for case, response in responses.items()}
    return benchmark.score({case: cases[case] for case in responses}, key, outputs, floor, FREE)


def quality(scored, limits):
    """Split what the benchmark's threshold finds into real shortfalls and too little evidence."""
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
    totals = Counter()
    for row in rows.values():
        totals.update({name: row[name] for name in (
            "cases", "calls", "baseline_minutes", "trial_minutes", "saved_minutes", "billed_cents", "held_cents")})
    return dict(simulated=True, tasks=rows, totals=dict(totals), stopped=trial.stopped,
                cash_cents=trial.ledger.summary()["cash"]["committed"])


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


def missed(scored):
    return {(row["case"], row["fact"]) for row in scored["problems"] if row["problem"] == "missed blocker"}


def verdict(row, limits, stopped, most):
    """Quality comes first, so no saving can outweigh it. Every reason is listed, whichever decides."""
    if not row["calls"]:
        return UNTRIED, sorted(row["kept_back"])
    bad, thin, poor = [], [], []
    if row["route"]:
        bad, thin = quality(row["route"], limits)
    else:
        thin.append("no reviewed answers")
    if row["accepted"]["correct"] < row["baseline"]["correct"]:
        bad.append("fewer correct results than baseline")
    if missed(row["accepted"]) - missed(row["baseline"]):
        bad.append("accepted a blocker miss that baseline avoids")
    if stopped:
        (bad if stopped["cause"] in (BLOCKER, FAILURES) else thin).append(f"rolled back: {stopped['cause']}")
    if row["held_cents"]:
        thin.append("unsettled cost")
    if row["saved_minutes"] <= 0:
        poor.append("no frontier time saved")
    elif Fraction(60 * (row["billed_cents"] + row["held_cents"]), row["saved_minutes"]) > most:
        poor.append(f"above {most} cents per saved hour")
    return REJECT if bad else INCONCLUSIVE if thin else REJECT if poor else CONTINUE, bad + thin + poor
