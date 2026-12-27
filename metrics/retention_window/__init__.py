"""Replay verified artifact values over an authorized default-branch inventory."""

from integrations.exograph.outcomes.retention import assess
from metrics.handoff_audit.inputs import fields, require
from metrics.scorecard.scorecard import is_name


def _observation(row, scope):
    """Keep the outcome check as the sole source of verified values."""
    fields(row, ("outcome", "trial"))
    data = row["outcome"]
    require(isinstance(data, dict) and all(data.get(k) == v for k, v in scope.items()))
    results, _ = assess(data, scope["project"])
    number = row["trial"]
    require(type(number) is int and 1 <= number <= len(results))
    trial = data["trials"][number - 1]
    if not data.get("landing") or not trial.get("actions"):
        return None
    action = trial["actions"][0]
    claim = trial["writer"], trial["evidence"], action["id"], action["expected"]
    result = results[number - 1]
    value = None if result["retained"] is None else trial["check"]["observed"]
    return claim, data["landing"]["revision"], result, value


def _authorizations(rows, scope, originals, order):
    decisions = {}
    for row in rows:
        fields(row, (*scope, "writer", "evidence", "artifact", "expected", "original",
                     "revision", "value", "correction", "authorized"))
        require(all(row[k] == v for k, v in scope.items()))
        require(type(row["authorized"]) is bool)
        require(all(is_name(v) for k, v in row.items() if k != "authorized"))
        claim = row["writer"], row["evidence"], row["artifact"], row["expected"]
        revision = row["revision"]
        require(claim in originals and row["original"] == originals[claim][0])
        require(revision in order and order[revision] > order[row["original"]])
        require(row["correction"] != row["evidence"] and row["value"] != row["expected"])
        key = claim, revision
        require(decisions.setdefault(key, row) == row)
    return decisions


def _history(claim, start, revisions, samples, decisions):
    first = dict(reversal=None, replacement=None, restoration=None)
    history, gaps = [], []
    expected = previous = claim[-1]
    replaced = False
    for slot, revision in enumerate(revisions[start:], start + 1):
        key = claim, revision
        value = samples.get(key)
        if value is None:
            reason = "unverified" if key in samples else "missing"
            history.append(dict(slot=slot, state="unknown", reason=reason))
            gaps.append(slot)
            continue
        if value == expected:
            state = "retained" if previous == value else "restoration"
            replaced = False
        else:
            # Only carry an explanation across repeated observations
            # of the same value in the absence of a new decision.
            if key in decisions:
                proof = decisions[key]
                replaced = proof["authorized"] and proof["value"] == value
            else:
                replaced = replaced and previous == value
            state = "replacement" if replaced else "reversal"
        if state in first and first[state] is None:
            first[state] = slot
        previous = value
        history.append(dict(slot=slot, state=state))
    return dict(history=history, first=first, gaps=gaps,
                verified=len(history) - len(gaps), planned=len(history))


def replay(data, *, project, repository, vault):
    """Return one private, ordinal-only report per original trial in inventory order."""
    scope = dict(project=project, repository=repository, vault=vault)
    fields(data, ("revisions", "originals", "samples"), ("replacements",))
    require(all(isinstance(rows, list) for rows in data.values()))
    revisions = data["revisions"]
    require(all(is_name(r) for r in revisions))
    order = {revision: i for i, revision in enumerate(revisions)}
    require(len(order) == len(revisions) and data["originals"])

    originals = {}
    for row in data["originals"]:
        observation = _observation(row, scope)
        require(observation is not None)
        claim, revision, result, _ = observation
        require(revision in order and claim not in originals)
        originals[claim] = revision, result

    samples = {}
    for row in data["samples"]:
        observation = _observation(row, scope)
        if observation is None:
            continue
        claim, revision, _, value = observation
        if claim not in originals:
            continue
        require(revision in order)
        if order[revision] <= order[originals[claim][0]]:
            continue
        key = claim, revision
        if value is None:
            samples.setdefault(key, None)
        else:
            require(samples.get(key) in (None, value))
            samples[key] = value

    decisions = _authorizations(data.get("replacements", []), scope, originals, order)
    reports = []
    for number, (claim, (revision, result)) in enumerate(originals.items(), 1):
        slot = order[revision] + 1
        window = None
        if result["retained"] is True:
            window = _history(claim, slot, revisions, samples, decisions)
        reports.append(dict(claim=number, slot=slot, original=result, window=window))
    return reports
