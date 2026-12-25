# Factory

Factory is an open-source project for coordinating coding agents across issues, worktrees and reviews. Its first question is simple. When we add another worker, do we deliver more correct changes, or just create a longer review queue?

**Early stage.** This repository starts with a runnable offline example, a [design](docs/architecture.md) and a [public work queue](https://github.com/bigthonk/factory/issues). The scheduler, provider integrations and dashboard are planned. There is no live worker service in this checkout.

## Try a review handoff

With Python 3.9 or newer, run

```sh
python3 examples/replay/replay.py
python3 -m unittest discover -s examples/replay
```

Two fictional issues get workers. Tests pass for both. One change lands in six minutes. The other reaches its review limit and waits for an independent decision. Inspect the [events](examples/replay/events.jsonl) and change the review limit with `--limit 6` to see how the pending state changes. Nothing connects to GitHub, starts a model or changes a ticket.

## Where this is going

- Pick independent issues and assign each a worker with its own workspace and budget.
- Require evidence for review findings and hand unresolved cases to an independent reviewer.
- Track time, cost, rework and defects against the original issue across retries and agents.
- Compare handoffs with and without [Exograph](https://github.com/bigthonk/exograph), an optional shared memory for decisions and evidence.

Factory owns the workflow. Each operator owns their deployment and decides which actions require approval. The first integration will observe decisions in parallel with an existing workflow before it controls any work.

[Contributing](CONTRIBUTING.md) · [Apache 2.0](LICENSE)
