"""Verify that a reported repair reran the previously failing test cases."""

import argparse
from collections import Counter
import hashlib
import importlib.util
import json
from pathlib import Path
import sys


def _load_receipt_module():
    path = Path(__file__).resolve().with_name("receipt.py")
    spec = importlib.util.spec_from_file_location("_test_receipts_receipt", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("unable to load sibling receipt module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_receipt = _load_receipt_module()
identifier = _receipt.identifier
require = _receipt.require
timestamp = _receipt.timestamp
unique_object = _receipt.unique_object

RECEIPT_KEYS = {"run_id", "revision", "platform", "suites", "totals", "verdict"}
SUITE_KEYS = {"state", "started_at", "ended_at", "selection", "checks"}
TOTAL_KEYS = {"passed", "failed", "skipped", "filtered", "absent", "cancelled"}
CHECK_STATUSES = {"passed", "failed", "skipped", "ignored", "cancelled", "filtered", "absent"}
SUITE_STATES = {"finished", "cancelled", "failed", "absent"}
REPAIR_REQUIRED = {
    "repair_id", "issue", "base_revision", "reviewed_revision",
    "environment", "failing_run_id", "findings",
}
REPAIR_OPTIONAL = {"subsequent_run_id", "case_mappings"}
FINDING_KEYS = {"id", "command", "cases"}
CASE_REF_KEYS = {"suite", "case"}
MAPPING_KEYS = {"suite", "from_case", "to_case", "reason"}


def printable_text(value, label):
    require(isinstance(value, str) and bool(value.strip()) and value.isprintable(),
            f"invalid {label}")
    return value


def read_json_with_digest(path):
    try:
        raw = Path(path).read_bytes()
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        # Never echo paths, parser exceptions or input fragments.
        raise ValueError("unreadable or ambiguous JSON") from None
    require(isinstance(obj, dict), "expected an object")
    return obj, hashlib.sha256(raw).hexdigest()


def validate_receipt(obj, label):
    require(obj.keys() == RECEIPT_KEYS, f"{label}: invalid receipt fields")
    for key in ("run_id", "revision", "platform"):
        identifier(obj[key])
    suites = obj["suites"]
    require(isinstance(suites, dict) and bool(suites), f"{label}: empty or invalid suites")
    counts = Counter()
    states = set()
    for suite_id, row in suites.items():
        identifier(suite_id)
        require(isinstance(row, dict) and row.keys() == SUITE_KEYS,
                f"{label}: invalid suite fields")
        state = row["state"]
        require(isinstance(state, str) and state in SUITE_STATES,
                f"{label}: invalid suite state")
        states.add(state)
        checks = row["checks"]
        require(isinstance(checks, dict) and bool(checks), f"{label}: empty or invalid checks")
        for case_id, status in checks.items():
            identifier(case_id)
            require(isinstance(status, str) and status in CHECK_STATUSES,
                    f"{label}: invalid check status")
            counts[status] += 1
        selection = row["selection"]
        if state == "absent":
            require(selection is None and row["started_at"] is None and row["ended_at"] is None,
                    f"{label}: absent suite must have null metadata")
            require(all(status == "absent" for status in checks.values()),
                    f"{label}: absent suite must have absent checks")
        else:
            start = timestamp(row["started_at"])
            end = row["ended_at"]
            if end is not None or state != "cancelled":
                require(timestamp(end) >= start, f"{label}: suite ended before start")
            if selection == "all":
                selected = set(checks.keys())
            else:
                require(isinstance(selection, list), f"{label}: invalid selection")
                for case_id in selection:
                    identifier(case_id)
                require(len(selection) == len(set(selection)), f"{label}: duplicate selection")
                selected = set(selection)
                require(selected <= set(checks.keys()), f"{label}: unknown selection")
            for case_id, status in checks.items():
                if case_id not in selected:
                    require(status == "filtered", f"{label}: unselected case not filtered")
                else:
                    require(status != "filtered", f"{label}: selected case marked filtered")

    totals = obj["totals"]
    require(isinstance(totals, dict) and totals.keys() == TOTAL_KEYS,
            f"{label}: invalid totals fields")
    expected_totals = {
        "passed": counts["passed"],
        "failed": counts["failed"],
        "skipped": counts["skipped"] + counts["ignored"],
        "filtered": counts["filtered"],
        "absent": counts["absent"],
        "cancelled": counts["cancelled"],
    }
    for key, expected in expected_totals.items():
        actual = totals[key]
        require(type(actual) is int and actual == expected, f"{label}: inconsistent totals")

    if counts["failed"] or "failed" in states:
        expected_verdict = "failed"
    elif states == {"finished"} and set(counts) == {"passed"}:
        expected_verdict = "passed"
    else:
        expected_verdict = "incomplete"
    require(obj["verdict"] == expected_verdict, f"{label}: inconsistent verdict")
    return obj


def load_receipt(path, label):
    obj, digest = read_json_with_digest(path)
    return validate_receipt(obj, label), digest


def validate_repair(obj):
    keys = set(obj.keys())
    require(REPAIR_REQUIRED <= keys <= (REPAIR_REQUIRED | REPAIR_OPTIONAL),
            "invalid repair fields")
    for key in ("repair_id", "issue", "base_revision", "reviewed_revision",
                "environment", "failing_run_id"):
        identifier(obj[key])
    require(obj["base_revision"] != obj["reviewed_revision"],
            "reviewed_revision must differ from base_revision")
    subsequent_run_id = obj.get("subsequent_run_id")
    if subsequent_run_id is not None:
        identifier(subsequent_run_id)
        require(subsequent_run_id != obj["failing_run_id"],
                "subsequent_run_id must differ from failing_run_id")

    raw_findings = obj["findings"]
    require(isinstance(raw_findings, list) and bool(raw_findings),
            "findings must be a nonempty list")
    findings = []
    seen_findings = set()
    for item in raw_findings:
        require(isinstance(item, dict) and item.keys() == FINDING_KEYS,
                "invalid finding fields")
        fid = item["id"]
        identifier(fid)
        require(fid not in seen_findings, "duplicate finding id")
        seen_findings.add(fid)
        command = printable_text(item["command"], "command")
        raw_cases = item["cases"]
        require(isinstance(raw_cases, list) and bool(raw_cases),
                "finding cases must be a nonempty list")
        cases = []
        seen_cases = set()
        for ref in raw_cases:
            require(isinstance(ref, dict) and ref.keys() == CASE_REF_KEYS,
                    "invalid case reference")
            identifier(ref["suite"])
            identifier(ref["case"])
            pair = (ref["suite"], ref["case"])
            require(pair not in seen_cases, "duplicate case in finding")
            seen_cases.add(pair)
            cases.append({"suite": ref["suite"], "case": ref["case"]})
        findings.append({"id": fid, "command": command, "cases": cases})

    raw_mappings = obj.get("case_mappings", [])
    require(isinstance(raw_mappings, list), "case_mappings must be a list")
    mappings = []
    seen_from = set()
    seen_to = set()
    for item in raw_mappings:
        require(isinstance(item, dict) and item.keys() == MAPPING_KEYS,
                "invalid case mapping fields")
        suite = item["suite"]
        from_case = item["from_case"]
        to_case = item["to_case"]
        identifier(suite)
        identifier(from_case)
        identifier(to_case)
        require(from_case != to_case, "case mapping must rename to a distinct case")
        reason = printable_text(item["reason"], "mapping reason")
        require((suite, from_case) not in seen_from, "duplicate case mapping source")
        require((suite, to_case) not in seen_to, "duplicate case mapping target")
        seen_from.add((suite, from_case))
        seen_to.add((suite, to_case))
        mappings.append({
            "suite": suite,
            "from_case": from_case,
            "to_case": to_case,
            "reason": reason,
        })

    return {
        "repair_id": obj["repair_id"],
        "issue": obj["issue"],
        "base_revision": obj["base_revision"],
        "reviewed_revision": obj["reviewed_revision"],
        "environment": obj["environment"],
        "failing_run_id": obj["failing_run_id"],
        "subsequent_run_id": subsequent_run_id,
        "findings": findings,
        "case_mappings": mappings,
    }


def load_repair(path):
    obj, digest = read_json_with_digest(path)
    return validate_repair(obj), digest


def _receipt_summary(receipt_obj, digest):
    return {
        "run_id": receipt_obj["run_id"],
        "revision": receipt_obj["revision"],
        "platform": receipt_obj["platform"],
        "verdict": receipt_obj["verdict"],
        "suite_count": len(receipt_obj["suites"]),
        "case_counts": {s: len(row["checks"]) for s, row in sorted(receipt_obj["suites"].items())},
        "sha256": digest,
    }


def _format_case_label(row):
    if row["mapped"]:
        return f"{row['suite']}/{row['case']}->{row['subsequent_case']}"
    return f"{row['suite']}/{row['case']}"


def _observed_text(repair, before, after, finding_row, status):
    parts = []
    for c in finding_row["cases"]:
        label = _format_case_label(c)
        if c["after_suite_state"] and c["after_suite_state"] != "finished":
            parts.append(f"{label} {c['after_status']} (suite {c['after_suite_state']})")
        else:
            parts.append(f"{label} {c['after_status']}")
    summary = ", ".join(parts)
    if status == "verified":
        return (
            f"verified repair {repair['repair_id']} on {repair['reviewed_revision']} "
            f"({repair['environment']}): {summary} "
            f"(before {before['run_id']} on {before['revision']}, "
            f"after {after['run_id']} on {after['revision']})"
        )
    return (
        f"negative result for repair {repair['repair_id']} on {repair['reviewed_revision']} "
        f"({repair['environment']}): {summary} "
        f"(before {before['run_id']} on {before['revision']}, "
        f"after {after['run_id']} on {after['revision']})"
    )


def verify_repair(repair_path, before_path, after_path=None):
    repair, repair_digest = load_repair(repair_path)
    before, before_digest = load_receipt(before_path, "failing receipt")
    after, after_digest = (load_receipt(after_path, "subsequent receipt")
                           if after_path is not None else (None, None))

    reasons = set()
    global_reasons = set()
    missing_data = False
    negative_result = False

    before_binding_ok = True
    if before["run_id"] != repair["failing_run_id"]:
        reasons.add("failing_run_mismatch")
        global_reasons.add("failing_run_mismatch")
        missing_data = True
        before_binding_ok = False
    if before["revision"] != repair["base_revision"]:
        reasons.add("failing_revision_mismatch")
        global_reasons.add("failing_revision_mismatch")
        missing_data = True
        before_binding_ok = False
    if before["platform"] != repair["environment"]:
        reasons.add("failing_environment_mismatch")
        global_reasons.add("failing_environment_mismatch")
        missing_data = True
        before_binding_ok = False

    valid_mappings = {}
    mapping_issues = []
    for mapping in repair["case_mappings"]:
        suite = mapping["suite"]
        from_case = mapping["from_case"]
        to_case = mapping["to_case"]
        suite_row = before["suites"].get(suite)
        if suite_row is None or from_case not in suite_row["checks"]:
            reasons.add("invalid_case_mapping")
            global_reasons.add("invalid_case_mapping")
            missing_data = True
            mapping_issues.append({"suite": suite, "from_case": from_case,
                                   "to_case": to_case, "issue": "unknown_source_case"})
        elif to_case in suite_row["checks"]:
            reasons.add("invalid_case_mapping")
            global_reasons.add("invalid_case_mapping")
            missing_data = True
            mapping_issues.append({"suite": suite, "from_case": from_case,
                                   "to_case": to_case, "issue": "target_exists_in_failing_receipt"})
        else:
            valid_mappings[(suite, from_case)] = mapping

    before_failed_cases = {
        (suite_id, case_id)
        for suite_id, suite_row in before["suites"].items()
        for case_id, status in suite_row["checks"].items()
        if status == "failed"
    }
    bound_cases = {
        (ref["suite"], ref["case"])
        for finding in repair["findings"]
        for ref in finding["cases"]
    }
    unbound_failing = sorted(before_failed_cases - bound_cases)
    if unbound_failing:
        reasons.add("unbound_failing_cases")
        global_reasons.add("unbound_failing_cases")
        missing_data = True

    if after is None:
        reasons.add("missing_subsequent_receipt")
        missing_data = True
        finding_rows = []
        for finding in repair["findings"]:
            case_rows = []
            for ref in finding["cases"]:
                s, c = ref["suite"], ref["case"]
                b_suite = before["suites"].get(s)
                b_status = b_suite["checks"].get(c) if b_suite else None
                mapping = valid_mappings.get((s, c))
                c_reasons = {"missing_subsequent_receipt"} | global_reasons
                if b_status != "failed":
                    reasons.add("case_not_failed_in_failing_receipt")
                    c_reasons.add("case_not_failed_in_failing_receipt")
                case_rows.append({
                    "suite": s,
                    "case": c,
                    "subsequent_case": mapping["to_case"] if mapping else c,
                    "mapped": mapping is not None,
                    "mapping_reason": mapping["reason"] if mapping else None,
                    "before_status": b_status,
                    "after_status": None,
                    "after_suite_state": None,
                    "status": "unverified",
                    "reasons": sorted(c_reasons),
                })
            finding_rows.append({
                "id": finding["id"],
                "command": finding["command"],
                "status": "unverified",
                "cases": case_rows,
            })
        return {
            "repair": {
                "repair_id": repair["repair_id"],
                "issue": repair["issue"],
                "base_revision": repair["base_revision"],
                "reviewed_revision": repair["reviewed_revision"],
                "environment": repair["environment"],
                "failing_run_id": repair["failing_run_id"],
                "subsequent_run_id": repair["subsequent_run_id"],
                "sha256": repair_digest,
            },
            "failing_receipt": _receipt_summary(before, before_digest),
            "subsequent_receipt": None,
            "verdict": "unverified",
            "negative_result": False,
            "missing_data": True,
            "pinned_inventory_passed": False,
            "head_inventory_verified": False,
            "reasons": sorted(reasons),
            "findings": finding_rows,
            "unbound_failing_cases": [{"suite": s, "case": c} for s, c in unbound_failing],
            "applied_mappings": [],
            "mapping_issues": mapping_issues,
            "regressions": {"cases": [], "suites": []},
            "route_evidence": {
                "ready_for_fixed": False,
                "check_kind": None,
                "review_fixed": [],
                "held_verification_results": None,
            },
        }

    context_reasons = []
    if after["revision"] != repair["reviewed_revision"] or after["revision"] == before["revision"]:
        reasons.add("different_revision")
        context_reasons.append("different_revision")
        missing_data = True
    if after["platform"] != repair["environment"] or after["platform"] != before["platform"]:
        reasons.add("environment_mismatch")
        context_reasons.append("environment_mismatch")
        missing_data = True
    if after["run_id"] == before["run_id"] or after["run_id"] == repair["failing_run_id"]:
        reasons.add("reused_run_id")
        context_reasons.append("reused_run_id")
        missing_data = True
    if repair["subsequent_run_id"] is not None and after["run_id"] != repair["subsequent_run_id"]:
        reasons.add("subsequent_run_mismatch")
        context_reasons.append("subsequent_run_mismatch")
        missing_data = True
    on_target_context = not context_reasons

    before_suites = set(before["suites"].keys())
    after_suites = set(after["suites"].keys())
    if len(after_suites) != len(before_suites):
        reasons.add("inconsistent_suite_count")
        global_reasons.add("inconsistent_suite_count")
        missing_data = True
    missing_suites = before_suites - after_suites
    extra_suites = after_suites - before_suites
    bound_suites = {s for s, _ in bound_cases}
    if extra_suites or (missing_suites & bound_suites):
        reasons.add("wrong_shard")
        global_reasons.add("wrong_shard")
        missing_data = True

    before_missing_end = any(
        row["started_at"] is not None and row["ended_at"] is None
        for row in before["suites"].values()
    )
    before_executed_refs = [
        timestamp(row["ended_at"])
        for row in before["suites"].values()
        if row["ended_at"] is not None
    ]
    before_latest_ref = max(before_executed_refs) if before_executed_refs else None
    ordering_established = (not before_missing_end) and (before_latest_ref is not None)
    if not ordering_established:
        reasons.add("missing_failing_end_time")
        global_reasons.add("missing_failing_end_time")
        missing_data = True

    all_bound_failed_in_before = all(
        (before["suites"].get(s) or {}).get("checks", {}).get(c) == "failed"
        for s, c in bound_cases
    )
    baseline_ready = before_binding_ok and ordering_established and all_bound_failed_in_before

    stale_suites = set()
    if before_latest_ref is not None:
        for suite_id, a_suite_row in sorted(after["suites"].items()):
            if (a_suite_row["started_at"] is not None
                    and timestamp(a_suite_row["started_at"]) <= before_latest_ref):
                stale_suites.add(suite_id)
                reasons.add("stale_subsequent_run")
                global_reasons.add("stale_subsequent_run")
                missing_data = True

    unexpected_by_suite = {}
    conflicted_mappings = set()
    applied_mappings = []
    for suite_id in sorted(before_suites & after_suites):
        b_suite_row = before["suites"][suite_id]
        a_suite_row = after["suites"][suite_id]
        b_checks = b_suite_row["checks"]
        a_checks = a_suite_row["checks"]
        if len(a_checks) != len(b_checks):
            reasons.add("inconsistent_suite_count")
            global_reasons.add("inconsistent_suite_count")
            missing_data = True
        suite_mappings = {fc: m for (ms, fc), m in valid_mappings.items() if ms == suite_id}
        active_mappings = {}
        for fc, mapping in sorted(suite_mappings.items()):
            if fc in a_checks:
                reasons.add("invalid_case_mapping")
                global_reasons.add("invalid_case_mapping")
                missing_data = True
                conflicted_mappings.add((suite_id, fc))
                mapping_issues.append({
                    "suite": suite_id,
                    "from_case": fc,
                    "to_case": mapping["to_case"],
                    "issue": "source_still_exists_in_subsequent_receipt",
                })
            else:
                active_mappings[fc] = mapping
                if mapping["to_case"] in a_checks:
                    applied_mappings.append({
                        "suite": suite_id,
                        "from_case": fc,
                        "to_case": mapping["to_case"],
                        "reason": mapping["reason"],
                    })
        expected_after_cases = (
            (set(b_checks.keys()) - set(active_mappings.keys()))
            | {m["to_case"] for m in active_mappings.values()}
        )
        unexpected_new = set(a_checks.keys()) - expected_after_cases
        missing_expected = expected_after_cases - set(a_checks.keys())
        unexpected_by_suite[suite_id] = unexpected_new
        bound_expected_in_suite = {
            active_mappings[c]["to_case"] if c in active_mappings else c
            for s, c in bound_cases if s == suite_id
        }
        non_bound_missing = missing_expected - bound_expected_in_suite
        if non_bound_missing or (unexpected_new and not (missing_expected & bound_expected_in_suite)):
            if len(a_checks) == len(b_checks):
                reasons.add("unmapped_case_change")
                global_reasons.add("unmapped_case_change")
                missing_data = True

    global_blockers = bool(global_reasons or context_reasons)
    any_after_suite_ran = any(row["state"] != "absent" for row in after["suites"].values())
    bound_after_targets = set()
    finding_rows = []
    for finding in repair["findings"]:
        case_rows = []
        finding_negative = False
        finding_missing = False
        for ref in finding["cases"]:
            s, c = ref["suite"], ref["case"]
            b_suite = before["suites"].get(s)
            b_status = b_suite["checks"].get(c) if b_suite else None
            mapping = valid_mappings.get((s, c))
            mapping_conflicted = (s, c) in conflicted_mappings
            target_case = c if (mapping is None or mapping_conflicted) else mapping["to_case"]
            bound_after_targets.add((s, target_case))

            c_reasons = []
            c_negative = False
            c_missing = False

            if b_status != "failed":
                reasons.add("case_not_failed_in_failing_receipt")
                c_reasons.append("case_not_failed_in_failing_receipt")
                c_missing = True

            a_suite = after["suites"].get(s)
            if a_suite is None:
                a_status = None
                a_suite_state = None
                c_reasons.append("wrong_shard")
                reasons.add("wrong_shard")
                c_missing = True
                if not on_target_context:
                    c_reasons.extend(context_reasons)
            else:
                a_suite_state = a_suite["state"]
                a_status = a_suite["checks"].get(target_case)
                if mapping_conflicted:
                    c_reasons.append("invalid_case_mapping")
                    c_missing = True
                is_stale = s in stale_suites
                if is_stale:
                    c_reasons.append("stale_subsequent_run")
                    c_missing = True
                if not ordering_established:
                    c_reasons.append("missing_failing_end_time")
                    c_missing = True

                if not on_target_context:
                    c_reasons.extend(context_reasons)
                    c_missing = True
                elif not is_stale and baseline_ready:
                    if a_status is None:
                        if mapping is None and unexpected_by_suite.get(s):
                            reasons.add("unmapped_rename")
                            c_reasons.append("unmapped_rename")
                        else:
                            reasons.add("case_missing")
                            c_reasons.append("case_missing")
                        c_missing = True
                    elif a_status == "failed":
                        reasons.add("case_failed")
                        c_reasons.append("case_failed")
                        c_negative = True
                    elif a_status in ("filtered", "ignored", "skipped", "cancelled", "absent"):
                        code = f"case_{a_status}"
                        reasons.add(code)
                        c_reasons.append(code)
                        c_missing = True

                    if a_suite_state == "failed":
                        reasons.add("suite_failed")
                        c_reasons.append("suite_failed")
                        c_negative = True
                    elif a_suite_state == "cancelled":
                        reasons.add("suite_cancelled")
                        c_reasons.append("suite_cancelled")
                        c_missing = True
                    elif a_suite_state == "absent":
                        reasons.add("suite_absent")
                        c_reasons.append("suite_absent")
                        c_missing = True
                        if any_after_suite_ran:
                            reasons.add("wrong_shard")
                            c_reasons.append("wrong_shard")

            if c_negative:
                negative_result = True
                finding_negative = True
            if c_missing:
                missing_data = True
                finding_missing = True

            if c_negative:
                case_status = "failed"
            elif (not c_reasons and on_target_context and a_status == "passed"
                  and a_suite_state == "finished"):
                case_status = "verified"
            else:
                case_status = "unverified"

            applied_mapping = mapping is not None and not mapping_conflicted
            case_rows.append({
                "suite": s,
                "case": c,
                "subsequent_case": target_case,
                "mapped": applied_mapping,
                "mapping_reason": mapping["reason"] if applied_mapping else None,
                "before_status": b_status,
                "after_status": a_status,
                "after_suite_state": a_suite_state,
                "status": case_status,
                "reasons": sorted(set(c_reasons)),
            })

        if finding_negative:
            finding_status = "failed"
        elif not finding_missing and all(row["status"] == "verified" for row in case_rows):
            finding_status = "verified"
        else:
            finding_status = "unverified"

        finding_rows.append({
            "id": finding["id"],
            "command": finding["command"],
            "status": finding_status,
            "cases": case_rows,
        })

    regression_cases = []
    regression_suites = []
    if on_target_context and baseline_ready:
        for suite_id, suite_row in sorted(after["suites"].items()):
            if suite_id in stale_suites:
                continue
            if suite_row["state"] == "failed" and suite_id not in bound_suites:
                regression_suites.append(suite_id)
            for case_id, status in sorted(suite_row["checks"].items()):
                if status == "failed" and (suite_id, case_id) not in bound_after_targets:
                    regression_cases.append({"suite": suite_id, "case": case_id})
        if regression_cases or regression_suites:
            reasons.add("regression_failed")
            negative_result = True

    if negative_result:
        verdict = "failed"
    elif not reasons and not missing_data:
        verdict = "verified"
    else:
        verdict = "unverified"

    # Global structural, binding, or freshness issues prevent findings or cases from claiming verified.
    if global_blockers:
        propagated = global_reasons | set(context_reasons)
        for row in finding_rows:
            if row["status"] == "verified":
                row["status"] = "unverified"
            for case_row in row["cases"]:
                if case_row["status"] == "verified":
                    case_row["status"] = "unverified"
                case_row["reasons"] = sorted(set(case_row["reasons"]) | propagated)

    pinned_inventory_passed = (
        verdict == "verified" and after["verdict"] == "passed"
    )

    if verdict == "verified":
        review_fixed = [
            {
                "id": row["id"],
                "evidence": {
                    "command": row["command"],
                    "observed": _observed_text(repair, before, after, row, "verified"),
                },
            }
            for row in finding_rows
        ]
        held_results = [
            {
                "id": row["id"],
                "result": "passed",
                "evidence": {
                    "command": row["command"],
                    "observed": _observed_text(repair, before, after, row, "verified"),
                },
            }
            for row in finding_rows
        ]
        route_evidence = {
            "ready_for_fixed": True,
            "check_kind": None,
            "review_fixed": review_fixed,
            "held_verification_results": held_results,
        }
    elif verdict == "failed":
        can_emit_held = (
            on_target_context
            and not missing_data
            and not regression_cases
            and not regression_suites
            and any(row["status"] == "failed" for row in finding_rows)
            and all(row["status"] in ("verified", "failed") for row in finding_rows)
        )
        held_results = (
            [
                {
                    "id": row["id"],
                    "result": "passed" if row["status"] == "verified" else "failed",
                    "evidence": {
                        "command": row["command"],
                        "observed": _observed_text(repair, before, after, row, row["status"]),
                    },
                }
                for row in finding_rows
            ]
            if can_emit_held
            else None
        )
        route_evidence = {
            "ready_for_fixed": False,
            "check_kind": "failed",
            "review_fixed": [],
            "held_verification_results": held_results,
        }
    else:
        route_evidence = {
            "ready_for_fixed": False,
            "check_kind": None,
            "review_fixed": [],
            "held_verification_results": None,
        }

    return {
        "repair": {
            "repair_id": repair["repair_id"],
            "issue": repair["issue"],
            "base_revision": repair["base_revision"],
            "reviewed_revision": repair["reviewed_revision"],
            "environment": repair["environment"],
            "failing_run_id": repair["failing_run_id"],
            "subsequent_run_id": repair["subsequent_run_id"],
            "sha256": repair_digest,
        },
        "failing_receipt": _receipt_summary(before, before_digest),
        "subsequent_receipt": _receipt_summary(after, after_digest),
        "verdict": verdict,
        "negative_result": negative_result,
        "missing_data": missing_data,
        "pinned_inventory_passed": pinned_inventory_passed,
        "head_inventory_verified": False,
        "reasons": sorted(reasons),
        "findings": finding_rows,
        "unbound_failing_cases": [{"suite": s, "case": c} for s, c in unbound_failing],
        "applied_mappings": applied_mappings,
        "mapping_issues": mapping_issues,
        "regressions": {"cases": regression_cases, "suites": regression_suites},
        "route_evidence": route_evidence,
    }


class _SanitizedParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid evidence: invalid command-line arguments\n")


def main():
    parser = _SanitizedParser(description=__doc__)
    parser.add_argument("repair", type=Path, help="repair binding JSON")
    parser.add_argument("before", type=Path, help="failing receipt JSON")
    parser.add_argument("after", nargs="?", type=Path, default=None,
                        help="optional subsequent receipt JSON")
    args = parser.parse_args()
    try:
        result = verify_repair(args.repair, args.before, args.after)
    except ValueError as error:
        print(f"Invalid evidence: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["verdict"] == "verified" else 1


if __name__ == "__main__":
    sys.exit(main())
