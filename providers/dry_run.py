"""Play three synthetic provider scenarios. No model, account or network is used."""
import argparse
import json
from pathlib import Path

from clients import fake_clients
from config import load_config
from contract import Budget, Request, strict_json
from review import BlindReview
from selection import eligible_routes, run, run_all

FIXTURES = Path(__file__).with_name("fixtures")
BUDGET = Budget(attempt_seconds=60, total_seconds=180, attempt_tokens=2000, total_tokens=6000)


def fixture(name):
    return strict_json((FIXTURES / name).read_text(encoding="utf-8"))


def available(config):
    """Synthetic observations: every route has capacity and overages are off."""
    return {name: {"state": "available", "overages_off": True} for name in config.routes}


def implement(number, text="Add a greeting."):
    return Request(
        id="implement-%s" % number,
        issue=str(number),
        policy="implement",
        instructions="Implement the issue in the workspace.",
        budget=BUDGET,
        untrusted=(("issue_text", text),),
        permission="workspace-write",
    )


def blind_review():
    row = fixture("change.json")
    return BlindReview(row["change"], row["prior"])


def show(result):
    print("%s: %s" % (result.request, result.state))
    for entry in result.log:
        details = ", ".join("%s=%s" % pair for pair in entry.items() if pair[0] != "event")
        print("  %s: %s" % (entry["event"], details))


def scenario_review(config, responses):
    """Gemini reviews a Codex change without seeing the earlier review."""
    review = blind_review()
    clients = fake_clients(config, {"gemini-plan": [responses["gemini_review"]]})
    result = run(config, review.request(BUDGET), available(config), clients)
    show(result)
    try:
        review.prior_conclusions()
    except PermissionError as error:
        print("  earlier review withheld: %s" % error)
    review.record(result)
    print("  recorded, then compared by location: " + json.dumps(review.compare()))


def scenario_unavailable(config, responses):
    """Gemini runs out. Its review pauses and authorized work on other issues continues."""
    clients = fake_clients(
        config,
        {
            "gemini-plan": [responses["gemini_quota_exhausted"]],
            "claude-plan": [responses["claude_done"], responses["claude_done"]],
        },
    )
    requests = [blind_review().request(BUDGET), implement("B"), implement("C")]
    for result in run_all(config, requests, available(config), clients):
        show(result)


def scenario_fallback(config, responses):
    """Claude's plan runs out. The operator allows Codex, but not API billing."""
    observations = available(config)
    clients = fake_clients(
        config,
        {
            "claude-plan": [responses["claude_quota_exhausted"]],
            "codex-plan": [responses["codex_done"]],
        },
    )
    request = implement("D")
    show(run(config, request, observations, clients))
    observations["claude-plan"] = {"state": "quota_exhausted"}
    print("  handoff for scheduling: " + json.dumps(eligible_routes(config, request, observations)))


SCENARIOS = {
    "review": scenario_review,
    "unavailable": scenario_unavailable,
    "fallback": scenario_fallback,
}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), help="default: all")
    parser.add_argument("--config", type=Path, default=FIXTURES / "operator.json")
    args = parser.parse_args(argv)
    config, responses = load_config(args.config), fixture("responses.json")
    for name, play in SCENARIOS.items():
        if args.scenario in (None, name):
            print("== %s (simulated): %s" % (name, play.__doc__))
            play(config, responses)


if __name__ == "__main__":
    main()
