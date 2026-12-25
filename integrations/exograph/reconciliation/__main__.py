"""Follow one issue from an approved handoff to a landing, its reversal and a report.

Two synthetic workers run as processes of their own against an HTTP service on loopback. Every
step checks its result, and the first surprise ends the run with exit status 1. By default the
service is a bundled imitation. `--exograph PATH` starts a real Exograph binary instead, in a
temporary folder that is removed afterwards. There is no option for any other service.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from integrations.exograph.client.fixture_server import VAULT
from integrations.exograph.client.smoke import SmokeFailure
from integrations.exograph.outcomes import GitHub, reconcile
from integrations.exograph.reconciliation import report as reports
from integrations.exograph.reconciliation import worker
from integrations.exograph.reconciliation.corrections import correct, link, verified_landing
from integrations.exograph.reconciliation.reader import approved, locator, record_id
from integrations.exograph.worker_write.demo import ROOT, WORKERS, Desk, example
from integrations.exograph.worker_write.record import note_path, parse
from integrations.exograph.worker_write.service import LocalTeam, Relay, TeamService
from integrations.exograph.worker_write.settings import load_settings
from integrations.exograph.worker_write.task import load_json

FIXTURES = Path(__file__).with_name("fixtures")
A, B, REVIEWER = "agent:writer-a", "agent:writer-b", "agent:reviewer"
REPOSITORY, SOURCE_FILE = "sample/export", "src/export.py"
COHORT = dict(memory="on", model="sample-model", task="feature", size="small", risk="low")


class Surprise(Exception):
    """A step did not do what this story needs. Names the step only."""


def expect(holds, step):
    if not holds:
        raise Surprise(step)


def reordered(data):
    """The same GitHub answers in another order, with every row but the checks sent twice."""
    return dict(data, lists={name: rows[::-1] * 2 for name, rows in data["lists"].items()},
                check_runs=data["check_runs"][::-1])


def later(data, more):
    """What a read finds after the changes in `more`."""
    lists = {name: data["lists"].get(name, []) + more["lists"].get(name, [])
             for name in {**data["lists"], **more["lists"]}}
    return dict(data, lists=lists, check_runs=data["check_runs"] + more["check_runs"])


def read_github(folder, data, source, stop_after=None):
    """Read a fixture through the adapter's own command. None if the read was cut off."""
    given, state = Path(folder) / (source + ".pages.json"), Path(folder) / (source + ".state.json")
    given.write_text(json.dumps(data), encoding="utf-8")
    command = [sys.executable, str(ROOT / "integrations" / "github" / "run.py"),
               "--fixture", str(given), "--state", str(state)]
    if stop_after is not None:
        command += ["--stop-after", str(stop_after)]
    done = subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
    if done.returncode == 75:
        return None
    expect(done.returncode == 0, "read GitHub")
    return GitHub(data["repository"], source, load_json(state)["snapshot"])


class Story:
    def __init__(self, folder, service, relay):
        self.folder, self.relay, self.service = Path(folder), relay, service
        self.desk, self.trace = Desk(folder, service, relay), reports.Trace()
        with open(FIXTURES / "events.jsonl", "rb") as stream:
            self.lines = stream.read().splitlines()
        self.events = {row["id"]: row for row in map(json.loads, self.lines)}
        self.github, self.second, self.reversal = (
            load_json(FIXTURES / name) for name in ("github.json", "second.json", "reversal.json"))
        self.workers = {}  # attempt -> worker

    # Processes -----------------------------------------------------------------------------

    def _process(self, module, given, *options, **environment):
        done = subprocess.run(
            [sys.executable, "-m", "integrations.exograph.reconciliation." + module, *options],
            input=json.dumps(given), text=True, capture_output=True, timeout=60, cwd=ROOT,
            env=dict(self.desk.environment, **environment))
        expect(done.returncode == 0, "run the " + module)
        return json.loads(done.stdout)

    def ask_memory(self, issue, attempt, revision, identity):
        """A fresh process with this worker's own credential. It has seen no earlier step."""
        task = dict(repository=REPOSITORY, issue=issue, revision=revision, attempt=attempt,
                    paths=[SOURCE_FILE], provider="codex", model="sample-model")
        return self._process(
            "reader", task, "--settings", str(self.folder / "settings.json"), "--identity", identity,
            "--previews", str(self.folder), **{WORKERS[identity]: self.service.tokens[identity]})

    def stored(self, issue=7):
        """What a client of the other worker reads from the note, in order."""
        place = VAULT, note_path(REPOSITORY, issue)
        return [parse(line, *place) for line in self.desk.lines(issue)]

    def everything(self):
        return self.stored(7) + self.stored(8)

    def act(self, ticket, brief):
        """A worker process gets its ticket and the brief, and no credential."""
        return self._process("worker", dict(ticket=ticket, brief=brief))

    # One attempt ---------------------------------------------------------------------------

    def begin(self, event, revision, ticket):
        """Start an attempt, look up memory and let a new worker process act on it."""
        start = self.events[event]
        issue, attempt, identity = start["issue"], start["attempt"], start["x_author"]
        self.workers[attempt] = identity
        self.trace.observe(start)
        self.trace.add("memory", "assigned", issue, attempt=attempt, worker=identity, **COHORT)
        # The operator lists what the vault holds on this file, whether or not a lookup works.
        available = [locator(entry["saved"]) for entry in self.trace.handoffs]
        found = self.ask_memory(issue, attempt, revision, identity)
        self.trace.lookup(issue, attempt, available, found)
        done = self.act(ticket, found["brief"])
        shown = {json.loads(line)["source"] for line in found["brief"].splitlines()}
        expect(set(done["cited"]) <= set(done["read"]) <= shown, "cite only what was shown")
        for kind in ("read", "cited"):
            self.trace.add("memory", kind, issue, attempt=attempt, evidence=done[kind])
        return found, done

    def verify_use(self, issue, attempt, done):
        """The reviewer confirms a citation if the record is there and the change follows it."""
        rulings = {locator(saved): saved.candidate["finding"] for saved in self.stored()}
        used = [source for source in done["cited"] if rulings.get(source) == worker.RULING[1]
                and done["change"]["format"] == "jsonl"]
        self.trace.add("memory", "verified", issue, attempt=attempt, evidence=used, by=REVIEWER)
        return used

    def finish(self, issue, attempt, minute, tokens, usd, failures):
        self.trace.minute = minute
        self.trace.add("memory", "failures", issue, attempt=attempt, failures=failures)
        self.trace.add("memory", "usage", issue, attempt=attempt, tokens=tokens)
        self.trace.add("job", "stopped", issue, attempt=attempt)
        if usd is not None:
            self.trace.add("job", "cost", issue, attempt=attempt, basis="actual", usd=usd)

    # Handoffs and corrections --------------------------------------------------------------

    def save(self, name, task, result, attempt, corrects=None):
        """Preview, approve and commit with the commands of `worker_write`, nothing else. A
        correction uses those of `save`, which add the check of its vault."""
        run = self.desk.run if corrects is None else self.correction
        appends = self.relay.appends
        self.desk.handoff(name, task, result)
        shown = run("preview", name)
        expect(shown["status"] == "needs_approval", name + ": wait for approval")
        expect(run("commit", name)["status"] == "needs_approval"
               and self.relay.appends == appends, name + ": write nothing without approval")
        self.desk.decide(name, "approve")
        answer = run("commit", name)
        expect(answer["status"] == "saved" and answer["author"] == task["attempt"]["actor"]
               and self.relay.appends == appends + 1, name + ": save once under the right author")
        settings = self.settings()
        saved = approved(settings, [shown], settings.workers[task["attempt"]["actor"]].vault)[
            answer["handoff"]]
        self.trace.saved(task["attempt"]["issue"], attempt, saved, task, corrects)
        return saved

    def settings(self):
        return load_settings(self.folder / "settings.json")

    def correction(self, command, name):
        """Run `save` with the credentials of both workers, as the desk does."""
        answer = self._process(
            "save", None, command, "--settings", str(self.folder / "settings.json"),
            *self.desk.inputs(name),
            **{WORKERS[identity]: self.service.tokens[identity] for identity in WORKERS})
        if command == "preview":
            self.desk.save(name + ".preview.json", answer)
        return answer

    def routine(self, name, attempt, revision):
        """Offer a plain success. The draft finds nothing worth saving."""
        start = next(row for row in self.events.values() if row["attempt"] == attempt)
        task, _ = example("format")
        task["attempt"].update(issue=start["issue"], attempt=attempt, revision=revision,
                               actor=self.workers[attempt])
        task.update(decisions=[], anchors=[], sources={}, events=[start])
        requests = self.relay.requests
        self.desk.handoff(name, task, dict(outcome="succeeded"))
        answer = self.desk.run("commit", name)
        expect(answer["status"] == "no_record" and self.relay.requests == requests,
               name + ": save no routine result")
        self.trace.saves[attempt] = answer["status"]
        self.trace.routine += 1

    def accept(self, saved, github):
        """Accept the issue of a handoff if a landing with checks and review is proven."""
        outcome = self.outcome(saved, github)
        pull = verified_landing(outcome)
        expect(pull is not None, "verify the merge")
        self.trace.add("job", "accepted", saved.candidate["issue"], changes=["pull-%d" % pull])
        return pull

    def reopen(self, saved, github, reverts):
        """Log a reversal and the reopened issue if GitHub shows both."""
        found = self.outcome(saved, github, reverts=reverts)["github"]
        expect(found["issue_status"] == "reopened" and found["pulls"][-1]["outcome"] == "reverted",
               "find the reversal and the reopened issue")
        for number in sorted({row["by_pull"] for row in found["pulls"][-1]["reverts"]}):
            self.trace.add("job", "landed", saved.candidate["issue"], change="pull-%d" % number)
        self.trace.add("job", "reopened", saved.candidate["issue"])

    def outcome(self, saved, github, lines=None, reverts=()):
        """What became of one handoff, from the review adapter."""
        pull, finding = {"output-format": (11, "output-format"), "empty-export": (12, "empty-export"),
                         "nested-rows": (15, "rows-round-trip")}[saved.candidate["topic"]]
        return reconcile(link(saved, pull, finding), self.lines if lines is None else lines,
                         github, reverts=reverts)

    def reconcile(self, saved, github, name, line, reverts=()):
        """Propose a correction under the other worker's name and save it once approved."""
        outcome = self.outcome(saved, github, reverts=reverts)
        actor = B if saved.record.author == A else A
        proposal = correct(saved, outcome, github, actor, self.settings(), dict(
            path=SOURCE_FILE, line=line, origin=name + "-check", author="agent:checkout", shared=True))
        if proposal.status != "unsettled":
            first, last = outcome["github"]["pulls"][0], outcome["github"]["pulls"][-1]
            landing = ["replaced"] * (first is not last) + ["landed"] + [
                "reversed"] * (last["outcome"] == "reverted")
            self.trace.settle(record_id(saved), outcome["finding_decision"], ", ".join(landing))
        if proposal.status != "proposed":
            self.trace.routine += proposal.status == "routine"
            return proposal.status, outcome, None
        latest = [attempt for attempt, identity in self.workers.items()
                  if identity == actor and attempt.startswith(saved.candidate["issue"] + ":")][-1]
        return "saved", outcome, self.save(name, proposal.task, proposal.result, latest,
                                           record_id(saved))


def steps(story):
    trace, relay = story.trace, story.relay
    names = {}  # locator -> a short name for the output

    def row(step, **fields):
        return dict(step=step, **fields, records=len(trace.handoffs), appends=relay.appends)

    def cited(sources):
        return [names[source] for source in sources]

    trace.add("job", "queued", "7")
    # Worker A has no memory to go by, repeats an old habit and gets a ruling from the owner.
    task, result = example("format")
    found, done = story.begin("e1", "a0" * 20, {})
    expect(found["reason"] == "no_hits", "start without memory")
    failed = worker.check(done["change"])
    expect(failed == ["nested-values"], "fail the first check")
    trace.minute = 6
    first_try = task["attempt"]["revision"]
    trace.failed("7", "7:1", first_try)
    task["events"] = [story.events["e1"]]
    first = story.save("ruling", task, result, "7:1")
    trace.saves["7:1"] = "saved"
    names[locator(first)] = "ruling"
    story.verify_use("7", "7:1", done)
    trace.observe(story.events["e2"])
    story.finish("7", "7:1", 10, 900, "0.21", failed)
    yield row("worker A hands off an approved ruling", check=failed, author=first.record.author)

    # Worker B is a new process with another credential, and starts from A's commit.
    found, done = story.begin("e3", first.candidate["revision"], {})
    expect(found["state"] == "ready" and [entry["author"] for entry in found["found"]] == [A],
           "retrieve the ruling of another author")
    expect(worker.work({}, "")["change"]["format"] == "csv", "need memory for the right format")
    expect(worker.check(done["change"]) == [], "pass the check with the ruling")
    used = story.verify_use("7", "7:2", done)
    expect(used == [locator(first)], "act on the ruling")
    yield row("worker B retrieves it and acts on it", cites=cited(used), check=[])

    trace.observe(story.events["e4"])
    own = load_json(FIXTURES / "shortcut.json")
    own["task"]["events"] = [story.events[name] for name in ("e3", "e4")]
    second = story.save("shortcut", own["task"], own["result"], "7:2")
    trace.saves["7:2"] = "saved"
    names[locator(second)] = "shortcut"
    trace.observe(story.events["e5"])
    problem = worker.examine(done["change"])
    expect(problem == ["empty-export"], "find the problem in review")
    story.finish("7", "7:2", 23, 1200, "0.34", problem)
    yield row("review rejects worker B's change", finding="shortcut", problem=problem)

    # The replacement. Its own earlier ruling is no reuse between workers.
    found, done = story.begin("e6", second.candidate["revision"], dict(empty="empty file"))
    expect(len(done["read"]) == 2, "read both handoffs")
    expect(worker.check(done["change"]) + worker.examine(done["change"]) == [], "fix the change")
    story.verify_use("7", "7:3", done)
    for name in ("e7", "e8", "e9"):
        trace.observe(story.events[name])
    story.routine("replacement", "7:3", story.events["e9"]["revision"])

    down = read_github(story.folder, story.github, "snapshot-0", stop_after=5)
    trace.reads.append(down is not None)
    status, outcome, _ = story.reconcile(second, down, "early", 44)
    expect((down, status, outcome["finding_decision"]) == (None, "unsettled", "rejected"),
           "conclude nothing while GitHub is down")
    yield row("GitHub is unreachable", outcome=outcome["outcome"], correction=status)

    github = read_github(story.folder, story.github, "snapshot-1")
    trace.reads.append(True)
    trace.minute = 36
    status, _, _ = story.reconcile(first, github, "ruling-landed", 31)
    expect(status == "routine", "propose nothing for an expected landing")
    yield row("the replacement lands", accepted=story.accept(first, github), ruling=status)

    status, outcome, third = story.reconcile(second, github, "correction", 44)
    expect(status == "saved" and third.candidate["disagrees_with"] == [record_id(second)],
           "link the correction to the handoff")
    names[locator(third)] = "correction"
    yield row("a correction goes through approval", author=third.record.author,
              corrects=cited(["handoff:%d" % n for n in third.candidate["disagrees_with"]]),
              says=third.candidate["finding"])

    # The same facts in another order, twice, and from a later read.
    again = read_github(story.folder, reordered(story.github), "snapshot-1")
    same = story.outcome(second, again, story.lines[::-1] * 2)
    newer = read_github(story.folder, reordered(story.github), "snapshot-2")
    trace.reads += [True, True]
    anchor = dict(path=SOURCE_FILE, line=44, origin="correction-check", author="agent:checkout",
                  shared=True)
    repeat = correct(second, story.outcome(second, newer), newer, third.record.author,
                     story.settings(), anchor)
    before = relay.appends
    story.desk.handoff("again", repeat.task, repeat.result)
    answer = story.correction("commit", "again")
    expect(same["id"] == outcome["id"], "ignore the order of events")
    expect(answer["status"] == "saved" and relay.appends == before
           and len(story.stored()) == 3, "save the same correction once")
    yield row("reordered and repeated events", same_candidate=True, commit=answer["status"])
    story.finish("7", "7:3", 36, 1100, None, [])

    # Memory is down for the next issue. The job goes on, repeats a failure and still lands.
    trace.minute = 37
    trace.add("job", "queued", "8")
    relay.down = True
    found, done = story.begin("e10", story.events["e9"]["revision"], {})
    relay.down = False
    expect(found["reason"] == "unavailable" and found["continue_task"], "work without memory")
    failed = worker.check(done["change"])
    expect(failed == ["nested-values"], "repeat the failure without memory")
    trace.minute = 42
    trace.failed("8", "8:1", "89" * 20)
    trace.add("job", "intervention", "8")
    change = worker.work(dict(format="jsonl", empty="empty file"), found["brief"])["change"]
    expect(worker.check(change) + worker.examine(change) == [], "fix the repeated failure")
    story.verify_use("8", "8:1", done)
    trace.observe(story.events["e11"])
    own = load_json(FIXTURES / "lesson.json")
    own["task"]["events"] = [story.events[name] for name in ("e10", "e11")]
    lesson = story.save("lesson", own["task"], own["result"], "8:1")
    trace.saves["8:1"] = "saved"
    names[locator(lesson)] = "lesson"
    for name in ("e12", "e13"):
        trace.observe(story.events[name])
    trace.minute = 51
    data = later(story.github, story.second)
    github = read_github(story.folder, data, "snapshot-3")
    trace.reads.append(True)
    landed = story.accept(lesson, github)
    status, _, _ = story.reconcile(lesson, github, "lesson-landed", 12)
    expect(status == "routine", "propose nothing for an expected landing")
    story.finish("8", "8:1", 51, 1500, "0.40", failed)
    yield row("memory is down when issue 8 starts", lookup=found["reason"], repeats=failed,
              accepted=landed, lesson=status)

    # The landing is reversed. Both handoffs get a new correction, and nothing is edited.
    lines = story.desk.lines(7)
    data = later(data, story.reversal)
    github = read_github(story.folder, reordered(data), "snapshot-4")
    trace.reads.append(True)
    trace.minute = 60
    reverts = story.reversal["reverts"]
    story.reopen(first, github, reverts)
    for saved, name, line in ((first, "ruling-reversed", 31), (second, "shortcut-reversed", 44)):
        status, outcome, made = story.reconcile(saved, github, name, line, reverts)
        expect(status == "saved" and outcome["github"]["pulls"][-1]["outcome"] == "reverted",
               "correct the record after the reversal")
        names[locator(made)] = name
    expect(story.desk.lines(7)[:3] == lines, "leave earlier records alone")
    yield row("the merge is reversed", corrects=["ruling", "shortcut"],
              says=made.candidate["finding"])

    report = reports.build(trace, story.everything())
    expect(len(report["handoffs"]) == relay.appends == 6, "store approved records only")
    expect(all(entry["stored_as_approved"] and entry["author_kept"]
               and entry["citations_kept"] == entry["citations"] > 0
               and entry["link_kept"] in (None, True) for entry in report["handoffs"]),
           "keep author and evidence")
    expect(report["memory"]["reuse"]["pairs"] == 1 and report["failures"] == dict(
        neither=1, memory_only=1, job_only=2, both=0, unknown=0), "separate memory and job failures")
    yield row("the report is ready", verified_uses=report["memory"]["reuse"]["pairs"],
              missed=report["memory"]["missed"]["missed"], failures=report["failures"])

    # After the reported window a new worker starts from the reversed branch.
    found = story.ask_memory("7", "7:4", made.candidate["revision"], B)
    text = [json.loads(line) for line in found["brief"].splitlines()]
    expect([entry["source"] for entry in text[:2]] == sorted(
        [name for name in names if names[name].endswith("-reversed")],
        key=lambda name: int(name.partition(":")[2]))
        and all(entry["revision"] == "current" for entry in text[:2])
        and all(entry["revision"] == "drift" for entry in text[2:]) and len(text) == 5,
        "show the corrections first")
    done = story.act({}, found["brief"])
    expect(done["cited"] == [] and cited(done["asks"]) == ["ruling"], "ask about a disputed ruling")
    yield row("the next worker asks before it follows a disputed ruling", asks=cited(done["asks"]),
              current=sorted(
                  cited(entry["source"] for entry in text[:2])),
              older=sorted(cited(entry["source"] for entry in text[2:])))


def publish(folder, trace, stored):
    """Write the redacted report and the synthetic logs behind it."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    report = reports.build(trace, stored)

    def lines(rows):
        return "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows)

    for name, text in (("report.json", reports.to_json(report)), ("report.md", reports.to_markdown(report)),
                       ("job.jsonl", lines(trace.job)), ("memory.jsonl", lines(trace.memory))):
        (folder / name).write_text(text, encoding="utf-8")


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="reconciliation", description=__doc__.partition("\n")[0])
    parser.add_argument("--exograph", metavar="PATH",
                        help="an Exograph binary to run instead of the imitation")
    parser.add_argument("--report", metavar="FOLDER", help="write the report and its logs here")
    options = parser.parse_args(arguments)
    try:
        with LocalTeam(options.exograph) if options.exograph else TeamService() as service:
            with Relay(service.url) as relay, TemporaryDirectory() as folder:
                story = Story(folder, service, relay)
                for row in steps(story):
                    print(json.dumps(row), flush=True)
                if options.report:
                    publish(options.report, story.trace, story.everything())
    except (Surprise, SmokeFailure) as error:
        reason = str(error)
    except Exception as error:  # Its text may hold a path or an address.
        reason = "unexpected " + type(error).__name__
    else:
        print(json.dumps(dict(step="passed")))
        return 0
    print(json.dumps(dict(step="failed", reason=reason)))
    return 1


if __name__ == "__main__":
    sys.exit(main())
