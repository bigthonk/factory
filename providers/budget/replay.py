"""Replay invented budget decisions. No model, account, payment or network is used."""
import json
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from providers.budget.guard import budgeted
from providers.budget.ledger import Ledger, Proposal

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # selection.py uses top-level imports
from clients import fake_clients  # noqa: E402
from config import parse_config  # noqa: E402
from dry_run import available, fixture, implement  # noqa: E402
from selection import run  # noqa: E402

POLICY = Path(__file__).with_name("fixtures") / "policy.json"
API_DONE = json.dumps({"status": "ok", "model": "claude-example", "output": "Synthetic change.",
                       "usage": {"total_tokens": 580}, "cost_cents": 30})


def policy(**changes):
    return json.dumps(dict(json.loads(POLICY.read_text(encoding="utf-8")), **changes))


def ledger(root, now="2026-01-31T23:00:00Z", **changes):
    result = Ledger(Path(root) / "budget.sqlite")
    result.configure(policy(**changes))
    result.advance(now)
    return result


def api(key, funding="cash", maximum=50, run="run-1", lasts=60):
    return Proposal(key, run, "claude-api", "metered_api", funding, maximum, lasts)


def spend(book, proposal, amount):
    """Run one attempt whose bill agrees with its final statement."""
    if not (book.reserve(proposal) and book.start(proposal.key)):
        raise ValueError("refused")
    book.finish(proposal.key)
    book.charge("bill-" + proposal.key, proposal.key, proposal.funding, amount)
    return book.settle(proposal.key, {proposal.funding: amount})


def show(name, value):
    print("  %s: %s" % (name, getattr(value, "reason", value)))


def disabled(root):
    """Paid routes are off unless the policy turns them on."""
    text = json.loads(policy())
    del text["allow_paid_routes"]
    book = ledger(root)
    book.configure(json.dumps(text))
    show("cash", book.reserve(api("a")))
    show("credit", book.reserve(api("a", "launch-credit")))


def zero(root):
    """Paid routes are on, but the cash limits are left at zero."""
    show("cash", ledger(root, limits={}).reserve(api("a")))


def credit(root):
    """An 80-cent credit covers one 50-cent hold. The next request does not become cash."""
    book = ledger(root)
    show("first", book.reserve(api("a", "launch-credit")))
    show("second", book.reserve(api("b", "launch-credit")))
    show("cash committed", book.summary()["cash"]["committed"])
    book.cancel("a")
    book.advance("2026-02-15T00:00:00Z")
    show("after expiry", book.reserve(api("c", "launch-credit")))


def rollover(root):
    """Settled January cash frees February. An uncertain January run does not."""
    book = ledger(root)
    show("a settles at 45 of 50", spend(book, api("a"), 45))
    book.reserve(api("b", run="run-2"))
    book.start("b")
    show("b starts, January", book.summary()["cash"])
    show("c", book.reserve(api("c", run="run-3")))
    book.advance("2026-02-01T00:00:00Z")
    show("b never reported back", "%(state)s, holding %(committed)s" % book.attempt("b"))
    show("February", book.summary()["cash"])
    show("c", book.reserve(api("c", run="run-3")))
    show("d", book.reserve(api("d", run="run-4")))


def partial(root):
    """A partial charge keeps the whole hold until a final statement matches."""
    book = ledger(root)
    book.reserve(api("a"))
    book.start("a")
    book.charge("bill-1", "a", "cash", 20)
    book.charge("bill-1", "a", "cash", 20)
    show("finished", book.finish("a", reported_cents=35))
    show("statement of 35, bills of 20", book.settle("a", {"cash": 35}))
    show("still held", book.attempt("a")["committed"])
    book.charge("bill-2", "a", "cash", 15)
    show("statement of 35, bills of 35", book.settle("a", {"cash": 35}))
    show("charged", book.attempt("a")["committed"])


def fallback(root):
    """Claude's plan runs out and #10 may fall back to its API. Cash still needs its own choice."""
    row = fixture("operator.json")
    row["allow_metered_api"] = True
    config = parse_config(row)
    request = implement("E")
    request = replace(request, budget=replace(request.budget, spend_cents=50))
    for label, funding in (("plan only", {}), ("cash chosen", {"claude-api": ("cash", 50)})):
        with TemporaryDirectory(dir=root) as folder:
            book = ledger(folder)
            scripted = {"claude-plan": [fixture("responses.json")["claude_quota_exhausted"]],
                        "claude-api": [{"exit_code": 0, "seconds": 40, "stdout": API_DONE}]}
            clients = fake_clients(config, scripted)
            guarded = budgeted(config, clients, book, "run-E", dict(funding, **{"claude-plan": ("claude-window", 1)}))
            result = run(config, request, available(config), guarded)
            show(label, result.state + (", " + result.outcome.output["budget"] if result.state == "paused" else ""))
            show("  API calls", len(clients["claude-api"].invocations))
            show("  cash committed", book.summary()["cash"]["committed"])


SCENARIOS = (disabled, zero, credit, rollover, partial, fallback)


def main():
    for play in SCENARIOS:
        print("== %s (simulated): %s" % (play.__name__, play.__doc__))
        with TemporaryDirectory() as root:
            play(root)


if __name__ == "__main__":
    main()
