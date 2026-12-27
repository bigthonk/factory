"""Follow one accepted finding across an authorized local Git range."""
from integrations.exograph.artifact_observer import observe
from metrics.handoff_audit.inputs import fields, require
from metrics.retention_window import replay

from .history import validate, verified_prefix


def _bind(plan, snapshots, scope):
    fields(plan, ("writer", "revisions", "rules"), ("replacement",))
    revisions, rules = plan["revisions"], plan["rules"]
    validate(revisions)
    require(isinstance(rules, dict) and isinstance(snapshots, dict))
    require(rules.keys() == snapshots.keys() and revisions[0] in rules)
    require(rules.keys() <= set(revisions))
    first = rules[revisions[0]]
    rows = {}
    for revision, rule in rules.items():
        data = snapshots[revision]
        require(all(rule[k] == data[k] == v for k, v in scope.items()))
        require(rule["revision"] == data["landing"]["revision"] ==
                data["acceptance"]["revision"] == revision)
        for key in ("evidence", "artifact", "expected", "path", "field", "op", "value"):
            require(type(rule[key]) is type(first[key]) and rule[key] == first[key])
        number, = [i for i, trial in enumerate(data["trials"], 1)
                   if trial["attempt"] == rule["attempt"]]
        trial = data["trials"][number - 1]
        require(trial["writer"] == plan["writer"] and trial.get("check") is None)
        require(trial["evidence"] == rule["evidence"] and data["issue"] == rule["issue"])
        action, = trial["actions"]
        require(action["id"] == rule["artifact"] and action["expected"] == rule["expected"]
                and action["change"] == rule["change"])
        rows[revision] = dict(outcome=data, trial=number)
    return rows


def _sample(root, row, rule, replacement):
    checked, status = observe(root, row["outcome"], rule)
    if status == "mismatch" and replacement:
        # "different" alone cannot establish a particular correction. Give
        # only a separately approved exact match the decision's opaque label.
        alternate = dict(rule, op="equals", value=replacement["target"])
        _, second = observe(root, row["outcome"], alternate)
        check = checked["trials"][row["trial"] - 1]["check"]
        if second == "match":
            check["observed"] = replacement["decision"]["value"]
        elif second == "unknown":
            del check["observed"]
    return dict(row, outcome=checked), status


def follow(root, plan, snapshots, *, project, repository, vault):
    """Return the ordinal retention report, tip status and optional review request."""
    scope = dict(project=project, repository=repository, vault=vault)
    rows = _bind(plan, snapshots, scope)
    revisions, rules = plan["revisions"], plan["rules"]
    start = revisions[0]
    replacement = plan.get("replacement")
    decisions = []
    correction_at = None
    if replacement is not None:
        fields(replacement, ("target", "decision"))
        decision = replacement["decision"]
        require(decision["value"] not in ("different", "mismatch"))
        require(type(replacement["target"]) is type(rules[start]["value"]))
        decisions.append(decision)
        if decision["authorized"]:
            correction_at = decision["revision"]

    # Validate the scoped inventory and the exact correction binding before
    # consulting Git. No supplied observed value can stand in for a fresh read.
    window = dict(revisions=revisions, originals=[rows[start]],
                  samples=[row for rev, row in rows.items() if rev != start],
                  replacements=decisions)
    replay(window, **scope)
    original, status = _sample(root, rows[start], rules[start], None)
    samples = []
    current = "unknown"
    if status == "match":
        count = verified_prefix(root, revisions)
        active = None
        for revision in revisions[1:count]:
            if revision == correction_at:
                active = replacement
            if revision in rows:
                sample, _ = _sample(root, rows[revision], rules[revision], active)
                samples.append(sample)

    report, = replay(dict(window, originals=[original], samples=samples), **scope)
    if report["original"]["reverted"]:
        current = "reverted_at_landing"
    elif report["window"] is not None:
        history = report["window"]["history"]
        current = history[-1]["state"] if history else "retained"
    review = None
    if current == "reversal":
        review = dict(claim=report["claim"], slot=len(revisions))
    return dict(report=report, current=current, review_request=review)
