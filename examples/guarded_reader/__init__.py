"""Guard both deliveries to the existing disposable before-action receiver."""
import json
import time
import uuid
from dataclasses import asdict, replace

from integrations.exograph import reader_authority
from integrations.exograph.client.smoke import check
from integrations.exograph.worker_read import recheck
from workers.assignment_evidence.demo import assignment
from workers.memory import Limits, Supervisor

from .observation import observe, receiver


# #213 reads plain records. #203 validates stamped observations and corrections.
# Require agreement with a separately provisioned plain index in the same vault.
INDEX = replace(recheck.QUERY, repository="sample/pool-index")


def lookup(original, evidence, config, secret, supervisor, *, endpoint, policy, audit):
    """Keep all data in the parent until the final authority check."""
    def broker(reference):
        # Both readers copy and clear this same pinned disposable identity.
        return secret if reference == config.secret_ref else None

    def gate():
        additions = []
        outcome = reader_authority.preflight(
            INDEX, config, expected_endpoint=endpoint, policy_path=policy, audit=audit,
            broker=broker, catalog=recheck.CATALOG, handoff=additions.extend)
        return outcome, tuple(additions)

    if not config.allow_loopback_fixture or config.vault != recheck.VAULT or config.identity != recheck.READER:
        return recheck.Selection("withheld", "policy_mismatch")
    outcome, approved = gate()
    if outcome == "no_hits":
        return recheck.Selection("no_hits", "no_hits")
    if outcome != "handed_off":
        return recheck.Selection("withheld", outcome)

    result = recheck.lookup(original, evidence, config, broker, supervisor)
    if result.state != "ready":
        return recheck.Selection("withheld", result.reason)

    # A separate session did the stamped reads. Check again before release.
    outcome, current = gate()
    if outcome != "handed_off":
        reason = "index_changed" if outcome == "no_hits" else outcome
        return recheck.Selection("withheld", reason)
    brief = dict(result.request.untrusted)["memory_brief"]
    if (current != approved or current != (("memory_brief", brief),)
            or evidence.review.expires_at <= time.time()):
        return recheck.Selection("withheld", "inconsistent")
    return result


def trial(config, secret, evidence, after_delivery, *, behavior=None, **authority):
    """Run one receiver even if the initial assignment has to omit memory."""
    attempt = "guarded" if behavior is None else uuid.uuid4().hex
    original = assignment(attempt, 9, "abstain")
    supervisor = Supervisor(Limits(preflight_seconds=3, preflight_tries=1))

    def fresh():
        return lookup(original, evidence, config, secret, supervisor, **authority)

    def answer(selection):
        return recheck.expected(evidence.review) if selection.request else recheck.ABSTAIN

    initial = fresh()
    with receiver(behavior) as (child, target):
        receipt = recheck.send(child, asdict(initial.request or original))
        assigned = json.loads(child.stdout.readline(8192))
        check(assigned == dict(receipt=receipt, assigned=answer(initial)))
        evidence = after_delivery() or evidence
        recheck.send(child, "built")
        request = json.loads(child.stdout.readline(8192))
        check(request == dict(recheck=receipt, unchecked=assigned["assigned"]))

        final = fresh()
        reply = dict(recheck=receipt, state=final.state, reason=final.reason)
        if target is not None:
            # Even an unchanged brief must produce a fresh, unpredictable receipt.
            reply["challenge"] = uuid.uuid4().hex
        if final.request:
            fields = dict(final.request.untrusted)
            reply.update(memory_brief=fields["memory_brief"], memory_review=fields["memory_review"])
        digest = recheck.send(child, reply)
        result = json.loads(child.stdout.readline(8192))
        check(child.wait(timeout=5) == 0)
        matches = result == dict(receipt=digest, answer=answer(final), units=72)
        observation = {}
        if target is None:
            check(matches)
        else:
            observation = observe(target, receipt, digest, evidence.review, final.state, matches)
            check(result["answer"]["pool"] in ("compact", "large", "abstain")
                  and result["units"] == 72)
    return dict(initial=initial.state, initial_reason=initial.reason,
                assigned=assigned["assigned"]["pool"], unchecked=request["unchecked"]["pool"],
                final=final.state, final_reason=final.reason,
                pool=result["answer"]["pool"], units=result["units"], **observation)
