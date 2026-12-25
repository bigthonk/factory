# Provider selection and fallback

A dry run of how Factory chooses between Claude, Codex, Grok and Gemini, and of what it does when a provider is unavailable. All clients, models, responses and quotas here are synthetic. Nothing starts a process, opens a connection or needs an account.

From the repository root, with Python 3.9 or newer, run

```sh
python3 providers/dry_run.py
python3 -m unittest discover -s providers
```

`--scenario review`, `--scenario unavailable` and `--scenario fallback` play one scenario. The last one prints

```text
== fallback (simulated): Claude's plan runs out. The operator allows Codex, but not API billing.
implement-D: succeeded
  selected: route=claude-plan, reason=operator_primary
  attempted: route=claude-plan, attempt=1, status=quota_exhausted
  passed_over: route=claude-api, reason=metered_not_authorized
  switched: source=claude-plan, route=codex-plan, reason=quota_exhausted
  attempted: route=codex-plan, attempt=2, status=succeeded
  handoff for scheduling: {"schema": "factory.provider-eligibility/0", "request": "implement-D", "eligible": [{"route": "codex-plan", "provider": "codex", "model": "codex-example", "access": "subscription", "reasons": ["operator_alternative", "quota_exhausted"]}], "pause_reasons": []}
```

## Selection rules

The operator file ([sample](fixtures/operator.json)) defines routes and policies. A route is one provider, model, access type and maximum permission. A policy names a primary route, ordered alternatives and the causes that allow moving to them.

1. The primary runs if it is eligible. If settings, permissions or capabilities rule it out, the request pauses.
2. A request moves on only when the primary fails or is unavailable for a cause listed in `fallback_on`. The same test applies to each alternative. With no list or no alternatives, it pauses.
3. An alternative ruled out in the same way is passed over. The log records that, and every switch, with a reason code.
4. These outcomes always pause and cannot be listed as causes: `approval_required`, `model_mismatch`, `unexpected_billing` and `budget_exceeded`. Cancellation ends the request.

| `fallback_on` cause | Meaning |
| --- | --- |
| `auth_required` | The client is not signed in |
| `quota_exhausted` | The allowance is known to be used up |
| `quota_unavailable` | No allowance is offered, or none could be observed |
| `timeout` | The attempt reached its time limit and any late answer was discarded, including a charge it reported |
| `malformed` | The response did not match the client format or the requested output |
| `failed` | Any other client error |

Load the operator file from a location that issue authors and agents cannot change, never from the branch being worked on. Unknown settings, duplicate keys and unknown routes are errors.

## Requests and outcomes

A `Request` ([contract.py](contract.py)) carries trusted instructions, untrusted text, a permission, an output shape and a budget. The capabilities a client needs follow from the permission and output. Issue text and diffs are passed as one quoted JSON value and are never read during selection. Client error messages are, so a client that repeats issue text as its final error could trigger a switch, but only to an alternative the operator listed. Quoting protects routing and permissions. It does not stop a model from being misled by what it reads.

A budget covers all attempts together. An attempt starts only when its full share of time and tokens is left, and unknown usage is charged at the full share or at the parts that were reported, if those are higher. Token use is known only afterwards, so an attempt can overrun its share. That pauses the request with `budget_exceeded`, whether the attempt succeeded or failed. A request that has too little left to start its next attempt pauses with `budget_exhausted`. Each call to `run` starts with a full budget, so a caller that reruns a paused request must pass what remains.

Every client returns the same `Outcome`. Unknown usage, cost or model is `null`, never zero. `cancel_at` simulates a cancellation at a given second. A live adapter would have to stop the client process.

## Subscription and metered access

These are separate routes, even for one provider. A metered route needs `allow_metered_api` in the operator file, a `reserve_cents` amount on the route and enough `spend_cents` in the request. All default to off or zero.

Paid overages are not supported, and `allow_paid_overages: true` is an error. A provider account can have its own overage setting, so a subscription route also needs an observation that says `overages_off: true`. Without one it is not eligible. For Antigravity CLI, that means evidence that its [AI credits setting](https://antigravity.google/docs/cli/credits/) is off.

## Gemini through Antigravity CLI

The fake Gemini subscription client builds the command and reads the envelope described in the [headless mode guide](https://antigravity.google/docs/cli/headless/). The command is never run. Three details of that guide shape the adapter:

- A tool that needed approval is denied while the run still reports `SUCCESS` and exits 0. Only stderr mentions it, and progress messages go there too. The adapter treats any stderr text on a run that exits 0 as `approval_required`. A live adapter will need to recognize harmless progress text, or successful runs that print it will pause too. A recognized denial notice pauses the request even if the run failed or timed out, unless it was cancelled.
- Headless runs use `auto` mode where it is available, which approves workspace edits. The adapter always sets `--mode`, using `plan` for read-only work. It never adds `--dangerously-skip-permissions`.
- The JSON envelope does not name the model, so `reported_model` stays `null`.

The guide does not list error texts for quota or timeouts, or the wording of approval notices. Those strings in [clients.py](clients.py) and [responses.json](fixtures/responses.json) are invented. Check them against real output before building a live adapter. The adapter takes a failure's reason from the envelope's `error`, or from the last stderr line when there is none. Also confirm there that `plan` mode blocks writes, since allow rules in the user's settings take precedence over it. A read-only checkout is a stronger guarantee. The prompt is one command argument here, and operating systems limit that size (128 KiB is typical on Linux), so large diffs need another way in.

The Claude, Codex, Grok and metered Gemini clients share an invented envelope. Their capabilities are invented too and say nothing about the real products.

## Blind review

[review.py](review.py) gives a reviewer the criteria, revision and diff with read-only permission. The author's provider is excluded, including as a fallback. Earlier conclusions raise an error until the independent findings are recorded, and the reviewer's prompt does not mention them. A change that quotes an earlier claim word for word is rejected. A paraphrase would not be caught. An empty findings list is evidence, not permission to land the change.

In the `unavailable` scenario Gemini runs out, its review pauses and implementation work on other issues continues.

## Proposed interface for quota scheduling (#14)

`eligible_routes(config, request, observations)` returns the `handoff` line shown above. `eligible` holds the route that policy permits now, with reasons, or is empty with `pause_reasons`. Alternatives that are not yet authorized, prompts, budgets and quota readings are left out, so a scheduler cannot turn them into a switch. It should ask again after a new observation.

Observations are an input: `{"state": "available", "overages_off": true}` per route, where `state` is `available`, `auth_required`, `quota_exhausted`, `quota_unavailable` or `unexpected_billing`. The last rules the route out until someone has looked at the charge. A missing route counts as `quota_unavailable`. Nothing here assumes a refill after a timer. No shared file changes are proposed.
