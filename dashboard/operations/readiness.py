"""Reconcile one authorized open queue with individual, pre-capacity gate decisions."""
from collections import Counter, defaultdict

from dispatcher.plan import fields, integer
from integrations.queue_export.export import export
from metrics.usage import usage
from scheduling.refill.intake import refill
from scheduling.refill.report import age, preview
from scheduling.resume_gate.gate import Gate

from .report import REASONS, label, read, require


POLICY = {"denied", "inactive", "not_independent", "included_only", "provider_mismatch",
          "invalid_demand", "unsupported_role"}
GATE = POLICY | {"held", "unknown", "eligible"}
HOLDS = {"blocked", "approval_required", "umbrella", "decision_only"}
FACETS = ("Ownership collisions", "Active PRs", "Pending resumes", "Policy holds",
          "Provider quota holds")


def project_gate(snapshot, repo, readings):
    """Project a refill Snapshot and fixed local readings without copying route identities."""
    require(repo in snapshot.bundle["projects"])
    minute = integer(snapshot.observed, "observed")
    # Validate proposal identities, roles and lease reuse using refill's own
    # contract. A zero-length scan makes no choices or quota lookups.
    lookup = {}.get if readings is None else readings.get
    refill(snapshot, minute, lookup, limit=0)
    gate = Gate()

    def rows(claims):
        if claims is None:
            return None
        local = [claim for claim in claims if claim.work.repo == repo]
        return [dict(issue=d.claim.work.key, reason=d.reason)
                for d in gate.scan(minute, local, lookup)]

    return dict(project=repo, observed=minute, build_slots=snapshot.build_slots,
                review_slots=snapshot.review_slots, resumes=rows(snapshot.resumes),
                backlog=rows(snapshot.backlog))


def inventory(path, name, minute):
    bundle = usage.parse_json(path.read_bytes())
    # Never select a project by position or publish siblings from a shared file.
    source = bundle["projects"][name]
    data, audit = export({"projects": {name: source}}, minute)
    stock = preview(data, minute)["projects"][name]["inventory"]
    queue = (source.get("queue") or {}).get("data")
    if queue is not None:
        for issue in queue:
            label(issue)
    return queue, audit["projects"][name], stock


def eligibility(path, name):
    data = usage.parse_json(path.read_bytes())
    fields(data, "eligibility", ("project", "observed", "build_slots", "review_slots",
                                 "resumes", "backlog"))
    require(data["project"] == name)
    for key in ("observed", "build_slots", "review_slots"):
        if data[key] is not None:
            integer(data[key], key)
    for key in ("resumes", "backlog"):
        rows = data[key]
        if rows is None:
            continue
        require(isinstance(rows, list))
        grouped = defaultdict(set)
        for row in rows:
            fields(row, "decision", ("issue", "reason"))
            require(row["reason"] in GATE)
            grouped[label(row["issue"])].add(row["reason"])
        data[key] = dict(grouped)
    return data


def freshness(minutes):
    if minutes is None:
        return "age unknown"
    if minutes < 0:
        return f"future by {-minutes} min"
    return f"{minutes} min old"


def reconcile(queue, audit, stock, gate):
    """Partition observed queue IDs once. Facets may overlap even on excluded rows."""
    resumes = gate and gate["resumes"]
    backlog = gate and gate["backlog"]
    ready = set(stock["ready_issues"]) if stock else set()
    rows, counts = [], Counter()
    for issue, state in sorted(queue.items()):
        reasons, facets = [], set()
        claims = {claim["source"] for claim in audit["claims"].get(issue, ())}
        if claims & {"dispatcher", "assignments"}:
            facets.add("Ownership collisions")
            reasons.append("Already assigned or claimed")
        if "prs" in claims:
            facets.add("Active PRs")
            reasons.append("Open pull request")
        if state in HOLDS:
            facets.add("Policy holds")
            reasons.append(state.replace("_", " ").capitalize())
        elif state != "approved":
            reasons.append("Approval unknown")

        excluded = stock and stock["excluded"].get(issue)
        if excluded and issue not in ready and state == "approved" and not claims:
            for code in excluded["reasons"]:
                if code == "conflicts_with_claim":
                    facets.add("Ownership collisions")
                reasons.append(REASONS.get(code, code.replace("_", " ").capitalize()))

        pending = (resumes or {}).get(issue, set())
        offers = (backlog or {}).get(issue, set())
        if pending:
            facets.add("Pending resumes")
            reasons.append("Pending resume")
        decisions = offers | pending
        if "held" in decisions:
            facets.add("Provider quota holds")
            reasons.append("Provider quota held")
        for reason in sorted(decisions & POLICY):
            facets.add("Policy holds")
            reasons.append(reason.replace("_", " ").capitalize())
        if "unknown" in decisions:
            reasons.append("Gate decision unknown")
        if len(offers) > 1 or len(pending) > 1:
            reasons.append("Conflicting eligibility decisions")

        if not stock:
            status = "Unknown"
            reasons.append("Inventory coverage incomplete")
        elif (claims or pending or state in HOLDS
              or (excluded and excluded["category"] == "blocked")):
            status = "Excluded"
        elif len(offers) > 1:
            status = "Unknown"
        elif offers & (POLICY | {"held"}):
            status = "Excluded"
        elif issue in ready and offers == {"eligible"} and resumes is not None:
            status = "Eligible"
            reasons.append("Approved, unclaimed and gate eligible")
        else:
            status = "Unknown"
            if resumes is None or not offers:
                reasons.append("Resume or eligibility evidence missing")
        counts[status] += 1
        counts.update(facets)
        rows.append((issue, status, reasons))
    return rows, counts


def project(folder, config, minute, name):
    fields(config, "queue view", (), ("bundle", "eligibility"))

    def load(key, reader):
        path = folder / label(config[key]) if config.get(key) is not None else None
        return read(path, reader)

    bundle, error = load("bundle", lambda path: inventory(path, name, minute))
    gate, gate_error = load("eligibility", lambda path: eligibility(path, name))
    notes = {}
    queue, audit, stock = bundle or (None, None, None)
    if error:
        notes["Inventory"] = error
    else:
        for source, observed in audit["observed"].items():
            problems = audit["problems"].get(source, [])
            notes[source] = " · ".join([freshness(age(minute, observed)), *problems])
        if audit["unknown"]:
            notes["Inventory"] = "Unknown · refresh or reconcile sources"
    if gate_error:
        notes["Eligibility"] = gate_error
    else:
        minutes = age(minute, gate["observed"])
        detail = freshness(minutes)
        if minutes != 0:
            detail += " · out of date"
            gate = None
        else:
            for key in ("resumes", "backlog"):
                if gate[key] is None:
                    detail += f" · missing {key}"
        notes["Eligibility"] = detail

    rows, counts = reconcile(queue or {}, audit, stock, gate)
    current = stock is not None
    resumes_known = current and gate is not None and gate["resumes"] is not None
    complete = resumes_known and gate["backlog"] is not None
    decisions_known = complete and not counts["Unknown"] and all(
        len(reasons) == 1 and "unknown" not in reasons
        for group in ("backlog", "resumes") for reasons in gate[group].values())
    eligible = counts["Eligible"]
    depth = str(eligible) if complete and not counts["Unknown"] else (
        f"At least {eligible}" if eligible else "Unknown")
    facets = {}
    for facet in FACETS:
        if facet in ("Ownership collisions", "Active PRs"):
            known = current
        elif facet == "Pending resumes":
            known = resumes_known
        else:
            known = decisions_known
        value = counts[facet]
        facets[facet] = str(value) if known else (f"{value} observed" if value else "Unknown")
    return dict(total=len(queue) if queue is not None else None, has_data=queue is not None,
                notes=notes, rows=rows,
                depth=depth, counts=counts, facets=facets, current=current,
                build_slots=gate and gate["build_slots"], review_slots=gate and gate["review_slots"])
