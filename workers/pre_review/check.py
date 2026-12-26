"""Select and run a bounded, synthetic checklist before independent review."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


# Trusted local policy. Neither commands nor arguments come from the request.
HERE = Path(__file__).resolve().parent
CHECKS = {
    "happy_path": ("journal.py", "save"),
    "interrupted_write": ("journal.py", "interrupt"),
    "missing_record": ("journal.py", "missing"),
    "uncertain_result": ("results.py", "uncertain"),
    "temporary_ownership": ("journal.py", "cleanup"),
}
SECONDS = 2
PATH_CLASSES = {
    "journal": ({"journal", "append", "checkpoints", "investigations"},
                ("interrupted_write", "missing_record", "temporary_ownership")),
    "results": ({"results", "outcomes", "report", "route"},
                ("missing_record", "uncertain_result")),
    "staging": ({"export", "audit_export", "adjudication_packet", "leases"},
                ("interrupted_write", "temporary_ownership")),
    "sample": ({"pre_review"}, tuple(CHECKS)),
}
CRITERIA = {
    "preserve_prior_write": "interrupted_write",
    "require_existing_record": "missing_record",
    "distinguish_unknown": "uncertain_result",
    "clean_only_owned": "temporary_ownership",
}


def select(paths, criteria):
    """Match exact directory components and file stems without opening paths."""
    reasons = {name: [] for name in CHECKS}
    unmapped = []
    for index, path in enumerate(paths):
        parts = path.split("/")
        if not path.isprintable() or "\\" in path or any(
            part in ("", ".", "..") or part.strip() != part for part in parts
        ):
            raise ValueError
        names = set(parts[:-1]) | {Path(parts[-1]).stem}
        matched = False
        for group, (markers, checks) in PATH_CLASSES.items():
            if markers & names:
                matched = True
                for check in checks:
                    reasons[check].append(f"path[{index}]/{group}")
        if not matched:
            unmapped.append(f"path[{index}]")
    for index, criterion in enumerate(criteria):
        if criterion in CRITERIA:
            reasons[CRITERIA[criterion]].append(f"criterion[{index}]/{criterion}")
        else:
            unmapped.append(f"criterion[{index}]")
    if any(reasons.values()):
        reasons["happy_path"].append("baseline")
    return {key: why for key, why in reasons.items() if why}, unmapped


def run_check(name, broken):
    program, probe = CHECKS[name]
    started = False
    try:
        with tempfile.TemporaryDirectory() as root:
            shutil.copyfile(HERE / program, Path(root) / program)
            argv = [sys.executable, "-I", "-S", program, probe,
                    "broken" if broken else "repaired"]
            with subprocess.Popen(
                argv, cwd=root, env={"HOME": root, "TMPDIR": root},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as child:
                started = True
                try:
                    code = child.wait(timeout=SECONDS)
                except subprocess.TimeoutExpired:
                    child.kill()
                    return started, "timeout"
                except BaseException:
                    child.kill()
                    raise
    except OSError:
        return started, "unavailable"
    # Only explicit probe responses count. A crash or even a silent exit 0
    # supplies no evidence about the assertion.
    return started, {10: "passed", 11: "failed"}.get(code, "no_result")


def evaluate(request, broken=False):
    report = {"independent_review_required": True, "checks": [],
              "fixture": "broken" if broken else "repaired"}
    if not isinstance(request, dict):
        return dict(report, status="invalid_request")
    if request.get("access") != "public-synthetic":
        return dict(report, status="access_refused")
    if set(request) != {"access", "paths", "criteria"} or not all(
        isinstance(values, list) and all(isinstance(s, str) and s.strip() for s in values)
        for values in (request["paths"], request["criteria"])
    ):
        return dict(report, status="invalid_request")
    try:
        plan, unmapped = select(request["paths"], request["criteria"])
    except ValueError:
        return dict(report, status="invalid_request")
    report["unmapped"] = unmapped
    for name, reasons in plan.items():
        started, status = run_check(name, broken)
        report["checks"].append(dict(check=name, reasons=reasons, started=started,
                                     status=status))

    statuses = {row["status"] for row in report["checks"]}
    if "failed" in statuses:
        status = "failed"
    elif not plan:
        status = "unknown_class" if unmapped else "missing_data"
    elif unmapped or statuses != {"passed"}:
        status = "incomplete"
    else:
        status = "passed"
    return dict(report, status=status)


def demo():
    request = dict(access="public-synthetic", paths=["sample/journal.py"],
                   criteria=["distinguish_unknown", "clean_only_owned"])
    reports = {
        "before": evaluate(request, broken=True),
        "unknown": evaluate(dict(request, paths=["sample/theme.css"], criteria=[])),
        "after": evaluate(request),
    }
    expected = {key: "passed" for key in CHECKS}
    before = dict(expected, interrupted_write="failed", temporary_ownership="failed")
    observed = {stage: {row["check"]: row["status"] for row in report["checks"]}
                for stage, report in reports.items()}
    verified = (observed == {"before": before, "unknown": {}, "after": expected}
                and reports["before"]["status"] == "failed"
                and reports["unknown"]["status"] == "unknown_class"
                and reports["after"]["status"] == "passed")
    print(json.dumps(dict(verified=verified, reports=reports), indent=2))
    return 0 if verified else 1


def unique_keys(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="verify the full example")
    mode.add_argument("--broken", action="store_true", help="use the faulty fixture")
    args = parser.parse_args()
    if args.demo:
        return demo()
    try:
        data = sys.stdin.buffer.read(65537)
        if len(data) > 65536:
            raise ValueError
        request = json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        request = None
    report = evaluate(request, broken=args.broken)
    print(json.dumps(report, indent=2))
    return {"passed": 0, "failed": 1}.get(report["status"], 2)


if __name__ == "__main__":
    sys.exit(main())
