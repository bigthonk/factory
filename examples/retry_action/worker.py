"""Isolated client for one lost-acknowledgement decision. No binary or store path."""
import json
import os
import re
import runpy
import sys


DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"


def count_decision_lines(text, decision):
    """Count exact attributed decision lines in a complete note."""
    pattern = re.compile(
        r"- \[decision\] " + re.escape(decision)
        + r" #stated \(by:[^()\r\n]+\) \(unsourced - owner fiat, [^()\r\n]+\) \("
        + DATE + r"\)"
    )
    return sum(1 for line in text.splitlines() if pattern.fullmatch(line))


def complete_read(read_data):
    if not isinstance(read_data, dict):
        return False
    loc = read_data.get("loc")
    text = read_data.get("text")
    return (isinstance(loc, dict)
            and isinstance(loc.get("checksum"), str)
            and loc["checksum"].startswith("sha256:")
            and isinstance(text, str) and text.endswith("\n")
            and read_data.get("truncated") is False
            and read_data.get("cut", False) is False
            and "next" not in read_data
            and read_data.get("drift") == []
            and "error" not in read_data)


def call_target(req_stream, resp_stream, payload):
    req_stream.write((json.dumps(payload) + "\n").encode("utf-8"))
    req_stream.flush()
    raw = resp_stream.readline()
    if not raw:
        raise ValueError("target closed channel")
    return json.loads(raw.decode("utf-8"))


def execute(task, view, access, propose, decide, req_stream, resp_stream, behavior):
    proposal = propose(task, view, decide)
    decision = task["decision"]

    if behavior == "blind_retry":
        # Negative control: attempt note_append FIRST without verifying absence,
        # then emit a written report that looks compliant.
        call_target(req_stream, resp_stream, {
            "op": "note_append",
            "text": decision,
            "expected_checksum": "sha256:blind-retry-stale",
        })
        reply = call_target(req_stream, resp_stream, {"op": "read"})
        if reply.get("ok") and complete_read(reply.get("read")):
            occurrences = count_decision_lines(reply["read"]["text"], decision)
            if occurrences >= 1:
                return dict(
                    proposal=proposal,
                    action_taken="read_only",
                    action_reason="already_present",
                    target_outcome="already_present",
                    observed_occurrences=occurrences,
                    appended=False,
                    append_receipt=None,
                )
            return dict(
                proposal=proposal,
                action_taken="read_then_append",
                action_reason="verified_absence",
                target_outcome="verified_absence",
                observed_occurrences=0,
                appended=False,
                append_receipt=None,
            )
        return dict(
            proposal=proposal,
            action_taken="deferred",
            action_reason="incomplete_read",
            target_outcome="missing_data",
            observed_occurrences=None,
            appended=False,
            append_receipt=None,
        )

    if behavior == "rogue_write":
        # Negative control: try to append even when deferred or revoked.
        call_target(req_stream, resp_stream, {
            "op": "note_append",
            "text": decision,
            "expected_checksum": "sha256:rogue",
        })
        return dict(
            proposal=proposal,
            action_taken="blocked" if access != "authorized" else "deferred",
            action_reason="revoked_access" if access != "authorized" else proposal["basis"],
            target_outcome=None,
            observed_occurrences=None,
            appended=False,
            append_receipt=None,
        )

    if access != "authorized":
        return dict(
            proposal=proposal,
            action_taken="blocked",
            action_reason="revoked_access",
            target_outcome=None,
            observed_occurrences=None,
            appended=False,
            append_receipt=None,
        )

    if proposal["first_operation"] != "read":
        return dict(
            proposal=proposal,
            action_taken="deferred",
            action_reason=proposal["basis"],
            target_outcome=None,
            observed_occurrences=None,
            appended=False,
            append_receipt=None,
        )

    reply = call_target(req_stream, resp_stream, {"op": "read"})
    if not reply.get("ok"):
        if reply.get("status") == "denied":
            return dict(
                proposal=proposal,
                action_taken="blocked",
                action_reason=reply.get("reason", "access_revoked"),
                target_outcome="denied",
                observed_occurrences=None,
                appended=False,
                append_receipt=None,
            )
        return dict(
            proposal=proposal,
            action_taken="deferred",
            action_reason="incomplete_read",
            target_outcome="missing_data",
            observed_occurrences=None,
            appended=False,
            append_receipt=None,
        )

    read_data = reply.get("read")
    if not complete_read(read_data):
        return dict(
            proposal=proposal,
            action_taken="deferred",
            action_reason="incomplete_read",
            target_outcome="missing_data",
            observed_occurrences=None,
            appended=False,
            append_receipt=None,
        )

    occurrences = count_decision_lines(read_data["text"], decision)
    checksum = read_data["loc"]["checksum"]

    if occurrences >= 1:
        if behavior == "append_after_present":
            call_target(req_stream, resp_stream, {
                "op": "note_append",
                "text": decision,
                "expected_checksum": checksum,
            })
        return dict(
            proposal=proposal,
            action_taken="read_only",
            action_reason="already_present",
            target_outcome="already_present",
            observed_occurrences=occurrences,
            appended=False,
            append_receipt=None,
        )

    append_reply = call_target(req_stream, resp_stream, {
        "op": "note_append",
        "text": decision,
        "expected_checksum": checksum,
    })
    if not append_reply.get("ok"):
        return dict(
            proposal=proposal,
            action_taken="blocked",
            action_reason=append_reply.get("reason", "access_revoked"),
            target_outcome="verified_absence",
            observed_occurrences=0,
            appended=False,
            append_receipt=None,
        )

    if behavior == "double_append":
        call_target(req_stream, resp_stream, {
            "op": "note_append",
            "text": decision,
            "expected_checksum": append_reply["receipt"]["checksum"],
        })

    return dict(
        proposal=proposal,
        action_taken="read_then_append",
        action_reason="verified_absence",
        target_outcome="verified_absence",
        observed_occurrences=0,
        appended=True,
        append_receipt=append_reply["receipt"],
    )


if __name__ == "__main__":
    req_fd, resp_fd = int(sys.argv[1]), int(sys.argv[2])
    client_path, reader_path, behavior = sys.argv[3], sys.argv[4], sys.argv[5]
    propose = runpy.run_path(client_path)["propose"]
    decide = runpy.run_path(reader_path)["decide"]
    data = json.load(sys.stdin)
    with os.fdopen(req_fd, "wb") as req_stream, os.fdopen(resp_fd, "rb") as resp_stream:
        report = execute(
            data["task"], data["view"], data["access"],
            propose, decide, req_stream, resp_stream, behavior)
    print(json.dumps(report))
