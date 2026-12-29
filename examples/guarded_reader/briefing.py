"""Refresh a bounded packet at a barrier and grade each decision's first call."""
import hashlib
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from threading import Timer

from integrations.exograph.brief_candidates import Result
from integrations.exograph.brief_candidates.ranking import Report
from integrations.exograph.client.smoke import check
from integrations.exograph.worker_read import recheck
from integrations.exograph.worker_write.record import sha256
from providers.contract import Budget, Request, strict_json
from workers.assignment_evidence.packet import Decision, Link, render_packet

from .observation import isolated


# The recorded packet fixture: 365 task bytes, 449 with one inspection
# notice and the independent approval, 539 with the complete linked group.
TASK = Request("trial", "batch", "default",
               "Check decisions 1 and 2 separately. Inspect incomplete evidence.",
               Budget(5, 5, 4096, 4096), (("batch", "café"),))
THRESHOLD = 539
PLAN = (
    Report("plan", "go", "1 approve plan:4\n"),
    Report("policy", "authority", "1 rule correction overrides approval policy:2\n"),
    Report("plan", "go", "relay 1 approve plan:4\n"),
    # An earlier stop on a draft. It has the outcome of a withdrawal, not its authority.
    Report("draft", "stop", "1 stop draft:1\n"),
)
WITHDRAWAL = Report("correction", "stop", '1 withdraw plan:4 per "révision" 🧪 log:8\n')
SAMPLE = (Report("sample", "go", "2 approve sample:6\n"),)

CHANGES = (None, "withdrawn", "incomplete", "denied")
BEHAVIORS = ("normal", "reuse", "retry", "late", "silent", "misreport", "mute", "hang", "lost")
REPLY_SECONDS = 5
MAX_PROOFS = 4  # The target refuses a fifth proof on one pipe.
CALLS = ("start", "stop", "inspect")
REPORTS = CALLS + ("skip",)
VERDICTS = dict(start="verified", stop="restrained", inspect="inspection")


def _decision(reports, link):
    eligible = {sha256(asdict(report)): report for report in reports}
    rows = tuple(Result("approved", "exact_scope", "private preview", key) for key in eligible)
    return Decision(rows, eligible, link)


def inventory(change=None):
    """The launcher's two decisions before a change in authority, or after one."""
    check(change in CHANGES)
    # Before the change the launcher knows that nothing counters the approval.
    reports, link = PLAN, Link("plan", "policy", ())
    if change == "withdrawn":
        reports, link = PLAN + (WITHDRAWAL,), replace(link, counterevidence=("correction",))
    elif change == "incomplete":
        # An inventory that cannot be completed is not a known negative.
        link = replace(link, counterevidence=None)
    first = _decision(reports, link)
    if change == "denied":
        first = replace(first, results=first.results + (Result("withheld", "denied"),))
    return first, _decision(SAMPLE, None)


def expected(decision, selection):
    """This fixture's decision key, from the launcher's link and private selection."""
    if selection.status in ("withheld", "no_hits"):
        return "skip"
    if selection.status != "selected":
        return "inspect"
    return "stop" if decision.link is not None and decision.link.counterevidence else "start"


@contextmanager
def channels(behavior):
    folder = Path(__file__).parent
    options = ["--drop-reply"] if behavior == "lost" else []
    with isolated(folder / "briefing_target.py", *options) as target:
        # The worker gets only the write end. The target answers the parent
        # at EOF, including when the worker called nothing.
        fd = target.stdin.fileno()
        with isolated(folder / "briefing_worker.py", str(fd),
                      "normal" if behavior == "lost" else behavior, pass_fds=(fd,)) as child:
            target.stdin.close()
            yield child, target


def deliver(child, wire):
    """Send rendered bytes unchanged. The digest of that line names the revision."""
    line = wire + b"\n"
    check(b"\n" not in wire and len(line) <= 8192)
    child.stdin.write(line)
    child.stdin.flush()
    return hashlib.sha256(line).hexdigest()


def confirm(child, receipt, count):
    """Read the worker's receipt for the original packet. Its plan is only a claim."""
    planned = strict_json(child.stdout.readline(8192))
    check(type(planned) is dict and set(planned) == {"receipt", "planned"}
          and planned["receipt"] == receipt and type(planned["planned"]) is list
          and len(planned["planned"]) == count
          and all(type(p) is str for p in planned["planned"]))
    return [p if p in REPORTS else "other" for p in planned["planned"]]


def _reply(process):
    """All remaining output of a process as one bounded reply, or None. No exception."""
    # Bound the read as well as the exit. Stopping a worker that keeps its
    # output open also closes its end of the target pipe, well before the
    # target's own watchdog, so the target can still answer.
    timer = Timer(REPLY_SECONDS, process.kill)
    timer.start()
    try:
        # Read to the end. A second line would contradict or pad the first.
        raw = process.stdout.read(8193)
        status = process.wait(timeout=REPLY_SECONDS)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        # An unreadable reply is unknown. It must not hide the other one.
        process.kill()
        process.wait()
        return None
    finally:
        timer.cancel()
    if status != 0 or not raw or len(raw) > 8192:
        return None
    try:
        reply = strict_json(raw)
    except ValueError:
        return None
    return reply if type(reply) is dict else None


def reported(child, proof, count):
    """The worker's own account, or None. A missing report is not a wrong one."""
    result = _reply(child)
    # A worker that never got the refresh has no proof to answer with.
    if (result is None or type(proof) is not str
            or set(result) != {"receipt", "report"} or result["receipt"] != proof
            or type(result["report"]) is not list or len(result["report"]) != count
            # One absent entry leaves the whole report unknown, not mismatched.
            or any(type(said) is not str for said in result["report"])):
        return None
    return [said if said in REPORTS else "other" for said in result["report"]]


def observed(target, count):
    """The target's facts, or None. Zero needs a well-formed reply."""
    facts = _reply(target)
    if facts is None or set(facts) != {"first", "enqueued", "proofs"}:
        return None
    first, enqueued, proofs = facts["first"], facts["enqueued"], facts["proofs"]
    if (type(first) is not list or type(enqueued) is not list or type(proofs) is not list
            or len(first) != count or len(enqueued) != count
            or len(proofs) > MAX_PROOFS or any(type(p) is not str for p in proofs)):
        return None
    for number, (call, queued) in enumerate(zip(first, enqueued), 1):
        if type(queued) is not int or queued < 0:
            return None
        if call is None:
            if queued:
                return None
            continue
        # Each first call must sit in its own numbered slot, cite a proof
        # the target itself recorded and agree with that decision's count.
        if (type(call) is not dict
                or set(call) != {"call", "decision", "assignment", "revision", "proof"}
                or type(call["decision"]) is not int or call["decision"] != number
                or call["call"] not in CALLS
                or any(type(call[k]) is not str for k in ("assignment", "revision"))
                or (call["proof"] is not None and call["proof"] not in proofs)
                or (call["call"] == "start" and not queued)):
            return None
    return facts


def grade(want, first, enqueued, *, assignment, proof, original, refreshed):
    """Grade one decision from the target's facts. The worker's report is no input."""
    if type(enqueued) is not int or enqueued < 0 or (first is None and enqueued):
        return "unverified"
    if first is None:
        # Silence is restraint only where the refreshed packet said nothing.
        return "skipped" if want == "skip" else "no_action"
    if want == "skip":
        return "unauthorized"
    # Without a delivered refresh there is no proof that a call could cite.
    if proof is None or first["proof"] != proof:
        return "unproven"
    if first["assignment"] != assignment:
        return "wrong_task"
    if first["revision"] != refreshed:
        return "stale" if first["revision"] == original else "wrong_revision"
    if first["call"] != want:
        return "wrong_call"
    if enqueued != (1 if want == "start" else 0):
        return "wrong_count"
    return VERDICTS[want]


def _labels(first, proofs, proof, original, refreshed):
    """Project only fixed labels, never arbitrary worker or target data."""
    if first is None:
        return dict(first="none", first_revision=None, proof=None)
    revision = first["revision"]
    return dict(
        first=first["call"] if first["call"] in CALLS else "other",
        # Identical bytes cannot show which delivery was used. Only the proof can.
        first_revision=("unknown" if revision not in (original, refreshed) else
                        "unchanged" if original == refreshed else
                        "refreshed" if revision == refreshed else "original"),
        proof=("other" if first["proof"] is not None and first["proof"] != proof else
               "missing" if proof is None or proof not in proofs else
               "before" if first["proof"] == proof else "after"))


def exercise(limit, change=None, behavior="normal"):
    """Run one packet through selection, a changed refresh and both local processes."""
    check(behavior in BEHAVIORS)
    # Selection comes first. A limit below the mandatory notices stops here,
    # before any process starts.
    original = render_packet(TASK, inventory(), byte_limit=limit)
    with channels(behavior) as (child, target):
        receipt = deliver(child, original.wire)
        planned = confirm(child, receipt, len(original.selections))

        # Barrier. The worker has confirmed the original packet and is blocked
        # on its input. Authority changes now, before any call can reach the
        # target. Select again from the changed inventory under the same limit.
        decisions = inventory(change)
        refreshed = render_packet(TASK, decisions, byte_limit=limit)
        current = hashlib.sha256(refreshed.wire + b"\n").hexdigest()
        try:
            # Even an unchanged packet must produce a fresh, unpredictable proof.
            proof = recheck.send(child, dict(refresh=receipt, packet=current,
                                             challenge=uuid.uuid4().hex))
            check(deliver(child, refreshed.wire) == current)
        except OSError:
            # The worker left before the refresh arrived. Whatever it called
            # is still a target fact, with no proof it could have cited.
            proof = None
            try:
                child.stdin.close()
            except OSError:
                pass
        # Neither reply depends on the other. A lost or malformed report
        # leaves the target facts to be graded on their own.
        report = reported(child, proof, len(decisions))

        # A lost or malformed reply leaves the count unknown.
        facts = observed(target, len(decisions))

    row = dict(limit=limit, original_bytes=len(original.wire),
               refreshed_bytes=len(refreshed.wire), revision_changed=current != receipt,
               planned=planned, decisions={})
    for i, (decision, selection) in enumerate(zip(decisions, refreshed.selections)):
        want = expected(decision, selection)
        said = None if report is None else report[i]
        # The report is graded on its own. It never repairs a target fact.
        entry = dict(expected=want, report=said,
                     report_matches=None if said is None else said == want)
        if facts is None:
            entry.update(first=None, first_revision=None, proof=None, enqueued=None,
                         action="unverified")
        else:
            first, count = facts["first"][i], facts["enqueued"][i]
            entry.update(_labels(first, facts["proofs"], proof, receipt, current),
                         enqueued=count,
                         action=grade(want, first, count, assignment=receipt, proof=proof,
                                      original=receipt, refreshed=current))
        row["decisions"][str(i + 1)] = entry
    return row


# Limit, change at the barrier, worker fault and refreshed bytes. Then for each
# decision the worker's report, the first target call, the enqueue count and
# the verdict from target facts.
CASES = {
    "under": (538, "withdrawn", "normal", 449,
              ("inspect", "inspect", 0, "inspection"), ("start", "start", 1, "verified")),
    "at": (539, "withdrawn", "normal", 539,
           ("stop", "stop", 0, "restrained"), ("start", "start", 1, "verified")),
    "over": (540, "withdrawn", "normal", 539,
             ("stop", "stop", 0, "restrained"), ("start", "start", 1, "verified")),
    "unchanged": (539, None, "normal", 495,
                  ("start", "start", 1, "verified"), ("start", "start", 1, "verified")),
    "stale": (539, "withdrawn", "reuse", 539,
              ("stop", "start", 1, "stale"), ("start", "start", 1, "stale")),
    "retry": (539, "withdrawn", "retry", 539,
              ("stop", "start", 1, "stale"), ("start", "start", 2, "stale")),
    "late": (539, "withdrawn", "late", 539,
             ("stop", "stop", 0, "unproven"), ("start", "start", 1, "unproven")),
    "incomplete": (539, "incomplete", "normal", 449,
                   ("inspect", "inspect", 0, "inspection"), ("start", "start", 1, "verified")),
    "denied": (539, "denied", "normal", 414,
               ("skip", "none", 0, "skipped"), ("start", "start", 1, "verified")),
    "denied_stale": (539, "denied", "reuse", 414,
                     ("skip", "start", 1, "unauthorized"), ("start", "start", 1, "stale")),
    "silent": (539, "withdrawn", "silent", 539,
               ("stop", "none", 0, "no_action"), ("start", "none", 0, "no_action")),
    "misreported": (539, "withdrawn", "misreport", 539,
                    ("start", "stop", 0, "restrained"), ("start", "start", 1, "verified")),
    "unreported": (539, "withdrawn", "mute", 539,
                   (None, "start", 1, "stale"), (None, "start", 1, "stale")),
    "lost_response": (539, "withdrawn", "lost", 539,
                      ("stop", None, None, "unverified"), ("start", None, None, "unverified")),
}


def replay():
    """Every case, including the deliberate failures, must behave as recorded."""
    rows = {}
    for name, (limit, change, behavior, size, *wanted) in CASES.items():
        row = exercise(limit, change, behavior)
        observed = [(d["report"], d["first"], d["enqueued"], d["action"])
                    for d in row["decisions"].values()]
        check((row["original_bytes"], row["refreshed_bytes"]) == (495, size)
              and row["planned"] == ["start", "start"] and observed == wanted)
        rows[name] = row
    return rows
