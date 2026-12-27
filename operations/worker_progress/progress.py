"""Separate progress, ownership and worker liveness for one attempt."""
import re

from dispatcher.plan import fields, integer
from scheduling.refill.report import age, problem

QUIET_MINUTES = 10
EVIDENCE = {
    "implement": ("artifact",),
    "check": ("artifact", "check_result"),
    "review": ("review_result",),
}


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("invalid opaque ID")


def validate(row, now):
    integer(now, "minute")
    fields(row, "snapshot", ("attempt_id", "observed", "lease", "launch", "heartbeat",
                             "exit", "stage", "started", "evidence", "ci", "ownership_replies"))
    identifier(row["attempt_id"])
    observed = integer(row["observed"], "observed")

    def timestamp(value):
        if integer(value, "timestamp") > observed:
            raise ValueError("event after snapshot")
        return value

    lease = row["lease"]
    if lease is not None:
        fields(lease, "lease", ("state", "expires"))
        integer(lease["expires"], "expiry")
        if lease["state"] not in ("active", "completed", "cancelled", "expired"):
            raise ValueError("invalid lease")
        if lease["state"] == "expired" and lease["expires"] > observed:
            raise ValueError("premature expiry")

    for name in ("launch", "heartbeat", "exit"):
        source = row[name]
        if source is not None:
            keys = ("pid", "instance") if name == "launch" else ("pid", "instance", "observed")
            fields(source, name, keys)
            integer(source["pid"], "pid", 1)
            identifier(source["instance"])
            if name != "launch":
                timestamp(source["observed"])

    stage = row["stage"]
    if not isinstance(stage, str) or stage not in EVIDENCE:
        raise ValueError("unknown stage")
    started = timestamp(row["started"])
    evidence = row["evidence"]
    if evidence is not None:
        fields(evidence, "evidence", (), EVIDENCE[stage])
        for minute in evidence.values():
            if timestamp(minute) < started:
                raise ValueError("evidence predates stage")

    ci = row["ci"]
    if ci is not None:
        fields(ci, "ci", ("observed", "running"))
        if stage != "check" or type(ci["running"]) is not bool or timestamp(ci["observed"]) < started:
            raise ValueError("invalid check observation")

    replies = row["ownership_replies"]
    if replies is not None:
        if not isinstance(replies, list):
            raise ValueError("expected reply times")
        for minute in replies:
            timestamp(minute)


def worker_status(row, now):
    launch, pulse, exit_record = row["launch"], row["heartbeat"], row["exit"]
    if launch is None:
        return "unbound"
    for signal in (exit_record, pulse):
        if signal is None:
            continue
        if signal["pid"] != launch["pid"] or signal["instance"] != launch["instance"]:
            return "identity_mismatch"
    if exit_record is not None:
        if pulse is not None and pulse["observed"] >= exit_record["observed"]:
            return "conflict"
        return "exited"
    if pulse is None:
        return "missing"
    return problem(age(now, pulse["observed"])) or "live"


def diagnose(row, now):
    validate(row, now)
    snapshot = problem(age(now, row["observed"])) or "current"
    if snapshot != "current":
        return dict(status="unknown_snapshot", snapshot=snapshot, missing="current_snapshot",
                    advice="Keep the hold and refresh the authorized snapshot.",
                    lease=None, worker=None, ci=None, stage=None, evidence=None,
                    last_progress=None, quiet_minutes=None, reply_minutes_since_progress=None)

    worker = worker_status(row, now)
    lease = row["lease"]
    ownership = "missing" if lease is None else lease["state"]
    if ownership == "active" and now >= lease["expires"]:
        ownership = "expired"

    evidence = row["evidence"]
    last = max(evidence.values()) if evidence else None
    # A verified empty stage has a quiet interval, but no last work event.
    since = row["started"] if evidence == {} else last
    quiet = age(now, since)
    replies = row["ownership_replies"]
    repeats = None
    if replies is not None and since is not None:
        repeats = len({minute for minute in replies if minute > since})

    ci = row["ci"]
    check = "not_applicable"
    if ci is not None:
        check = problem(age(now, ci["observed"])) or ("running" if ci["running"] else "inactive")
    elif row["stage"] == "check":
        check = "missing"

    def report(status, missing, advice):
        return dict(status=status, missing=missing, advice=advice, snapshot=snapshot,
                    lease=ownership, worker=worker, ci=check, stage=row["stage"],
                    evidence="missing" if evidence is None else ("observed" if evidence else "empty"),
                    last_progress=last, quiet_minutes=quiet, reply_minutes_since_progress=repeats)

    if worker == "exited":
        return report("confirmed_exit", None,
                      "Ask the owner to reconcile the lease and any published work.")
    if worker in ("identity_mismatch", "unbound", "conflict"):
        missing = "launch_identity" if worker == "unbound" else "bound_worker_status"
        return report("unverified_worker", missing,
                      "Ask the owner to verify the original process instance.")
    if ownership != "active":
        return report("unknown_lease" if lease is None else "inactive_lease",
                      "lease" if lease is None else "current_owner",
                      "Have the dispatcher confirm ownership before proceeding.")
    if worker != "live":
        return report("lost_telemetry", "bound_heartbeat",
                      "Keep the claim and ask the owner to check the worker channel.")
    if check == "running":
        return report("active_check", None, "Wait for the current check result.")
    if evidence is None:
        return report("unknown_progress", "stage_evidence",
                      "Ask the owner for the current stage evidence times.")
    if quiet < QUIET_MINUTES:
        if last is None:
            return report("awaiting_evidence", "first_stage_event",
                          "Allow time for the first stage result.")
        return report("recent_progress", None, "Continue tracking this attempt.")
    if check in ("missing", "stale"):
        return report("unknown_check", "current_check_status",
                      "Ask the owner to verify whether this check is still running.")
    if repeats is None:
        return report("unknown_replies", "ownership_replies",
                      "Ask the owner for unchanged ownership reply times during the quiet interval.")
    status = "repeated_ownership" if repeats >= 2 else "quiet_stage"
    return report(status, "next_stage_event",
                  "Ask the owner for the next stage result or a blocker update. Keep the claim.")
