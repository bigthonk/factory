"""Preview and save a correction, but only in the vault that it was made for.

`preview` and `commit` take the options of `worker_write` and print the same JSON. A
correction says that its evidence is shared with the readers of one vault, so its task names
that `destination`. `worker_write` refuses such a task, which leaves this as the only way to
save it. Approve the preview with `worker_write decide`.
"""
import argparse
import json
import sys
from dataclasses import asdict

from integrations.exograph import worker_write
from integrations.exograph.client.hosted import HostedClient
from integrations.exograph.worker_write import Outcome
from integrations.exograph.worker_write.__main__ import SETTLED, read
from integrations.exograph.worker_write.record import handoff_key
from integrations.exograph.worker_write.settings import SettingsError, load_settings
from integrations.exograph.worker_write.task import COMMIT, load_task


def destination(settings, actor):
    """Where `worker_write` saves for this identity, or None if it is not configured."""
    worker = settings.workers.get(actor)
    return worker and dict(server=settings.client.endpoint, vault=worker.vault)


def unbound(data):
    """The destination of a correction, and its task as `worker_write` knows it."""
    if type(data) is not dict or type(data.get("destination")) is not dict:
        raise ValueError("invalid task")
    return data["destination"], load_task(
        {name: value for name, value in data.items() if name != "destination"})


class Writer:
    """The writer of `worker_write` for the tasks of `corrections.correct`."""

    def __init__(self, settings, current_revision, connect=HostedClient):
        self.settings = settings
        self._writer = worker_write.Writer(settings, current_revision, connect)

    def preview(self, data, result, **options) -> Outcome:
        return self._run(self._writer.preview, data, result, options)

    def commit(self, data, result, **options) -> Outcome:
        return self._run(self._writer.commit, data, result, options)

    def _run(self, call, data, result, options):
        if not self.settings.enabled:
            return Outcome("disabled")
        target, task = unbound(data)
        # The same settings object decides where the call below writes.
        if target != destination(self.settings, task.attempt.actor):
            return Outcome("rejected", ("wrong_target",), handoff_key(asdict(task.attempt)))
        return call(task, result, **options)


def run(options):
    settings = load_settings(options.settings)
    if not settings.enabled:
        return dict(status="disabled")
    if not COMMIT.fullmatch(options.current_revision):
        raise ValueError("the current revision is not a full commit ID")
    writer = Writer(settings, lambda: options.current_revision)
    data, result = read(options.task, "task"), read(options.result, "result")
    if options.command == "commit":
        return writer.commit(data, result).summary()
    outcome = writer.preview(data, result)
    return dict(outcome.summary(), related=outcome.related, preview=outcome.preview)


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="save", description=__doc__.partition("\n")[0])
    parser.add_argument("command", choices=("preview", "commit"))
    parser.add_argument("--settings", required=True, help="the operator's settings file")
    parser.add_argument("--task", required=True, help="the task of the correction")
    parser.add_argument("--result", required=True, help="the result of the correction")
    parser.add_argument("--current-revision", required=True, metavar="COMMIT",
                        help="the commit that a fresh reconciliation names")
    options = parser.parse_args(arguments)
    try:
        answer = run(options)
    except SettingsError as error:
        answer = dict(status="unusable", reasons=["settings: %s" % error])
    except (OSError, ValueError) as error:
        reason = str(error) if type(error) is ValueError else "cannot read or write a file"
        answer = dict(status="unusable", reasons=[reason])
    print(json.dumps(answer, indent=2 if options.command == "preview" else None))
    if answer["status"] == "unusable":
        return 2
    return 0 if answer["status"] in SETTLED else 1


if __name__ == "__main__":
    sys.exit(main())
