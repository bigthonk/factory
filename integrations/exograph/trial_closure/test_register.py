"""Two independent synthetic registers for offline and published-reader checks."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import date
from hashlib import sha256
import json
from unittest import TestCase
from unittest.mock import patch

from experiments.proposal_intake.__main__ import OFFER
from integrations.exograph.trial_closure.preview import preview_register
from integrations.exograph.trial_closure.register import Grant, Line, Profile
from integrations.exograph.trial_closure.sample import sample


CASES = [
    ("2025-05-07", ("River", "Peak", "Delta"), 10, None),
    ("2026-02-17", ("Elm", "Pine", "Ash"), 40, "idempotent"),
]


# Measured by verify_reader with the published collector and Exograph 0.2.0.
# Keep these independent of the preview serializer and fixture builder.
RECOVERED = {
    "Peak": ("cd2ba3ba6a8f", "943c23c9ff1f", "0986b1e543b0", [1, 2, 2]),
    "Ash": ("217077777e99", "03484da6aa8c", "4df41f066890", [1, 1, 1]),
}


class FixtureDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 3, 20)


def entry(project, kind, data, day):
    raw = f"[{kind}] {data} #stated ({day})"
    ref = f"org/exploration/{project}.md#^{sha256(raw.encode()).hexdigest()[:12]}"
    return Line(ref, "- " + raw)


def access(profile, records):
    return Grant(profile, frozenset(line.ref for line in records), 10, 11)


@contextmanager
def scenario(day, projects, start, fault):
    with sample(fault=fault) as args:
        for key in ("findings", "closures", "closed_seq"):
            del args[key]
        records = [entry("history", "scope", " ".join(projects), day)]
        refs = []
        for index, project in enumerate(projects):
            records.append(entry(project, "project", project, day))
            # Keep the non-breaking space in the original cited UTF-8 line.
            data = f"{start + index}\u00a0retry_after_ack_loss duplicate_save"
            records.append(entry(project, "finding", data, day))
            refs.append(records[-1].ref)
        records.append(entry(projects[0], "context", "Résumé — 再試行", day))
        records.append(entry(projects[1], "finding", f"{start + 7} other café", day))
        request = json.loads(OFFER)["request"]
        request["evidence_refs"] = refs
        data = json.dumps(request, sort_keys=True, separators=(",", ":")) if fault else json.dumps(request)
        records.append(entry("history", "request", data, day))
        profile = Profile("grant-1", "a" * 32, "b" * 32, frozenset({"reader"}), "org",
                          frozenset(projects), projects[-1] if fault else projects[1],
                          tuple(refs), records[-1].ref, day)
        pending = dict(request_id=request["id"], evidence_refs=sorted(refs),
                       test_id=request["test_id"], outcome="pending")
        reader = dict(coverage="complete", prior=[pending], candidates=[])
        yield dict(args, profile=profile, grant=access(profile, records),
                   records=tuple(records), reader=reader)


class RegisterTests(TestCase):
    def setUp(self):
        clock = patch("integrations.exograph.trial_closure.register.date", FixtureDate)
        clock.start()
        self.addCleanup(clock.stop)

    def denied(self, args, **changes):
        self.assertEqual(preview_register(**dict(args, **changes)), {"status": "withheld"})

    def test_exact_lines_and_event_order_without_side_effects(self):
        for case in CASES:
            with self.subTest(case=case), scenario(*case) as args:
                before = dict(args, history=args["history"].copy(), reader=deepcopy(args["reader"]),
                              report=deepcopy(args["report"]))
                fixture = args["fixture"].read_bytes()
                with patch("subprocess.Popen", side_effect=AssertionError), \
                        patch("socket.socket", side_effect=AssertionError):
                    response = preview_register(**args)
                    self.assertEqual(preview_register(**args), response)
                self.assertEqual(before, args)
                self.assertEqual(fixture, args["fixture"].read_bytes())
                profile = args["profile"]
                self.assertEqual(response["request"]["evidence_refs"], list(profile.findings))
                self.assertEqual(response["receipt"]["request_ref"], args["records"][-1].ref)
                self.assertEqual(response["closed"]["closed_seq"], case[2] + 8)
                self.assertEqual(response["closed"]["result"]["outcome"],
                                 "refuted" if case[3] else "supported")
                for key, project in (("receipt", profile.destination), ("closed", "history")):
                    line = entry(project, key, json.dumps(response[key]), profile.day)
                    self.assertEqual(response["lines"][key], line.quote)
                    if key == "receipt":
                        self.assertEqual(response["closed"]["receipt_ref"], line.ref)

    def test_match_new_home_reader_measurements_after_discarding_fixture(self):
        for case in CASES:
            with scenario(*case) as args:
                destination = args["profile"].destination
                response = preview_register(**args)
            self.assertFalse(args["fixture"].exists())
            request, receipt, closed, counts = RECOVERED[destination]
            self.assertEqual(response["receipt"]["request_ref"],
                             f"org/exploration/history.md#^{request}")
            self.assertEqual(response["receipt"]["attempt"]["counts"], counts)
            self.assertEqual(response["closed"]["receipt_ref"],
                             f"org/exploration/{destination}.md#^{receipt}")
            for key, expected in (("receipt", receipt), ("closed", closed)):
                raw = response["lines"][key][2:].encode()
                self.assertEqual(sha256(raw).hexdigest()[:12], expected)

    def test_missing_or_changed_authority_prevents_recovery(self):
        with scenario(*CASES[0]) as args, patch(
                "integrations.exograph.trial_closure.preview.reconcile", side_effect=AssertionError):
            profile, grant, current = args["profile"], args["grant"], args["current"]
            for key in ("profile", "grant", "records", "reader", "current", "now", "handoff"):
                self.denied(args, **{key: None})
            for change in (dict(observed_at=9), dict(expires_at=10), dict(expires_at=True),
                           dict(readable=grant.readable - {profile.findings[0]}),
                           dict(readable=grant.readable | {"extra"})):
                self.denied(args, grant=replace(grant, **change))
            for change in (dict(audience=profile.audience | {"extra"}), dict(day="2025-05-08"),
                           dict(destination="River"), dict(projects=profile.projects | {"Other"})):
                self.denied(args, grant=replace(grant, profile=replace(profile, **change)))
            for change in (dict(audience=frozenset({"other"})), dict(destination="Other"),
                           dict(vault="team/other"), dict(approval_id="other"),
                           dict(attempt_id="c" * 32), dict(result_ref="d" * 32),
                           dict(destination="../history"), dict(day="2026-02-30"),
                           dict(day="2026-03-21"),
                           dict(findings=profile.findings[::-1]), dict(request_ref="invented")):
                changed = replace(profile, **change)
                self.denied(args, profile=changed, grant=replace(grant, profile=changed))
            for change in (dict(recipient="other"), dict(destination="River"),
                           dict(readable=current.readable[:-1]), dict(expires_at=10),
                           dict(policy=replace(current.policy, max_minutes=12))):
                self.denied(args, current=replace(current, **change))

    def test_originals_required_and_no_silent_reformatting(self):
        with scenario(*CASES[1]) as args:
            rows = args["records"]
            for i in range(len(rows)):
                self.denied(args, records=rows[:i] + rows[i+1:])
                self.denied(args, records=rows + (rows[i],))
                self.denied(args, records=rows[:i] + (replace(rows[i], ref="invented"),) + rows[i+1:])
            for original, replacement in [("\u00a0", " "), ("duplicate_save", "single_save"),
                                          ('"id":', '"id": '), ('"id":', '"id":1,"id":')]:
                altered = tuple(replace(line, quote=line.quote.replace(original, replacement))
                                for line in rows)
                self.denied(args, records=altered)
            for change in (dict(coverage="incomplete"), dict(prior=[]),
                           dict(prior=args["reader"]["prior"] * 2)):
                self.denied(args, reader=dict(args["reader"], **change))
            for symptom in ("duplicate_save", "single_save"):
                extra = entry("Elm", "finding", f"49 retry_after_ack_loss {symptom}", CASES[1][0])
                self.denied(args, records=rows + (extra,),
                            grant=access(args["profile"], rows + (extra,)))

    def test_ambiguous_or_different_request_even_with_matching_line_id(self):
        with scenario(*CASES[0]) as args:
            profile, rows = args["profile"], args["records"]
            data = rows[-1].quote.split("] ", 1)[1].split(" #stated")[0]
            for changed in (data.replace('"version": 1', '"version": true'),
                            data.replace('"version": 1', '"version": 1, "version": 1'),
                            data.replace('"max_attempts": 1', '"max_attempts": 2'),
                            data.replace("retry", "retry\n"), data + " {}"):
                line = entry("history", "request", changed, profile.day)
                updated = replace(profile, request_ref=line.ref)
                records = rows[:-1] + (line,)
                self.denied(args, records=records, profile=updated, grant=access(updated, records))

    def test_prior_manual_closure_advances_sequence_and_prevents_reuse(self):
        with scenario(*CASES[0]) as args:
            profile = args["profile"]
            request = dict(json.loads(OFFER)["request"], id="older",
                           evidence_refs=list(profile.findings))
            context = args["records"][7].ref
            for attempt in ("manual", profile.attempt_id):
                result = dict(version=1, request_id="older", attempt_id=attempt,
                              result_refs=[context], outcome="supported", limitations=[])
                closed = dict(closed_seq=70, result=result)
                records = args["records"] + (
                    entry("history", "request", json.dumps(request), profile.day),
                    entry("history", "closed", json.dumps(closed), profile.day))
                prior = dict(test_id=request["test_id"], evidence_refs=sorted(profile.findings),
                             closed_seq=70, **result)
                reader = dict(args["reader"], prior=[prior, *args["reader"]["prior"]])
                updated = dict(args, reader=reader, records=records, grant=access(profile, records))
                if attempt == "manual":
                    response = preview_register(**updated)
                    self.assertEqual(response["closed"]["closed_seq"], 71)
                else:
                    self.denied(updated)

    def test_prior_recovered_receipt_and_result_ref_must_be_distinct(self):
        with scenario(*CASES[1]) as args:
            profile = args["profile"]
            first = preview_register(**args)
            request = dict(first["request"], id="older")
            scheduled = entry("history", "request", json.dumps(request), profile.day)
            for output in ("d" * 32, profile.result_ref):
                attempt = dict(first["receipt"]["attempt"], id="c" * 32, ref=output)
                data = dict(request_ref=scheduled.ref, attempt=attempt)
                receipt = entry("Elm", "receipt", json.dumps(data), profile.day)
                result = dict(first["closed"]["result"], request_id="older",
                              attempt_id=attempt["id"], result_refs=[output])
                closed = dict(closed_seq=51, receipt_ref=receipt.ref, result=result)
                line = entry("history", "closed", json.dumps(closed), profile.day)
                records = args["records"] + (scheduled, receipt, line)
                recovery = dict(request_ref=scheduled.ref, closed_ref=line.ref,
                                result_ref=output, counts=attempt["counts"])
                prior = dict(result, result_refs=[receipt.ref], recovery=recovery,
                             evidence_refs=sorted(profile.findings),
                             test_id=request["test_id"], closed_seq=51)
                reader = dict(args["reader"], prior=[prior, *args["reader"]["prior"]])
                updated = dict(args, reader=reader, records=records, grant=access(profile, records))
                if output == profile.result_ref:
                    self.denied(updated)
                else:
                    self.assertEqual(preview_register(**updated)["closed"]["closed_seq"], 52)
                    recovery["request_ref"] = profile.request_ref
                    self.denied(updated)
