"""Disposable program with a single pending record and two injectable faults."""

from pathlib import Path
import sys
import tempfile


def finish(journal, broken, interrupt_at=None):
    if not journal.exists():
        return "missing"
    if broken:
        # A failed update loses the last committed contents.
        journal.write_bytes(b"")
    stage = None
    try:
        with tempfile.NamedTemporaryFile(dir=journal.parent, delete=False) as stream:
            stage = Path(stream.name)
            stream.write(b"com")
            if interrupt_at == "write":
                raise KeyboardInterrupt
            stream.write(b"plete")
        if interrupt_at == "staged":
            raise KeyboardInterrupt
        stage.replace(journal)
        stage = None
        return "saved"
    finally:
        if not broken and stage is not None:
            stage.unlink()


def probe(root, case, broken):
    journal = root / "journal"
    journal.write_bytes(b"pending")
    if case == "save":
        return finish(journal, broken) == "saved" and journal.read_bytes() == b"complete"
    if case == "missing":
        journal.unlink()
        return finish(journal, broken) == "missing" and not journal.exists()

    other = root / "tmp-other"
    other.write_bytes(b"keep")
    point = {"interrupt": "write", "cleanup": "staged"}[case]
    try:
        finish(journal, broken, point)
    except KeyboardInterrupt:
        if case == "interrupt":
            return journal.exists() and journal.read_bytes() == b"pending"
        return set(root.iterdir()) == {other, journal} and other.read_bytes() == b"keep"
    return False


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        passed = probe(Path(directory), sys.argv[1], sys.argv[2] == "broken")
    sys.exit(10 if passed else 11)
