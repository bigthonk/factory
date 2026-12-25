import copy
import json
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from usage import (CLIENTS, FIXTURES, NO_FIELD, SCHEMA, TOKENS, estimate, load_prices,
                   normalize, read_rows, summarize)

PRICES = json.loads((FIXTURES / "prices.json").read_text(encoding="utf-8"))["prices"]
PROVIDER_MODELS = {"claude-messages": "claude-example", "codex-exec": "codex-example",
                   "grok-chat": "grok-example", "antigravity-cli": "gemini-example",
                   "gemini-api": "gemini-example"}


def report(client, usage, **changes):
    return dict(dict(kind="usage", client=client, report="r1", sequence=0, attempt="A-1",
                     model=PROVIDER_MODELS[client], funding="api", state="complete",
                     observed_at="2026-02-10T09:00:00Z", usage=usage), **changes)


def one(*rows):
    records = normalize(rows, PRICES)
    assert len(records) == 1
    return records[0]


def tokens(client, **usage):
    return one(report(client, usage))["tokens"]


CODEX = dict(input_tokens=100, cached_input_tokens=40, cache_write_input_tokens=0,
             output_tokens=10, reasoning_output_tokens=5)


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.rows = read_rows(FIXTURES / "reports.jsonl")
        self.records = {row["report"]: row for row in normalize(self.rows, PRICES)}

    def test_four_providers_and_hand_calculated_values(self):
        self.assertEqual({row["provider"] for row in self.records.values()},
                         {"claude", "codex", "grok", "gemini"})
        # report: input, uncached, cached, write, write_1h, output, estimate in USD
        expected = {
            # 1000*4 + 6000*0.4 + 1000*5 + 2000*8 + 500*20 = 37400 millionths
            "claude-r1": (10000, 4000, 6000, 3000, 2000, 500, "0.0374"),
            "claude-r2": (9200, 200, 9000, 0, 0, 1, None),
            "codex-t1": (10000, 6000, 4000, 0, None, 1000, "0.0228"),
            "codex-t2": (10000, 6000, 4000, 0, None, 1000, "0.0114"),
            "grok-r1": (2000, 1200, 800, None, None, 400, "0.0102"),
            "gemini-s1": (4300, 300, 4000, None, None, 50, "0.0017"),
            "gemini-s2": (4300, 300, 4000, None, None, 50, "0.0017"),
            "gemini-r1": (5100, 3100, 2000, None, None, 1000, "0.0116"),
            "gemini-r2": (5000, None, None, None, None, 400, None),
        }
        self.assertEqual(set(self.records), set(expected))
        for name, values in expected.items():
            with self.subTest(name):
                record = self.records[name]
                self.assertEqual(tuple(record["tokens"][field] for field in TOKENS), values[:-1])
                cost = record["list_price_estimate"]
                self.assertEqual(cost and cost["amount"], values[-1])

    def test_gemini_funding_stays_separate(self):
        allowance, credits, api = (self.records[name] for name in
                                   ("gemini-s1", "gemini-s2", "gemini-r1"))
        self.assertEqual([row["funding"] for row in (allowance, credits, api)],
                         ["allowance", "credits", "api"])
        self.assertEqual((allowance["billed"], allowance["credits"]), (None, None))
        self.assertEqual((credits["billed"], credits["credits"]["amount"]), (None, "3"))
        self.assertEqual((api["billed"]["amount"], api["credits"]), ("0.0109", None))
        # The bill differs from the list price. Neither replaces the other.
        self.assertEqual(api["list_price_estimate"]["amount"], "0.0116")

    def test_order_and_repeats_do_not_matter(self):
        expected = normalize(self.rows, PRICES)
        for seed in range(20):
            rows = copy.deepcopy(self.rows * 2)
            random.Random(seed).shuffle(rows)
            self.assertEqual(normalize(rows, PRICES), expected)

    def test_summary(self):
        rows = {(row["client"], row["funding"]): row for row in summarize(self.records.values())}
        self.assertEqual(len(rows), 6)
        claude = rows["claude-messages", "api"]
        self.assertEqual((claude["reports"], claude["partial_reports"]), (2, 1))
        self.assertEqual(claude["tokens"]["output"], {"known": 500, "reports_without": 1})
        self.assertEqual(claude["billed"], {"known": {}, "reports_without": 2})
        codex = rows["codex-exec", "allowance"]
        self.assertEqual(codex["list_price_estimate"],
                         {"known": {"USD": "0.0342"}, "reports_without": 0})
        self.assertEqual(codex["billed"]["known"], {})
        self.assertEqual(codex["tokens"]["cache_write"], {"known": 0, "reports_without": 0})
        gemini = rows["gemini-api", "api"]
        self.assertEqual(gemini["tokens"]["cached_input"], {"known": 2000, "reports_without": 1})
        self.assertEqual(gemini["tokens"]["cache_write"], {"known": None, "reports_without": 2})
        self.assertEqual(gemini["billed"], {"known": {"USD": "0.0109"}, "reports_without": 1})
        self.assertEqual(rows["antigravity-cli", "credits"]["credits"]["known"], {"credits": "3"})

    def test_commands(self):
        root = Path(__file__).parent
        for command in (["usage.py"], ["usage.py", "--summary"], ["quota.py"]):
            done = subprocess.run([sys.executable, str(root / command[0]), *command[1:]],
                                  capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            self.assertIsInstance(json.loads(done.stdout), list)

    def test_unreadable_files_are_not_named(self):
        root, missing = Path(__file__).parent, "CANARY-location/missing"
        for command in (["usage.py", missing], ["usage.py", "--prices", missing],
                        ["quota.py", missing]):
            done = subprocess.run([sys.executable, str(root / command[0]), *command[1:]],
                                  capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stderr),
                             (1, "error: cannot read an input file\n"))

    def test_malformed_files_and_options(self):
        root = Path(__file__).parent
        with tempfile.TemporaryDirectory() as folder:
            for content in ('{"prices": null}', "{}", "[]", "CANARY", "[" * 100000):
                path = Path(folder, "CANARY.json")
                path.write_text(content, encoding="utf-8")
                for command in (["usage.py", "--prices", str(path)], ["usage.py", str(path)],
                                ["quota.py", str(path)]):
                    self.check_clean_failure(root, command)
        for minutes in ("0", "1440000000000"):
            self.check_clean_failure(root, ["quota.py", "--max-age-minutes", minutes])

    def check_clean_failure(self, root, command):
        done = subprocess.run([sys.executable, str(root / command[0]), *command[1:]],
                              capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertRegex(done.stderr, r"\Aerror: [^\n]+\n\Z")
        self.assertNotIn("CANARY", done.stderr)

    def test_import_from_repository_root(self):
        done = subprocess.run([sys.executable, "-c", "from metrics.usage.quota import assess"],
                              cwd=Path(__file__).parents[2], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))


class StreamTests(unittest.TestCase):
    start = report("claude-messages", dict(input_tokens=7, cache_read_input_tokens=0,
                                           cache_creation_input_tokens=0, output_tokens=1),
                   state="partial")

    def test_partial_is_never_priced_or_summed(self):
        record = one(self.start)
        self.assertEqual((record["state"], record["tokens"]["output"]), ("partial", 1))
        self.assertIsNone(record["list_price_estimate"])
        self.assertEqual(summarize([record])[0]["tokens"]["output"],
                         {"known": None, "reports_without": 1})
        grok = one(report("grok-chat", dict(cost_in_usd_ticks=5), state="partial"))
        self.assertIsNone(grok["billed"])

    def test_final_snapshot_replaces_partial(self):
        end = dict(self.start, sequence=1, state="complete", usage=dict(output_tokens=9))
        record = one(end, self.start)
        self.assertEqual((record["tokens"]["input"], record["tokens"]["output"]), (7, 9))

    def test_placeholder_output_is_not_promoted(self):
        end = dict(self.start, sequence=1, state="complete", usage={})
        self.assertIsNone(one(self.start, end)["tokens"]["output"])

    def test_other_clients_do_not_inherit_old_counts(self):
        early = report("codex-exec", CODEX, state="partial")
        late = report("codex-exec", dict(CODEX, cached_input_tokens=None), sequence=1)
        self.assertIsNone(one(early, late)["tokens"]["cached_input"])

    def test_conflicts(self):
        row = report("codex-exec", CODEX)
        bigger = dict(CODEX, output_tokens=11)
        smaller = dict(CODEX, output_tokens=9)
        for other in (dict(row, usage=bigger), dict(row, sequence=1, usage=smaller),
                      dict(row, sequence=1, attempt="A-2"),
                      dict(row, sequence=1, observed_at="2026-02-10T08:59:59Z")):
            with self.assertRaises(ValueError):
                normalize([row, other])

    def test_derived_counts_cannot_fall(self):
        # Input stays at 100 while cached input grows, so uncached input would shrink.
        with self.assertRaises(ValueError):
            one(report("codex-exec", CODEX, state="partial"),
                report("codex-exec", dict(CODEX, cached_input_tokens=90), sequence=1))

    def test_old_cache_lifetimes_do_not_describe_new_writes(self):
        first = dict(input_tokens=0, cache_read_input_tokens=0, cache_creation_input_tokens=100,
                     cache_creation=dict(ephemeral_5m_input_tokens=80,
                                         ephemeral_1h_input_tokens=20))
        def finish(**usage):
            return one(report("claude-messages", first, state="partial"),
                       report("claude-messages", dict(usage, output_tokens=0), sequence=1))
        grown = finish(cache_creation_input_tokens=200)
        self.assertEqual((grown["tokens"]["cache_write"], grown["tokens"]["cache_write_1h"]),
                         (200, None))
        self.assertIsNone(grown["list_price_estimate"])
        for same in (finish(), finish(cache_creation_input_tokens=100)):
            self.assertEqual(same["tokens"]["cache_write_1h"], 20)
            # 80*5 + 20*8 = 560 millionths
            self.assertEqual(same["list_price_estimate"]["amount"], "0.00056")

    def test_short_cache_writes_cannot_fall(self):
        def writes(total, **split):
            return dict(input_tokens=0, cache_read_input_tokens=0, output_tokens=0,
                        cache_creation_input_tokens=total, cache_creation=split)
        with self.assertRaises(ValueError):  # five-minute writes would go from 80 to 10
            one(report("claude-messages", writes(100, ephemeral_5m_input_tokens=80,
                                                 ephemeral_1h_input_tokens=20), state="partial"),
                report("claude-messages", writes(110, ephemeral_1h_input_tokens=100), sequence=1))

    def test_separate_reports_from_one_attempt_both_count(self):
        records = normalize([report("codex-exec", CODEX), report("codex-exec", CODEX, report="r2")])
        self.assertEqual(summarize(records)[0]["tokens"]["output"]["known"], 20)

    def test_mixed_model_or_funding_is_unknown(self):
        row = report("grok-chat", dict(prompt_tokens=1, cost_in_usd_ticks=5))
        self.assertIsNone(one(row, dict(row, sequence=1, model="other"))["model"])
        mixed = one(row, dict(row, sequence=1, funding="allowance"))
        self.assertEqual((mixed["funding"], mixed["billed"]), (None, None))


class CacheTests(unittest.TestCase):
    def test_each_provider_reports_cache_differently(self):
        # 100 cached and 50 uncached input tokens, as each client would report them.
        for client, usage in {
            "claude-messages": dict(input_tokens=50, cache_read_input_tokens=100,
                                    cache_creation_input_tokens=0),
            "codex-exec": dict(input_tokens=150, cached_input_tokens=100),
            "grok-chat": dict(prompt_tokens=150, prompt_tokens_details=dict(cached_tokens=100)),
            "antigravity-cli": dict(input_tokens=50, cache_read_tokens=100, output_tokens=0,
                                    total_tokens=50),
            "gemini-api": dict(promptTokenCount=150, cachedContentTokenCount=100,
                               toolUsePromptTokenCount=0),
        }.items():
            with self.subTest(client):
                found = tokens(client, **usage)
                self.assertEqual((found["input"], found["uncached_input"], found["cached_input"]),
                                 (150, 50, 100))

    def test_missing_is_not_zero(self):
        for client in PROVIDER_MODELS:
            with self.subTest(client):
                record = one(report(client, {}))
                self.assertEqual(set(record["tokens"].values()), {None})
                self.assertIsNone(record["list_price_estimate"])
                self.assertIsNone(record["billed"])
        zero = one(report("codex-exec", dict.fromkeys(CODEX, 0)))
        self.assertEqual(zero["tokens"]["output"], 0)
        self.assertEqual(zero["list_price_estimate"]["amount"], "0")

    def test_grok_reasoning_uses_total(self):
        def output(total, reasoning=30):
            return tokens("grok-chat", prompt_tokens=100, completion_tokens=40, total_tokens=total,
                          completion_tokens_details=dict(reasoning_tokens=reasoning))["output"]
        self.assertEqual(output(170), 70)  # reasoning is separate
        self.assertEqual(output(140), 40)  # reasoning is included
        self.assertIsNone(output(150, None))  # something is unaccounted for
        with self.assertRaises(ValueError):
            output(150)
        self.assertIsNone(output(None))
        self.assertEqual(output(None, 0), 40)

    def test_gemini_omitted_parts(self):
        known = tokens("gemini-api", promptTokenCount=100, candidatesTokenCount=5,
                       totalTokenCount=105)
        self.assertEqual((known["input"], known["cached_input"], known["output"]), (100, None, 5))
        for total in (None, 120):
            found = tokens("gemini-api", promptTokenCount=100, candidatesTokenCount=5,
                           totalTokenCount=total)
            self.assertEqual((found["input"], found["output"]), (None, None))
        with self.assertRaises(ValueError):
            tokens("gemini-api", promptTokenCount=100, totalTokenCount=99)

    def test_impossible_counts(self):
        for client, usage in (
            ("codex-exec", dict(input_tokens=1, cached_input_tokens=2)),
            ("grok-chat", dict(prompt_tokens=1, prompt_tokens_details=dict(cached_tokens=2))),
            ("gemini-api", dict(promptTokenCount=1, cachedContentTokenCount=2)),
            ("antigravity-cli", dict(output_tokens=1, thinking_tokens=2)),
            ("claude-messages", dict(cache_creation_input_tokens=5, cache_creation=dict(
                ephemeral_5m_input_tokens=1, ephemeral_1h_input_tokens=1))),
            ("claude-messages", dict(cache_creation_input_tokens=0, cache_creation=dict(
                ephemeral_5m_input_tokens=5))),
            ("codex-exec", dict(input_tokens=1, cache_write_input_tokens=2)),
            ("codex-exec", dict(input_tokens=100, cached_input_tokens=90,
                                cache_write_input_tokens=20)),
            ("grok-chat", dict(prompt_tokens=100, completion_tokens=40, total_tokens=99)),
            ("grok-chat", dict(prompt_tokens_details=dict(cached_tokens=9), total_tokens=5)),
            ("antigravity-cli", dict(input_tokens=300, output_tokens=50, total_tokens=1)),
            ("gemini-api", dict(cachedContentTokenCount=10, candidatesTokenCount=5,
                                thoughtsTokenCount=0, totalTokenCount=5)),
            ("grok-chat", dict(prompt_tokens=100, completion_tokens=40, total_tokens=140,
                               completion_tokens_details=dict(reasoning_tokens=50))),
            ("gemini-api", dict(candidatesTokenCount=5, thoughtsTokenCount=0, totalTokenCount=1)),
        ):
            with self.subTest(client), self.assertRaises(ValueError):
                tokens(client, **usage)

    def test_codex_reads_and_writes_are_separate(self):
        record = one(report("codex-exec", dict(
            input_tokens=100, cached_input_tokens=40, cache_write_input_tokens=10,
            output_tokens=0)))
        self.assertEqual((record["tokens"]["uncached_input"], record["tokens"]["cache_write"]),
                         (60, 10))
        # 50*1 + 40*0.1 + 10*1.25 = 66.5 millionths
        self.assertEqual(record["list_price_estimate"]["amount"], "0.0000665")

    def test_unfamiliar_antigravity_total_is_unknown(self):
        usage = dict(input_tokens=300, cache_read_tokens=4000, output_tokens=50,
                     thinking_tokens=20)
        self.assertEqual(tokens("antigravity-cli", **usage, total_tokens=350)["input"], 4300)
        for total in (None, 370, 4350):
            self.assertEqual(set(tokens("antigravity-cli", **usage, total_tokens=total).values()),
                             {None})

    def test_unpriceable_cache_writes(self):
        claude, codex = (dict(load_prices(PRICES)[index]["rates"]) for index in (0, 1))
        base = dict(uncached_input=60, cached_input=40, cache_write=10, cache_write_1h=None,
                    output=0)
        def codex_cost(**changes):
            return estimate(dict(base, **changes), codex, NO_FIELD["codex-exec"])
        # 50*2 + 40*0.2 + 10*2.5 = 133 millionths
        self.assertEqual(str(codex_cost()), "0.000133")
        self.assertIsNone(codex_cost(cache_write=None))
        self.assertIsNone(codex_cost(cache_write_1h=1))  # no such rate
        self.assertIsNone(estimate(base, claude))  # lifetime split was not reported
        del claude["cache_write_1h"]
        self.assertIsNone(estimate(base, claude))  # a missing rate does not settle the split
        del codex["cache_write"]
        self.assertIsNone(codex_cost())
        self.assertIsNone(codex_cost(cache_write=None))

    def test_random_reports_keep_their_promises(self):
        def cost(client, usage):
            try:
                record = one(report(client, usage))
            except ValueError:
                return "rejected"
            found, price = record["tokens"], record["list_price_estimate"]
            for whole, *parts in (("input", "uncached_input", "cached_input"),
                                  ("uncached_input", "cache_write"),
                                  ("cache_write", "cache_write_1h")):
                counts = [found[name] for name in (whole, *parts)]
                if None not in counts:
                    self.assertGreaterEqual(counts[0], sum(counts[1:]))
            return price and price["amount"]

        def nest(flat):
            usage = {}
            for name, value in flat.items():
                parent, _, child = name.rpartition(".")
                (usage.setdefault(parent, {}) if parent else usage)[child] = value
            return usage

        source = random.Random(7)
        for client, (_, _, names) in CLIENTS.items():
            priced = 0
            for _ in range(4000):
                flat = {name: source.choice((0, 1, 2, 3, 5)) for name in names
                        if source.random() < 0.9}
                full = cost(client, nest(flat))
                priced += full not in (None, "rejected")
                if full is None:  # leaving a count out never makes a report priceable
                    for name in flat:
                        less = {key: value for key, value in flat.items() if key != name}
                        self.assertIn(cost(client, nest(less)), (None, "rejected"))
            self.assertGreater(priced, 0, client)

    def test_omitted_half_of_a_lifetime_split_is_derived(self):
        for split in (dict(ephemeral_5m_input_tokens=80), dict(ephemeral_1h_input_tokens=20)):
            found = tokens("claude-messages", cache_creation_input_tokens=100,
                           cache_creation=split)
            self.assertEqual(found["cache_write_1h"], 20)


class CostTests(unittest.TestCase):
    def price(self, **times):
        return one(report("codex-exec", CODEX, **times))["list_price_estimate"]

    def test_price_change_boundary(self):
        before = self.price(observed_at="2026-01-31T23:59:59Z")
        after = self.price(observed_at="2026-02-01T00:00:00Z")
        self.assertEqual((before["amount"], before["price_source"]),
                         ("0.000228", "invented-list-2026-01"))
        self.assertEqual((after["amount"], after["price_source"]),
                         ("0.000114", "invented-list-2026-02"))
        self.assertIsNone(self.price(observed_at="2025-12-31T23:59:59Z"))
        self.assertIsNone(self.price(model="codex-example-2"))

    def test_counter_across_a_price_change_is_not_priced(self):
        first = report("codex-exec", CODEX, observed_at="2026-01-31T23:59:59Z", state="partial")
        last = report("codex-exec", CODEX, observed_at="2026-02-01T00:00:00Z", sequence=1)
        self.assertIsNone(one(first, last)["list_price_estimate"])

    def test_only_api_ticks_are_billed(self):
        for funding, billed in (("api", "0.0000000005"), ("allowance", None), (None, None)):
            record = one(report("grok-chat", dict(cost_in_usd_ticks=5), funding=funding))
            self.assertEqual(record["billed"] and record["billed"]["amount"], billed)

    def test_a_bill_does_not_need_a_model(self):
        row = report("grok-chat", dict(cost_in_usd_ticks=90000000), model=None)
        for rows in ([row], [dict(row, model="a"), dict(row, sequence=1, model="b")]):
            record = one(*rows)
            self.assertEqual((record["model"], record["billed"]["amount"]), (None, "0.009"))

    def test_mixed_funding_still_limits_charges(self):
        rows = [report("codex-exec", CODEX, funding="allowance"),
                report("codex-exec", CODEX, funding="credits", sequence=1)]
        charge = dict(kind="charge", client="codex-exec", report="r1", amount="5",
                      unit="credits", source="invented-export")
        self.assertEqual(one(*rows, charge)["credits"]["amount"], "5")
        with self.assertRaises(ValueError):
            one(*rows, dict(charge, unit="USD"))

    def test_client_cost_estimate_is_not_billed(self):
        record = one(dict(report("claude-messages", dict(input_tokens=1, total_cost_usd=9)),
                          total_cost_usd=9))
        self.assertIsNone(record["billed"])

    def test_charges(self):
        usage = report("codex-exec", CODEX)
        charge = dict(kind="charge", client="codex-exec", report="r1", amount="0", unit="USD",
                      source="invented-export")
        self.assertEqual(one(charge, usage, charge)["billed"]["amount"], "0")
        self.assertIsNone(one(usage)["billed"])
        for rows in ([charge], [usage, charge, dict(charge, amount="1")],
                     [usage, dict(charge, unit="credits")],
                     [dict(usage, funding="allowance"), charge],
                     [dict(usage, funding="credits"), charge],
                     [usage, dict(charge, amount=0.1)], [usage, dict(charge, unit="usd")]):
            with self.assertRaises(ValueError):
                normalize(rows)

    def test_currencies_are_not_mixed(self):
        rows = []
        for name, unit in (("r1", "USD"), ("r2", "EUR"), ("r3", "USD")):
            rows += [report("codex-exec", CODEX, report=name),
                     dict(kind="charge", client="codex-exec", report=name, amount="1.10",
                          unit=unit, source="invented-export")]
        self.assertEqual(summarize(normalize(rows))[0]["billed"]["known"],
                         {"EUR": "1.1", "USD": "2.2"})

    def test_bad_prices(self):
        good = PRICES[0]
        for changes in (dict(currency="usd"), dict(per_million={}), dict(per_million={"typo": "1"}),
                        dict(per_million={"output": 1.5}), dict(source=None),
                        dict(effective_to=good["effective_from"])):
            with self.assertRaises(ValueError):
                load_prices([dict(good, **changes)])
        with self.assertRaises(ValueError):
            load_prices([good, dict(good, effective_from="2027-01-01T00:00:00Z")])


class PrivacyTests(unittest.TestCase):
    canary = "CANARY /example/private/path person@example.invalid"

    def test_unlisted_fields_are_dropped(self):
        for client in PROVIDER_MODELS:
            row = report(client, {"prompt": self.canary, "nested": {"text": self.canary}},
                         cwd=self.canary, transcript=[self.canary], account=self.canary)
            record = one(row)
            self.assertNotIn("CANARY", json.dumps([record, summarize([record])]))
            self.assertEqual(set(record), {
                "schema", "provider", "client", "model", "attempt", "report", "state",
                "observed_at", "funding", "tokens", "list_price_estimate", "billed", "credits"})
            self.assertEqual((record["schema"], set(record["tokens"])), (SCHEMA, set(TOKENS)))

    def test_bad_values_fail_without_being_repeated(self):
        good = report("codex-exec", CODEX)
        for name in ("kind", "client", "report", "sequence", "attempt", "model", "funding",
                     "state", "observed_at", "usage"):
            with self.subTest(name), self.assertRaises(ValueError) as caught:
                normalize([dict(good, **{name: self.canary})])
            self.assertNotIn("CANARY", str(caught.exception))
        for value in (self.canary, -1, 1.0, True, "5", [], 10**15 + 1):
            with self.assertRaises(ValueError) as caught:
                normalize([report("codex-exec", dict(input_tokens=value))])
            self.assertNotIn("CANARY", str(caught.exception))
        for row in (None, [], self.canary):
            with self.assertRaises(ValueError):
                normalize([row])

    def test_timestamps_are_strict(self):
        for value in ("2026-1-5T09:00:00Z", "2026-01-05T09:00:00", "2026-02-30T00:00:00Z", 5, None):
            with self.assertRaises(ValueError):
                normalize([report("codex-exec", CODEX, observed_at=value)])


if __name__ == "__main__":
    unittest.main()
