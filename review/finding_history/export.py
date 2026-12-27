"""Export one validated finding history to the recommendation-only held router."""
import argparse
import json
import os
from pathlib import Path
import sys

from metrics.review_yield.report import canonical, label, unique_events
from review import route
from review.finding_history.ledger import distinct_fields, validated


def boundary(metadata, events):
    access = metadata.get("access_boundary")
    if access not in (dict(source="public-synthetic", target="public-synthetic", redacted=False),
                      dict(source="local", target="local", redacted=True)):
        raise ValueError("expected one access boundary")
    # JSON numbers 0 and 1 compare equal to Python booleans, even in dicts.
    if type(access["redacted"]) is not bool:
        raise ValueError("invalid redaction flag")

    def check(record):
        if isinstance(record, list):
            for child in record:
                check(child)
        if not isinstance(record, dict):
            return
        declared = record.get("access_boundary", access)
        if (declared != access or declared["redacted"] is not access["redacted"]
                or record.get("authorized", True) is not True
                or record.get("authenticated", True) is not True):
            raise ValueError("untrusted or mixed history")
        for child in record.values():
            check(child)

    check(metadata)
    check(events)
    return access["redacted"]


def compare(metadata, field, expected):
    """Bind ordered pins to ledger facts. Never fill gaps from the other side."""
    records = metadata.get(field, [])
    if not isinstance(records, list):
        raise ValueError("unexpected metadata")
    gaps = []
    if len(records) > len(expected):
        gaps.append(f"{field} (extra records)")
    for i, facts in enumerate(expected):
        record = records[i] if i < len(records) else {}
        if not isinstance(record, dict):
            raise ValueError("expected a metadata record")
        for key, value in facts.items():
            name = f"{field}[{i}].{key}"
            actual = record.get(key)
            if actual is None:
                gaps.append(name)
            elif type(actual) is not type(value) or actual != value:
                gaps.append(name + " (conflict)")
    return gaps


def next_inputs(events, checked):
    """Name outstanding inputs without deciding eligibility or granting a repair."""
    decision = next((e for e in events if e["kind"] == "adjudication"), None)
    if decision is None:
        return ["adjudication.review", "adjudication.revision", "adjudication.adjudicator",
                "adjudication.disposition", "adjudication.decisions[id,decision,reason,evidence]",
                "paths and command per upheld repair"]
    needs = []
    for field in ("review", "disposition"):
        if field not in decision:
            needs.append(f"adjudication.{field}")
    if decision.get("disposition") == "repair":
        if not any(e["kind"] == "revised" for e in events[events.index(decision) + 1:]):
            return needs + ["revised[base,decision,revision,author,changes]"]
        verification = next((e for e in events if e["kind"] == "verification"), {})
        for field in ("repair", "revision", "verifier", "scope_only", "findings", "results"):
            if verification.get(field) is None:
                needs.append(f"verification.{field}")
    if not checked and decision.get("disposition") in ("repair", "clear"):
        needs.append("head check")
    return needs


def prepare(events, metadata):
    events = list(unique_events(events))
    if not isinstance(metadata, dict) or not events:
        raise ValueError("missing inputs")
    local = boundary(metadata, events)
    issue = label(events[0], "issue")
    if any(label(e, "issue") != issue or e["kind"] == "landed" for e in events):
        raise ValueError("expected one held issue")

    # Verification is a held-only event. Keep its original position, including
    # any regressions, and let the held router assess it against the repair.
    history = (e for e in events if e["kind"] != "verification")
    revisions, reviewers, gaps = [], [], []
    accepted = {}
    for state, event in validated(history):
        key, kind = event["id"], event["kind"]
        accepted[key] = event
        if kind in ("started", "revised"):
            revisions.append(dict(revision=event["revision"], author=event["author"]))
        if kind == "review":
            last = state.rounds[-1]
            reviewers.append(dict(event=key, round=last["round"], reviewer=event["reviewer"],
                                  revision=last["revision"], verdict_complete=last["complete"]))
            if last["round"] == 5:
                for field in ("verdict", "findings"):
                    if event.get(field) is None:
                        gaps.append(f"{key}.{field}")
                if last["complete"]:
                    event["verdict"] = "complete"
            # Even a refused sixth review must not replace the held snapshot.
            if last["round"] <= 5:
                held = state.summary(brief=True)
    if not reviewers:
        held = state.summary(brief=True)
    if len(reviewers) != 5:
        gaps.append("expected exactly five review events")
    head = state.change.head
    for field, value in (("issue", issue), ("head", head)):
        if metadata.get(field) != value:
            gaps.append(field if metadata.get(field) is None else field + " (conflict)")
    gaps.extend(compare(metadata, "revisions", revisions))
    gaps.extend(compare(metadata, "reviewers", reviewers))

    replay = []
    for original in events:
        event = accepted.get(original["id"], original)
        if event["kind"] == "verification" and "findings" in event:
            # Apply the ledger's alias rules to regression reports alone.
            # Verification is never a review and cannot consume another round.
            reports = canonical(dict(kind="review", findings=event["findings"]), state.aliases.copy())
            event = dict(event, findings=reports["findings"])
        if event["kind"] == "adjudication" and len(event["decisions"]) != len(original["decisions"]):
            gaps.append(event["id"] + ".decisions (unsupported fix)")
        replay.append(event)
    facts = dict(issue=issue, head=head, held=held, missing_or_conflicting=gaps,
                 final_review=reviewers[4]["event"] if len(reviewers) >= 5 else None,
                 next_inputs=gaps or next_inputs(replay, head in state.change.checks),
                 review_rounds=len(reviewers), review_rounds_remaining=max(0, 5 - len(reviewers)))
    return facts, project(replay, local) if not gaps else []


def project(events, local):
    """Allowlist router fields. Preserve equality across roles, paths and commands."""
    names = {}

    def mask(category, value):
        if not local:
            return value
        return names.setdefault((category, value), f"{category}-{len(names) + 1}")

    def item(row, field):
        result = dict(id=label(row, "id"))
        if field == "findings":
            result.update(scope=route.choice(row, "scope", ("in", "out")),
                          severity=route.choice(row, "severity", route.SEVERITIES),
                          claim=mask("claim", route.text(row, "claim")))
        if field == "decisions":
            result.update(decision=route.choice(row, "decision", ("uphold", "dismiss", "fixed")),
                          reason=mask("reason", route.text(row, "reason")))
            if "command" in row:
                result["command"] = mask("command", route.text(row, "command"))
        if field == "results":
            result["result"] = route.choice(row, "result", ("passed", "failed"))
        if field in ("changes", "decisions") and "paths" in row:
            result["paths"] = [mask("path", path) for path in route.paths(row)]
        evidence = route.proof(row)
        if evidence:
            result["evidence"] = {k: mask(k, v) for k, v in evidence.items()}
        return result

    replay = []
    for event in events:
        kind = event["kind"]
        record = dict(id=event["id"], issue=event["issue"], minute=event["minute"],
                      kind=kind, revision=label(event, "revision"))
        actor = {"started": "author", "revised": "author", "review": "reviewer",
                 "adjudication": "adjudicator", "verification": "verifier"}.get(kind)
        if actor and actor in event:
            record[actor] = mask("actor", route.identity(event, actor))
        for field in ("review", "base", "decision", "repair"):
            if field in event:
                record[field] = label(event, field)
        if kind == "review" and event.get("verdict") is not None:
            record["verdict"] = event["verdict"]
        if kind == "adjudication" and "disposition" in event:
            record["disposition"] = route.choice(event, "disposition", ("clear", "repair", "reject"))
        if kind == "verification" and event.get("scope_only") is not None:
            if type(event["scope_only"]) is not bool:
                raise ValueError("invalid scope")
            record["scope_only"] = event["scope_only"]
        for field in ("findings", "fixed", "decisions", "changes", "results"):
            if field in event:
                record[field] = [item(row, field) for row in route.entries(event, field)]
        replay.append(record)
    return replay


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("history", type=Path)
    parser.add_argument("metadata", type=Path)
    parser.add_argument("--follow-up", type=Path, help="ordered held events after the reviews")
    parser.add_argument("--output", type=Path, help="new local file for the router JSON Lines")
    args = parser.parse_args()
    try:
        metadata = json.loads(args.metadata.read_text(encoding="utf-8"), object_pairs_hook=distinct_fields)
        events = []
        for path in (args.history, args.follow_up):
            if path:
                with path.open(encoding="utf-8") as stream:
                    events.extend(json.loads(line, object_pairs_hook=distinct_fields)
                                  for line in stream if line.strip())
        facts, replay = prepare(events, metadata)
        print(json.dumps(facts), flush=True)
        if not replay:
            return 1
        report = route.route(replay, held_head=facts["head"])
        row = report["issues"][facts["issue"]]
        if args.output:
            with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                           "w", encoding="utf-8") as stream:
                for event in replay:
                    print(json.dumps(event), file=stream)
        print(json.dumps(dict(mode=report["mode"], recommendation=row["recommendation"],
                              reason=row["reason"], checks=row["checks"],
                              unresolved=[f["id"] for f in row["unresolved"]],
                              review_rounds_remaining=row["review_rounds_remaining"])))
        return 1 if row["recommendation"] == "escalate" else 0
    except (OSError, ValueError, KeyError, RecursionError):
        print("Invalid or unavailable input or output. Keep the hold.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
