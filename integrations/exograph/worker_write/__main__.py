"""Preview, approve and save one worker's handoff. Prints one JSON object.

`preview` and `commit` need the worker's credential, `decide` does not. Exit status 0 means
that nothing is wrong, 1 that an operator should look, and 2 that the input is unusable.
"""
import argparse
import json
import sys

from integrations.exograph.worker_write import Writer
from integrations.exograph.worker_write.settings import SettingsError, decide, load_settings
from integrations.exograph.worker_write.task import COMMIT, load_json, load_task

SETTLED = ("disabled", "no_record", "needs_approval", "approved", "rejected", "duplicate", "saved")


def read(path, name):
    try:
        return load_json(path)
    except (OSError, ValueError):
        raise ValueError("cannot read the %s" % name) from None


def run(options):
    settings = load_settings(options.settings)
    if not settings.enabled:
        return dict(status="disabled")
    if options.command == "decide":
        entry = decide(settings, read(options.preview, "preview"), options.approver, options.approve)
        return dict(status="recorded", decision=entry["decision"], handoff=entry["handoff"],
                    digest=entry["digest"])
    if not COMMIT.fullmatch(options.current_revision):
        raise ValueError("the current revision is not a full commit ID")
    writer = Writer(settings, lambda: options.current_revision)
    task, result = load_task(read(options.task, "task")), read(options.result, "result")
    if options.command == "commit":
        return writer.commit(task, result).summary()
    outcome = writer.preview(task, result)
    return dict(outcome.summary(), related=outcome.related, preview=outcome.preview)


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="worker_write", description=__doc__.partition("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("preview", "commit"):
        command = commands.add_parser(name)
        command.add_argument("--settings", required=True, help="the operator's settings file")
        command.add_argument("--task", required=True, help="what the launcher knows")
        command.add_argument("--result", required=True, help="what the worker reported")
        command.add_argument("--current-revision", required=True, metavar="COMMIT",
                             help="the full commit ID that the task's branch is at now")
    command = commands.add_parser("decide")
    command.add_argument("--settings", required=True, help="the operator's settings file")
    command.add_argument("--preview", required=True, help="the output of preview")
    command.add_argument("--approver", required=True, metavar="person:NAME")
    choice = command.add_mutually_exclusive_group(required=True)
    choice.add_argument("--approve", action="store_true")
    choice.add_argument("--reject", action="store_true")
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
    return 0 if answer["status"] in (*SETTLED, "recorded") else 1


if __name__ == "__main__":
    sys.exit(main())
