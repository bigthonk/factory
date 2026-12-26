"""Opt-in local receipts for the handoff audit. No worker content is recorded."""
import hashlib
import json
import os
import re

from metrics.handoff_audit.inputs import require
from metrics.memory.report import is_count
from metrics.scorecard.scorecard import is_name


def check_project(project):
    require(isinstance(project, str) and re.fullmatch(r"p[0-9]{1,9}", project))


def opaque(project, name):
    """Use the same mapping across sources, including workers, writers and checkers."""
    require(is_name(name))
    return hashlib.sha256(f"{project}\0{name}".encode("ascii")).hexdigest()


def private_file(path, flags):
    return os.open(path, flags, 0o600)


def record_delivery(path, *, project, issue, attempt, evidence, writer, minute,
                    delivered, captured=None):
    """Append one observed boundary result. Pass None as the path to disable."""
    if path is None:
        return
    check_project(project)
    if captured is None:
        captured = minute
    require(is_count(minute) and is_count(captured) and captured >= minute)
    require(type(delivered) is bool)
    row = dict(project=project, minute=minute, captured=captured, delivered=delivered,
               issue=opaque(project, issue), attempt=opaque(project, attempt),
               evidence=opaque(project, evidence), writer=opaque(project, writer))
    with open(path, "a", encoding="ascii", opener=private_file) as stream:
        stream.write(json.dumps(row) + "\n")
