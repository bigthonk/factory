"""Bind one disposable append cross-check per tag to the component checker."""
from dataclasses import dataclass
import re

from integrations.exograph.preflight.capabilities import Build, Report, checked_client
from integrations.exograph.reconciliation import cross_check
from metrics.handoff_audit.inputs import fields, require

from . import _hex, _label, _validate_query, capability


COMMANDS = ("call", "reconcile-append")
# worker, CLI, joint decision, sends after seed, physical rows, distinct line IDs
CASES = {
    "lost_reply": ("already_recorded", "matched", "already_recorded", 1, 2, 2),
    "prior_identical": ("hold", "matched", "hold", 1, 2, 1),
    "dropped": ("retry_original", "unchanged", "retry_original", 0, 1, 1),
}


@dataclass(frozen=True)
class Observation:
    preflight: Report
    trials: tuple = ()


def observe(source, *, approved: Build):
    """Opt in to the existing disposable workflow on a single approved copy."""
    with checked_client(source, COMMANDS, approved=frozenset({approved})) as (check, binary):
        trials = []
        if binary is not None:
            for case in CASES:
                try:
                    row = cross_check.run(binary, case)
                except Exception:
                    # Access loss and failed assertions both abort run without a
                    # complete observation. Never disclose diagnostics or retry.
                    break
                trials.append(row)
                if row["cli"] == "unavailable":
                    break
        return Observation(check, tuple(trials))


def _commands(check):
    """An explicit negative is stronger than an inconclusive help probe."""
    results = {}
    for group, value in ((check.supported, True), (check.unsupported, False),
                         (check.incomplete, None)):
        require(type(group) is tuple)
        for command in group:
            require(command in COMMANDS and command not in results)
            results[command] = value
    expected = ("incomplete" if check.incomplete else
                "unsupported" if check.unsupported else "supported")
    require(check.status == expected)
    return results


def _passed(row):
    counts = ("sends", "physical", "citations", "distinct_line_ids", "distinct_writes")
    fields(row, ("case", "worker", "cli", "decision", *counts))
    require(all(type(row[k]) is int and row[k] >= 0 for k in counts))
    decisions = ("already_recorded", "hold", "retry_original")
    require(row["worker"] in decisions and row["decision"] in decisions)
    require(row["cli"] in ("matched", "unchanged", "unresolved"))
    # A CLI match on the unmarked duplicate must still leave the worker on hold.
    physical = row["physical"]
    return (physical == row["citations"] == row["distinct_writes"]
            and (row["worker"], row["cli"], row["decision"], row["sends"],
                 physical, row["distinct_line_ids"]) == CASES[row["case"]])


def _results(observation):
    check, trials = observation.preflight, observation.trials
    require(isinstance(check, Report) and type(trials) is tuple)
    if check.build is None:
        require(check.status in ("unapproved", "incomplete") and not trials)
        return {}
    results = _commands(check)
    require(len(trials) <= len(CASES))
    if trials:
        require(all(results.get(command) is True for command in COMMANDS))
    for index, (case, row) in enumerate(zip(CASES, trials)):
        require(isinstance(row, dict) and row.get("case") == case)
        if row.get("cli") == "unavailable":
            # run() also returns this short form on a timeout before setup.
            require(index == len(trials) - 1 and type(row.get("sends")) is int
                    and row == dict(case=case, decision="hold", cli="unavailable", sends=0))
            results[case] = None
        else:
            results[case] = _passed(row)
    return results


def evidence(query, observations):
    """Convert trusted, same-context observations to ordinary spec and receipts."""
    _validate_query(query)
    require(query["probe"] == "reconcile-append" and isinstance(observations, dict))
    event = query["acceptance"]
    spec = {key: query[key] for key in ("project", "platform", "tags")}
    probes = {name: name + ".help" for name in COMMANDS}
    probes.update({case: "reconcile-append." + case for case in CASES})
    spec.update(capability="recover-append", rows=[
        dict(name=name, probe=probe, required=True, acceptance=event, revision=query["revision"])
        for name, probe in probes.items()
    ])
    receipts = []
    for tag, observation in observations.items():
        require(tag in spec["tags"] and isinstance(observation, Observation))
        results = _results(observation)
        if not results:
            continue
        build = observation.preflight.build
        require(isinstance(build, Build))
        _hex(build.sha256, 64)
        # Keep the two platform fields unambiguous without architecture aliases.
        for part in (build.system, build.machine):
            require(isinstance(part, str) and re.fullmatch("[A-Za-z0-9_]+", part))
        platform = build.system + "-" + build.machine
        _label(platform)
        for name, passed in results.items():
            receipts.append(dict(project=query["project"], repository=event["repository"],
                                 issue=event["issue"], acceptance_id=event["id"],
                                 revision=query["revision"], probe=probes[name], tag=tag,
                                 platform=platform, sha256=build.sha256, passed=passed))
    return spec, receipts


def report(root, query, releases, observations):
    spec, receipts = evidence(query, observations)
    return capability.report(root, spec, releases, receipts)
