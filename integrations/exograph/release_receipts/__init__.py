"""Bind one complete example-compatibility run to an installed package."""
import hashlib
import re

from integrations.exograph.artifact_observer import decode
from metrics.handoff_audit.inputs import fields, require
from metrics.release_coverage import _hex, _validate_query, _validate_receipt


DEFAULT = {"verify-citations", "installed-handoff", "recorded-history", "client-freshness"}
OUTCOME = {
    "pass": True,
    "incompatible_response": False,
    "unavailable_command": False,
    "missing_prerequisite": None,
    "inconclusive": None,
}


def _check_probes(entry, version, codex):
    """Before smoke tests, one failed probe stops the entire invocation."""
    require(isinstance(version, str))
    require(re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][\w.+-]+)?", version, re.ASCII))
    observed = entry["version"]
    require(observed is None or observed == version)
    help_step = "codex-workflow --help" if codex else "--help"
    steps = {"binary": "missing_prerequisite"}
    for flag in ("--version", help_step):
        steps[flag] = "incompatible_response"
        steps[flag + " timeout"] = steps[flag + " output limit"] = "inconclusive"

    outcomes = {(r.get("step"), r["status"]) for r in entry["results"]}
    for step, status in outcomes:
        if step in steps:
            require(len(outcomes) == 1 and status == steps[step])
            if step != "binary":
                require((observed is None) == step.startswith("--version"))
        else:
            require(observed is not None)
            require(not step or not step.startswith(("--", "codex-workflow --help")))


def _result(matrix, run, version):
    """Require one whole invocation, including the rows we won't export."""
    require(isinstance(matrix, list) and len(matrix) == 1)
    entry = matrix[0]
    workflows = DEFAULT
    if run["probe"] == "codex-workflow":
        workflows = {"codex-workflow"}
        fields(entry, ("version", "results", "binary_sha256", "checkout_head"))
        for key in ("binary_sha256", "checkout_head"):
            require(entry[key] == run[key])
    else:
        fields(entry, ("version", "results"))

    rows = entry["results"]
    require(isinstance(rows, list) and len(rows) == len(workflows))
    results = {}
    for row in rows:
        fields(row, ("workflow", "status"), ("step",))
        name, status = row["workflow"], row["status"]
        require(isinstance(name, str) and name in workflows and name not in results)
        require(isinstance(status, str) and status in OUTCOME)
        if status == "pass":
            require("step" not in row)
        else:
            require(isinstance(row.get("step"), str) and row["step"].strip())
        results[name] = OUTCOME[status]

    _check_probes(entry, version, run["probe"] == "codex-workflow")
    require(run["probe"] in results)
    expected_exit = 0 if all(results.values()) else 1
    require(type(run["exit_code"]) is int and run["exit_code"] == expected_exit)
    return results[run["probe"]]


def collect(query, installation, run, checkout, matrix_bytes):
    """Return a release_coverage receipt from caller-authenticated local evidence."""
    try:
        return _collect(query, installation, run, checkout, matrix_bytes)
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise ValueError("invalid release receipt evidence") from None


def _collect(query, installation, run, checkout, matrix_bytes):
    # Reuse coverage's validation without starting a report or reading Git.
    _validate_query(query)
    fields(installation, ("project", "repository", "tag", "platform", "sha256",
                          "binary_sha256", "version"))
    fields(run, ("project", "repository", "issue", "acceptance_id", "revision", "probe",
                 "tag", "platform", "binary_sha256", "checkout_head", "checkout_clean",
                 "matrix_sha256", "exit_code"))
    for key in ("project", "repository", "platform", "tag", "binary_sha256"):
        require(installation[key] == run[key])
    _hex(run["binary_sha256"], 64)
    require(run["platform"] == query["platform"])
    require(run["checkout_clean"] is True and run["checkout_head"] == checkout)
    require(isinstance(checkout, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", checkout))
    require(hashlib.sha256(matrix_bytes).hexdigest() == run["matrix_sha256"])

    # The receipt carries the installed package digest, not the executable hash.
    receipt = {key: run[key] for key in ("project", "repository", "issue", "acceptance_id",
                                         "revision", "probe", "tag", "platform")}
    receipt.update(sha256=installation["sha256"], passed=None)
    _validate_receipt(query, receipt)
    receipt["passed"] = _result(decode(matrix_bytes), run, installation["version"])
    return receipt
