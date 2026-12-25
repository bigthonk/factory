import copy
import json
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from fairness import simulate
from plan import SAMPLE, plan

HERE = Path(__file__).parent


def task(issue, priority=1, requires=(), reads=(), writes=None, estimate=1, waited=0):
    return {"issue": issue, "priority": priority, "requires": list(requires),
            "reads": list(reads), "writes": [issue] if writes is None else list(writes),
            "estimate": estimate, "waited": waited}


def claim(issue, reads=(), writes=None):
    return {"issue": issue, "reads": list(reads), "writes": [issue] if writes is None else list(writes)}


def snapshot(*tasks, capacity=10, budget=None, completed=(), claims=(), **extra):
    return dict({"capacity": capacity, "budget_remaining": budget, "completed": list(completed),
                 "claims": list(claims), "tasks": list(tasks)}, **extra)


def assigned(result):
    return [row["issue"] for row in result["assigned"]]


def codes(result):
    return {row["issue"]: [r["code"] for r in row["reasons"]] for row in result["deferred"]}


class PlanTests(unittest.TestCase):
    def test_sample_proceeds_past_blocked_priority(self):
        result = plan(json.loads(SAMPLE.read_text(encoding="utf-8")))
        self.assertEqual(assigned(result), ["search", "icons", "changelog"])
        self.assertEqual(codes(result), {
            "checkout": ["waiting_on_prerequisite"],
            "load-test": ["over_budget"],
            "refunds": ["conflicts_with_claim"],
            "api-guide": ["conflicts_with_claim", "conflicts_with_assignment"],
            "export": ["cycle"],
            "import": ["cycle"],
            "mobile": ["missing_prerequisite"],
            "web-theme": ["conflicts_with_assignment"],
            "typos": ["no_capacity"],
        })
        self.assertEqual((result["slots_left"], result["budget_left"]), (0, 10))
        self.assertTrue(result["dry_run"])

    def test_cycles(self):
        result = plan(snapshot(task("a", requires=["b"]), task("b", requires=["c"]),
                               task("c", requires=["a"]), task("self", requires=["self"]),
                               task("downstream", requires=["a"]), task("free")))
        self.assertEqual(assigned(result), ["free"])
        self.assertEqual(codes(result), {"a": ["cycle"], "b": ["cycle"], "c": ["cycle"],
                                         "self": ["cycle"], "downstream": ["waiting_on_prerequisite"]})
        cycle = result["deferred"][0]["reasons"][0]
        self.assertEqual(cycle["issues"], ["a", "b", "c"])
        self.assertIn("a -> b -> c -> a", cycle["message"])

    def test_running_task_is_not_part_of_a_deadlock(self):
        result = plan(snapshot(task("a", requires=["b"]), task("b", requires=["a"]),
                               claims=[claim("b")]))
        self.assertEqual(codes(result), {"a": ["waiting_on_prerequisite"], "b": ["already_claimed"]})

    def test_prerequisites(self):
        result = plan(snapshot(task("ok", requires=["done"]),
                               task("stuck", requires=["done", "gone", "ok", "held"]),
                               completed=["done"], claims=[claim("held")]))
        self.assertEqual(assigned(result), ["ok"])
        self.assertEqual([(r["code"], r["issues"]) for r in result["deferred"][0]["reasons"]],
                         [("missing_prerequisite", ["gone"]), ("waiting_on_prerequisite", ["held"]),
                          ("waiting_on_prerequisite", ["ok"])])

    def test_scope_collisions(self):
        cases = [
            # first writes, first reads, second writes, second reads, collide
            (["src/a"], [], ["src/b"], [], False),
            (["src/a"], [], ["src/a"], [], True),
            (["src"], [], ["src/a/b.py"], [], True),
            (["src/a/b.py"], [], ["src/"], [], True),
            (["src/a"], [], ["src/ab"], [], False),
            (["src/a"], [], [], ["src"], True),
            ([], ["src"], ["src/a"], [], True),
            ([], ["src"], [], ["src"], False),
            (["."], [], ["any/where"], [], True),
            (["./src//a/"], [], ["src/a"], [], True),
            ([], ["."], ["any"], [], True),
            (["1:notes"], [], ["1:notes/a"], [], True),
        ]
        for writes, reads, other_writes, other_reads, collide in cases:
            with self.subTest(writes=writes, reads=reads, other=(other_writes, other_reads)):
                first = task("a", writes=writes, reads=reads)
                second = task("b", writes=other_writes, reads=other_reads)
                self.assertEqual(assigned(plan(snapshot(first, second))), ["a"] if collide else ["a", "b"])
                held = plan(snapshot(second, claims=[claim("a", reads, writes)]))
                self.assertEqual(codes(held), {"b": ["conflicts_with_claim"]} if collide else {})

    def test_claim_scopes_replace_queued_scopes(self):
        result = plan(snapshot(task("a", writes=["src"]), task("b", writes=["src/file.py"]),
                               task("c", writes=["docs/x"]), claims=[claim("a", writes=["docs"])]))
        self.assertEqual(assigned(result), ["b"])
        self.assertEqual(codes(result), {"a": ["already_claimed"], "c": ["conflicts_with_claim"]})

    def test_capacity_counts_active_claims(self):
        tasks = [task(name) for name in "abc"]
        result = plan(snapshot(*tasks, capacity=3, claims=[claim("x")]))
        self.assertEqual(assigned(result), ["a", "b"])
        self.assertEqual(codes(result), {"c": ["no_capacity"]})
        for capacity in (0, 1, 2):
            result = plan(snapshot(*tasks, capacity=capacity, claims=[claim("x"), claim("y")]))
            self.assertEqual((assigned(result), result["slots_left"]), ([], 0))

    def test_budget(self):
        tasks = [task("a", estimate=6), task("b", estimate=5), task("c", estimate=4),
                 task("d", estimate=None)]
        result = plan(snapshot(*tasks, budget=10))
        self.assertEqual(assigned(result), ["a", "c"])
        self.assertEqual(codes(result), {"b": ["over_budget"], "d": ["unknown_estimate"]})
        self.assertEqual(result["budget_left"], 0)
        self.assertEqual(assigned(plan(snapshot(*tasks))), ["a", "b", "c", "d"])

    def test_waiting_raises_priority_only_for_ready_tasks(self):
        result = plan(snapshot(task("new", 0), task("old", 2, waited=8), capacity=1))
        self.assertEqual(assigned(result), ["old"])
        result = plan(snapshot(task("new", 0), task("old", 2, waited=7), capacity=1))
        self.assertEqual(assigned(result), ["new"])
        self.assertEqual(result["deferred"][0]["next_waited"], 8)
        result = plan(snapshot(task("blocked", requires=["gone"], waited=3)))
        self.assertEqual(result["deferred"][0]["next_waited"], 3)

    def test_long_waiting_task_holds_its_paths(self):
        def run(waited, budget=None):
            return plan(snapshot(task("broad", 0, writes=["src"], estimate=9, waited=waited),
                                 task("small", 1, writes=["src/b"]), task("other", 1),
                                 claims=[claim("x", writes=["src/a"])], budget=budget))
        self.assertEqual(assigned(run(3)), ["other", "small"])
        self.assertEqual(assigned(run(4)), ["other"])
        self.assertEqual(codes(run(4))["small"], ["held_for_waiting_task"])
        self.assertEqual(assigned(run(4, budget=5)), ["other", "small"])

    def test_successive_passes_do_not_starve_broad_work(self):
        def started(patience):
            return [number for number, (issues, _) in enumerate(simulate(patience, 60), 1)
                    if "restructure" in issues]
        self.assertEqual(started(4), [10])
        self.assertEqual(started(1000), [])

    def test_fairness_needs_fixed_scopes(self):
        # The paired example in the README. Returns the starting passes and B's reasons per pass.
        def run(moving):
            queue = {"A": task("A", 0, writes=["shared", "x"], waited=5),
                     "B": task("B", 0, writes=["shared"], waited=4)}
            claims, started, reasons = [claim("old", writes=["x"])], {}, []
            for number in range(1, 101):
                claimed, free = ("x", "y") if number % 2 else ("y", "x")
                if moving:
                    self.assertEqual([c["writes"] for c in claims], [[claimed]])
                    queue["A"]["writes"] = ["shared", claimed]
                job = f"job-{number:03}"
                queue[job] = task(job, 0, writes=[free])
                result = plan(snapshot(*queue.values(), capacity=3, claims=claims))
                for row in result["deferred"]:
                    queue[row["issue"]]["waited"] = row["next_waited"]
                reasons.append(codes(result).get("B"))
                claims = [claim(i, writes=queue.pop(i)["writes"]) for i in assigned(result)]
                started.update((c["issue"], number) for c in claims)
            return started, reasons

        started, reasons = run(moving=True)
        self.assertFalse({"A", "B"} & set(started))
        self.assertEqual(reasons, [["held_for_waiting_task"]] * 100)
        started, _ = run(moving=False)
        self.assertEqual((started["A"], started["B"]), (2, 4))

    def test_random_plans(self):
        rng = random.Random(3)
        paths = [".", "a", "a/b", "a/bc", "b", "b/c/d", "c", "d", "e/f", "e/g"]

        def clash(x, y):
            def under(p, q):
                return q == "." or p == q or p.startswith(q + "/")
            return any(under(p, q) or under(q, p)
                       for mine, theirs in (("writes", "writes"), ("writes", "reads"), ("reads", "writes"))
                       for p in x[mine] for q in y[theirs])

        for _ in range(400):
            def pick():
                return rng.sample(paths[rng.random() < 0.9:], rng.randint(0, 2))
            tasks = [task(f"t{n}", rng.randint(0, 3),
                          [f"t{rng.randint(0, 12)}"] if rng.random() < 0.2 else [],
                          pick(), pick(), rng.choice([0, 1, 2, 5, None]), rng.randint(0, 9))
                     for n in range(rng.randint(0, 10))]
            source = snapshot(*tasks, capacity=rng.randint(0, 6), budget=rng.choice([None, 0, 4, 9]),
                              claims=[claim(f"c{n}", pick(), pick()) for n in range(rng.randint(0, 2))])
            before = copy.deepcopy(source)
            result = plan(source)
            self.assertEqual(source, before)
            shuffled = copy.deepcopy(source)
            for key in ("tasks", "claims"):
                rng.shuffle(shuffled[key])
            self.assertEqual(json.dumps(plan(shuffled)), json.dumps(result))

            rows = {t["issue"]: t for t in tasks}
            chosen, waiting = assigned(result), codes(result)
            self.assertEqual(sorted(chosen + list(waiting)), sorted(rows))
            self.assertTrue(all(waiting.values()))
            active = source["claims"] + [rows[i] for i in chosen]
            for n, issue in enumerate(chosen):
                others = source["claims"] + [rows[i] for i in chosen[:n]]
                self.assertFalse(any(clash(rows[issue], other) for other in others))
                self.assertEqual(rows[issue]["requires"], [])
            self.assertLessEqual(len(chosen), max(0, source["capacity"] - len(source["claims"])))
            left = source["budget_remaining"]
            if left is not None:
                left -= sum(rows[i]["estimate"] for i in chosen)
                self.assertGreaterEqual(left, 0)
            self.assertEqual(result["budget_left"], left)
            # Nothing else could start, except work held for a long-waiting task.
            for issue, why in waiting.items():
                row = rows[issue]
                if row["requires"] or "held_for_waiting_task" in why:
                    continue
                self.assertTrue(any(clash(row, other) for other in active)
                                or len(active) >= source["capacity"]
                                or left is not None and (row["estimate"] is None or row["estimate"] > left))

    def test_invalid_input(self):
        good = task("a")
        bad = [
            [], snapshot(good, good), snapshot(good, completed=["a"]),
            snapshot(task("b", requires=["a"]), completed=["a"], claims=[claim("a")]), snapshot(good, capacity=-1),
            snapshot(good, capacity=True), snapshot(good, budget=1.5), snapshot(good, patience=0),
            snapshot(good, typo=1), snapshot(claims=[claim("x"), claim("x")]),
            snapshot(dict(good, priority=-1)), snapshot(dict(good, estimate="1")),
            snapshot(dict(good, waited=-1)), snapshot(dict(good, issue="")),
            snapshot(dict(good, requires="b")), snapshot(dict(good, waitd=3)),
            snapshot({k: v for k, v in good.items() if k != "reads"}),
        ] + [snapshot(dict(good, writes=[path]))
             for path in ("/etc", "C:/repo/src", "c:src", "./C:/repo/src", "././/c:src", "a\0b", "../x",
                          "a/../b", "a\\b", "src/*.py", "src/[ab].py", "src/{a,b}.py", "", " a", 3)]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                plan(value)


class CommandTests(unittest.TestCase):
    def test_launches_nothing(self):
        # The hook sees sockets, processes and file writes from imports through output.
        script = """
import os, runpy, sys
sys.dont_write_bytecode = True
def guard(event, args):
    forbidden = ("socket.", "subprocess.", "os.exec", "os.fork", "os.posix_spawn", "os.spawn",
                 "os.system", "os.startfile", "os.remove", "os.rename", "os.mkdir")
    writes = event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
    if event.startswith(forbidden) or writes:
        raise RuntimeError("side effect: " + event)
sys.addaudithook(guard)
sys.argv = [sys.argv[1]]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        done = subprocess.run([sys.executable, "-c", script, str(HERE / "plan.py")], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(json.loads(done.stdout)["dry_run"])

    def test_fairness_arguments(self):
        for option in ("--patience=0", "--passes=-1", "--passes=x"):
            done = subprocess.run([sys.executable, "-B", str(HERE / "fairness.py"), option],
                                  capture_output=True, text=True)
            with self.subTest(option=option):
                self.assertEqual((done.returncode, done.stdout), (2, ""))
                self.assertNotIn("Traceback", done.stderr)

    def test_bad_file_fails_without_a_plan(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "bad.json")
            limits = '"capacity": 1, "completed": [], "claims": [], "budget_remaining": 0'
            for text, error in (
                ('{"capacity": 1}', "missing fields"),
                ("{%s, \"budget_remaining\": null, \"tasks\": []}" % limits, "repeated key"),
                ('{%s, "tasks": [{"writes": ["a"], "writes": []}]}' % limits, "repeated key"),
                ("[" * 100000 + "]" * 100000, "error"),
            ):
                path.write_text(text, encoding="utf-8")
                done = subprocess.run([sys.executable, "-B", str(HERE / "plan.py"), str(path)],
                                      capture_output=True, text=True)
                with self.subTest(text=text[:80]):
                    self.assertEqual((done.returncode, done.stdout), (2, ""))
                    self.assertIn(error, done.stderr)


if __name__ == "__main__":
    unittest.main()
