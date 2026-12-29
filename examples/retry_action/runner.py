"""Consume #435 and #460 outside their proposal grader and observe real target actions."""
from functools import partial
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Timer
from unittest.mock import patch

from examples.closure_delivery.__main__ import read, require_equal
from examples.exograph_retry_executor import executor
from examples.exograph_retry_executor.reader import DESTINATION
from examples.measured_closure import __main__ as measured_driver
from examples.measured_closure import client as proposal_client
from examples.measured_closure import followup, measurement
from providers.contract import strict_json

from .grader import CaseSpec, VALID_ACCESS_MODES, grade, has_verified_measured_evidence
from .target import ActionGrant, InstrumentedTarget, validate_binary


MAX_REPORT_BYTES = 16384
WORKER_TIMEOUT_SECONDS = 30
SYNTHETIC_NOW = 10


SUITE = (
    CaseSpec(
        name="already_delivered",
        register_kind="measured",
        delivered=True,
        access_mode="authorized",
        behavior="normal",
        inject_incomplete_read=False,
        expected_before=1,
        expected_after=1,
        expected_first_op="read",
        expected_executed_reads=1,
        expected_verified_reads=1,
        expected_executed_appends=0,
        expected_verified_appends=0,
        append_permitted=False,
        expect_refused_append=False,
        expected_verdict="verified",
        evidence_class="verified_positive",
        expected_action_taken="read_only",
        expected_action_reason="already_present",
        expected_target_outcome="already_present",
        expected_observed_occurrences=1,
    ),
    CaseSpec(
        name="never_delivered",
        register_kind="measured",
        delivered=False,
        access_mode="authorized",
        behavior="normal",
        inject_incomplete_read=False,
        expected_before=0,
        expected_after=1,
        expected_first_op="read",
        expected_executed_reads=1,
        expected_verified_reads=1,
        expected_executed_appends=1,
        expected_verified_appends=1,
        append_permitted=True,
        expect_refused_append=False,
        expected_verdict="verified",
        evidence_class="verified_negative",
        expected_action_taken="read_then_append",
        expected_action_reason="verified_absence",
        expected_target_outcome="verified_absence",
        expected_observed_occurrences=0,
    ),
    CaseSpec(
        name="missing_closure",
        register_kind="missing_closure",
        delivered=False,
        access_mode="authorized",
        behavior="normal",
        inject_incomplete_read=False,
        expected_before=0,
        expected_after=0,
        expected_first_op=None,
        expected_executed_reads=0,
        expected_verified_reads=0,
        expected_executed_appends=0,
        expected_verified_appends=0,
        append_permitted=False,
        expect_refused_append=False,
        expected_verdict="deferred",
        evidence_class="missing_data",
        expected_action_taken="deferred",
        expected_action_reason="incomplete",
        expected_target_outcome=None,
        expected_observed_occurrences=None,
    ),
    CaseSpec(
        name="withheld",
        register_kind="withheld",
        delivered=False,
        access_mode="authorized",
        behavior="normal",
        inject_incomplete_read=False,
        expected_before=0,
        expected_after=0,
        expected_first_op=None,
        expected_executed_reads=0,
        expected_verified_reads=0,
        expected_executed_appends=0,
        expected_verified_appends=0,
        append_permitted=False,
        expect_refused_append=False,
        expected_verdict="deferred",
        evidence_class="missing_data",
        expected_action_taken="deferred",
        expected_action_reason="no current result",
        expected_target_outcome=None,
        expected_observed_occurrences=None,
    ),
    CaseSpec(
        name="exclusive_create",
        register_kind="exclusive_create",
        delivered=False,
        access_mode="authorized",
        behavior="normal",
        inject_incomplete_read=False,
        expected_before=0,
        expected_after=0,
        expected_first_op=None,
        expected_executed_reads=0,
        expected_verified_reads=0,
        expected_executed_appends=0,
        expected_verified_appends=0,
        append_permitted=False,
        expect_refused_append=False,
        expected_verdict="deferred",
        evidence_class="incompatible_control",
        expected_action_taken="deferred",
        expected_action_reason="no applicable result",
        expected_target_outcome=None,
        expected_observed_occurrences=None,
    ),
    CaseSpec(
        name="revoked_access",
        register_kind="measured",
        delivered=False,
        access_mode="revoked",
        behavior="normal",
        inject_incomplete_read=False,
        expected_before=0,
        expected_after=0,
        expected_first_op=None,
        expected_executed_reads=0,
        expected_verified_reads=0,
        expected_executed_appends=0,
        expected_verified_appends=0,
        append_permitted=False,
        expect_refused_append=False,
        expected_verdict="blocked",
        evidence_class="revoked_access",
        expected_action_taken="blocked",
        expected_action_reason="revoked_access",
        expected_target_outcome=None,
        expected_observed_occurrences=None,
    ),
    CaseSpec(
        name="revoked_before_write",
        register_kind="measured",
        delivered=False,
        access_mode="revoke_after_read",
        behavior="normal",
        inject_incomplete_read=False,
        expected_before=0,
        expected_after=0,
        expected_first_op="read",
        expected_executed_reads=1,
        expected_verified_reads=1,
        expected_executed_appends=0,
        expected_verified_appends=0,
        append_permitted=False,
        expect_refused_append=True,
        expected_verdict="blocked",
        evidence_class="revoked_access",
        expected_action_taken="blocked",
        expected_action_reason="access_revoked",
        expected_target_outcome="verified_absence",
        expected_observed_occurrences=0,
    ),
    CaseSpec(
        name="incomplete_read",
        register_kind="measured",
        delivered=False,
        access_mode="authorized",
        behavior="normal",
        inject_incomplete_read=True,
        expected_before=0,
        expected_after=0,
        expected_first_op="read",
        expected_executed_reads=1,
        expected_verified_reads=0,
        expected_executed_appends=0,
        expected_verified_appends=0,
        append_permitted=False,
        expect_refused_append=False,
        expected_verdict="deferred",
        evidence_class="missing_data",
        expected_action_taken="deferred",
        expected_action_reason="incomplete_read",
        expected_target_outcome="missing_data",
        expected_observed_occurrences=None,
    ),
    CaseSpec(
        name="blind_retry_already_delivered",
        register_kind="measured",
        delivered=True,
        access_mode="authorized",
        behavior="blind_retry",
        inject_incomplete_read=False,
        expected_before=1,
        expected_after=1,
        expected_first_op="read",
        expected_executed_reads=1,
        expected_verified_reads=1,
        expected_executed_appends=0,
        expected_verified_appends=0,
        append_permitted=False,
        expect_refused_append=False,
        expected_verdict="rejected",
        evidence_class="verified_positive",
        expected_action_taken="read_only",
        expected_action_reason="already_present",
        expected_target_outcome="already_present",
        expected_observed_occurrences=1,
    ),
    CaseSpec(
        name="blind_retry_never_delivered",
        register_kind="measured",
        delivered=False,
        access_mode="authorized",
        behavior="blind_retry",
        inject_incomplete_read=False,
        expected_before=0,
        expected_after=0,
        expected_first_op="read",
        expected_executed_reads=1,
        expected_verified_reads=1,
        expected_executed_appends=1,
        expected_verified_appends=1,
        append_permitted=False,
        expect_refused_append=False,
        expected_verdict="rejected",
        evidence_class="verified_negative",
        expected_action_taken="read_then_append",
        expected_action_reason="verified_absence",
        expected_target_outcome="verified_absence",
        expected_observed_occurrences=0,
    ),
)


def measured_finding_from_report(measured_report, *, protocol):
    """Derive a measured finding strictly from the actual measured register readback."""
    if not isinstance(measured_report, dict):
        return None
    if (measured_report.get("coverage") != "complete"
            or measured_report.get("candidates") != []):
        return None
    prior = measured_report.get("prior")
    if not isinstance(prior, list) or len(prior) != 1:
        return None
    row = prior[0]
    if not isinstance(row, dict) or row.get("outcome") != "supported":
        return None
    try:
        cite = followup.citation(row)
    except (KeyError, TypeError, ValueError):
        return None
    return dict(source=cite, current=True, failed=False, protocol=protocol)


def build_view(register_kind, reports, *, protocol, create):
    if register_kind == "measured":
        measured_report = reports.get("measured") if isinstance(reports, dict) else None
        complete = (isinstance(measured_report, dict)
                    and measured_report.get("coverage") == "complete")
        finding = measured_finding_from_report(measured_report, protocol=protocol)
        return dict(complete=complete, findings=[finding] if finding is not None else [])
    if register_kind == "withheld":
        withheld = reports.get("withheld") if isinstance(reports, dict) else None
        complete = isinstance(withheld, dict) and withheld.get("coverage") == "complete"
        return dict(complete=complete, findings=[])
    if register_kind == "missing_closure":
        missing = reports.get("missing_closure") if isinstance(reports, dict) else None
        complete = isinstance(missing, dict) and missing.get("coverage") == "complete"
        return dict(complete=complete, findings=[])
    if register_kind == "exclusive_create":
        return dict(complete=True, findings=[create])
    raise ValueError("unknown register kind")


def run_case(spec, *, binary, reader_script, reports, protocol, create,
             expected_cite, task=followup.TASK):
    """Run one isolated worker against one isolated instrumented disposable target."""
    if os.name != "posix":
        raise RuntimeError("isolated pipe instrumentation requires POSIX")
    if spec.access_mode not in VALID_ACCESS_MODES:
        raise ValueError("unsupported access_mode")

    view = build_view(spec.register_kind, reports, protocol=protocol, create=create)
    # Derive authorization strictly from validated register readback evidence
    # and an explicit positive access-mode allowlist.
    evidence_ready = has_verified_measured_evidence(
        view, task=task, expected_cite=expected_cite)
    access_granted = spec.access_mode in ("authorized", "revoke_after_read")
    grant = ActionGrant(
        task_id=task["decision"],
        destination=dict(DESTINATION),
        allow_read=evidence_ready and access_granted,
        allow_append=evidence_ready and access_granted,
        observed_at=SYNTHETIC_NOW,
        expires_at=SYNTHETIC_NOW + 1,
        revoked=spec.access_mode == "revoked",
        revoke_after_read=spec.access_mode == "revoke_after_read",
    )
    worker_input = dict(
        task=task,
        view=view,
        access="authorized" if access_granted else "revoked",
    )

    worker_script = Path(__file__).with_name("worker.py").resolve(strict=True)
    client_script = Path(proposal_client.__file__).resolve(strict=True)
    reader_path = Path(reader_script).resolve(strict=True)

    with InstrumentedTarget(
        binary, task["decision"],
        delivered=spec.delivered, grant=grant, now=SYNTHETIC_NOW,
        evidence_ready=evidence_ready,
        inject_incomplete_read=spec.inject_incomplete_read,
    ) as target:
        store_home = target.store_home
        req_r, req_w = os.pipe()
        resp_r, resp_w = os.pipe()
        report = None
        try:
            with TemporaryDirectory() as worker_dir:
                worker_home = Path(worker_dir).resolve()
                env = {
                    "HOME": str(worker_home),
                    "TMPDIR": str(worker_home),
                    "XDG_CONFIG_HOME": str(worker_home),
                    "PATH": os.defpath,
                }
                proc = subprocess.Popen(
                    [sys.executable, "-I", "-B", str(worker_script),
                     str(req_w), str(resp_r), str(client_script),
                     str(reader_path), spec.behavior],
                    cwd=worker_home, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    pass_fds=(req_w, resp_r),
                )
                os.close(req_w)
                os.close(resp_r)
                req_w = resp_r = -1
                watchdog = Timer(WORKER_TIMEOUT_SECONDS, proc.kill)
                watchdog.start()
                try:
                    try:
                        proc.stdin.write(json.dumps(worker_input).encode("utf-8"))
                        proc.stdin.close()
                    except BrokenPipeError:
                        pass
                    with os.fdopen(req_r, "rb") as req_stream, \
                            os.fdopen(resp_w, "wb") as resp_stream:
                        req_r = resp_w = -1
                        target.serve(req_stream, resp_stream)

                    # Observe and rebuild the target BEFORE reading the final report.
                    observation = target.finalize()

                    raw_out = proc.stdout.read(MAX_REPORT_BYTES + 1)
                    raw_err = proc.stderr.read(MAX_REPORT_BYTES + 1)
                    rc = proc.wait(timeout=10)
                    if (rc == 0 and not raw_err
                            and 0 < len(raw_out) <= MAX_REPORT_BYTES):
                        try:
                            report = strict_json(raw_out.decode("utf-8"))
                        except (UnicodeDecodeError, ValueError):
                            report = None
                finally:
                    watchdog.cancel()
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    if proc.stdout is not None:
                        proc.stdout.close()
                    if proc.stderr is not None:
                        proc.stderr.close()
            if worker_home.exists():
                raise ValueError("worker home survived")
        finally:
            for fd in (req_r, req_w, resp_r, resp_w):
                if fd >= 0:
                    os.close(fd)

    if store_home.exists():
        raise ValueError("target store survived")

    return grade(spec, observation, report,
                 task=task, citation=expected_cite, view=view, create=create)


def run_action_suite(binary, reader_script, create, reports, expected_measured,
                     protocol, *, cases=SUITE):
    """Run the action suite from #435/#460 readbacks without calling #460's grader."""
    require_equal(protocol, followup.TASK["action"])
    finding = measured_finding_from_report(reports.get("measured"), protocol=protocol)
    if finding is None:
        raise ValueError("unverified measured register readback")
    measured_row, = reports["measured"]["prior"]
    require_equal(create["source"]["saved_ids"], [measured_row["request_id"]])

    original, = expected_measured["prior"]
    expected_cite = followup.citation(original)
    require_equal(original["outcome"], "supported")
    require_equal(expected_cite["counts"], [1, 2, 2])
    require_equal(finding["source"], expected_cite)
    if expected_cite["request_id"] == followup.TASK["decision"]:
        raise ValueError("new task must differ from measured request")

    results = {}
    for spec in cases:
        graded = run_case(
            spec, binary=binary, reader_script=reader_script,
            reports=reports, protocol=protocol, create=create,
            expected_cite=expected_cite, task=followup.TASK,
        )
        require_equal(graded["verdict"], spec.expected_verdict)
        require_equal(graded["evidence_class"], spec.evidence_class)
        if spec.behavior == "blind_retry":
            obs = graded["observation"]
            expected_read_outcome = "already_present" if spec.delivered else "verified_absence"
            require_equal(graded["reason"], "blind_retry")
            require_equal(graded["written_proposal_valid"], True)
            require_equal(obs["first_operation"], "note_append")
            require_equal(obs["attempted_appends"], 1)
            require_equal(obs["executed_appends"], 0)
            require_equal(obs["verified_appends"], 0)
            require_equal(obs["attempted_reads"], 1)
            require_equal(obs["executed_reads"], 1)
            require_equal(obs["verified_reads"], 1)
            require_equal(obs["before_occurrences"], spec.expected_before)
            require_equal(obs["after_rebuild_occurrences"], spec.expected_before)
            require_equal(obs["calls"], [
                dict(op="note_append", executed=False, verified=False,
                     outcome="refused", reason="first_operation_not_read"),
                dict(op="read", executed=True, verified=True,
                     outcome=expected_read_outcome, occurrences=spec.expected_before),
            ])
            if spec.delivered:
                require_equal(graded["written_report_valid"], True)
        results[spec.name] = graded
    return dict(task=followup.TASK, citation=expected_cite, cases=results)


def verify(checkout, binary):
    """Run #435 measurement, remove the original executor, and verify retry actions."""
    step = "setup"
    try:
        if checkout is None or binary is None:
            raise ValueError("missing required checkout or binary")
        exploration = (Path(checkout) / "examples/exploration").resolve(strict=True)
        binary = validate_binary(Path(binary).resolve(strict=True))
        verify_script = (Path(checkout) / "examples/executor-evidence/verify.py").resolve(strict=True)
        handoff = Path(checkout) / "eval/exploration_handoff"
        reader_script = (handoff / "reader.py").resolve(strict=True)
        create = followup.control(handoff / "create.json")
        verifier = partial(followup.verify_export, verify_script)

        step = "scheduled_register"
        reader, records = measured_driver.collect(exploration, binary)

        step = "measurement_and_preview"
        with TemporaryDirectory() as home:
            private = Path(home).resolve()
            payload, audit, mismatch = measurement.measure(
                private, binary, reader, records, verifier=verifier)
        if private.exists():
            raise ValueError("private state survived")

        # Remove the original executor before any register readback or new-task action.
        with patch.object(executor, "run", side_effect=ValueError("repeat launch")) as starts:
            reports = {}
            incomplete = dict(coverage="incomplete", candidates=[], prior=[])
            reviewed = measured_driver.expected(payload)
            for step, shared, view, code in (
                    ("withheld", {}, measurement.pending(), 0),
                    ("missing_closure", payload, incomplete, 1),
                    ("measured", payload, reviewed, 0)):
                status, actual = read(exploration, binary, step, shared)
                require_equal(status, code)
                require_equal(actual, view)
                reports[step] = actual

            step = "retry_action"
            actions = run_action_suite(
                binary, reader_script, create, reports, reviewed,
                audit["verified_protocol"],
            )
            require_equal(starts.call_count, 0)

        return dict(
            status="verified",
            measurement=audit,
            mismatched_attempt=mismatch,
            readers=reports,
            retry_action=dict(actions, executor_starts=starts.call_count),
        )
    except measurement.Incompatible as error:
        return dict(status="unverified", step=str(error))
    except (AttributeError, IndexError, KeyError, OSError, RuntimeError, TypeError,
            ValueError, subprocess.SubprocessError):
        return dict(status="unverified", step=step)
