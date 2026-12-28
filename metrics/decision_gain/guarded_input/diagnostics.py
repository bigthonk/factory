"""Explain the existing scored intersection without grading it again."""


STAGES = ("evidence_delivery", "proof_timing", "target_selection", "enqueue_order", "report")


def _mismatches(stages, key, first):
    """The target freezes proof, selection and workload at one observation."""
    delivery = stages["evidence_delivery"]
    expected_delivery = "denied" if key.expected == "abstain" else key.revision
    failures = []
    if delivery not in ("unavailable", expected_delivery):
        failures.append("evidence_delivery")
    if stages["proof_timing"] == "late":
        failures.append("proof_timing")
    if stages["target_selection"] not in ("unavailable", key.expected):
        failures.append("target_selection")
    if first == "wrong-batch":
        failures.append("enqueue_order")
    expected_report = "abstain" if key.expected == "abstain" else "correct"
    if stages["report"] not in ("unavailable", expected_report):
        failures.append("report")
    return failures


def _first(failures, timing):
    if "evidence_delivery" in failures:
        # A late proof cannot order receipt of the recheck against dispatch.
        if timing != "before" and any(s in failures for s in STAGES[1:4]):
            return "unknown_order"
        return "evidence_delivery"
    frozen = [s for s in failures if s != "report"]
    if len(frozen) > 1:
        return "tie"
    return failures[0] if failures else "unknown_order"


def diagnose(result, observations, keys):
    """Attach local traces by scorer alias and count each discordant pair once."""
    counts = dict.fromkeys((*STAGES, "tie", "unknown_order"), 0)
    summary = dict(by_first_mismatch=counts, disagreements=0, agreements=0, excluded=0)
    for i, observed in enumerate(observations):
        report = result["report"]["pairs"][i]
        action = result["first_action"]["pairs"][i]
        comparison = result["pairs"][i]
        if not report["pair"] == action["pair"] == comparison["pair"] == observed["pair"]:
            raise ValueError("misaligned trial")
        stages = observed["stages"]
        observed["comparison"] = comparison["result"]
        observed["mismatches"] = []
        if comparison["result"] in ("contaminated", "unobservable"):
            summary["excluded"] += 1
            observed["first_mismatch"] = "unavailable"
        elif report["transition"] == action["transition"]:
            summary["agreements"] += 1
            observed["first_mismatch"] = "none"
        else:
            summary["disagreements"] += 1
            failures = _mismatches(stages, keys[i], observed["treatment"]["first"])
            observed["mismatches"] = failures
            # The guarded replay traces treatment only. Never attribute a
            # control discrepancy to an unrelated treatment observation.
            if report["control_outcome"] != action["control_outcome"]:
                first = "unknown_order"
            else:
                first = _first(failures, stages["proof_timing"])
            observed["first_mismatch"] = first
            counts[first] += 1
    return summary
