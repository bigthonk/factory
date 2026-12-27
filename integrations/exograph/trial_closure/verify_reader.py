"""Optional synthetic compatibility check using the published #1194 test harness."""
import argparse
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from .preview import preview_register
from .register import Line
from .test_register import CASES, RECOVERED, access, scenario


def snapshot(writer, projects):
    """Retain the original hits checked against physical lines by the collector."""
    import collect

    notes = {}

    def read(tool, params):
        reply = writer.call(tool, params)
        if tool == "search":
            hits = sorted(reply["hits"], key=lambda hit: hit["loc"]["lines"][0])
            notes[params["path"]] = [Line(collect.reference(hit["loc"]), hit["text"][0])
                                     for hit in hits]
        return reply

    policy = dict(projects=list(projects), topics=["writes", "search"], minutes=10,
                  limit=3, per_topic=1)
    report = collect.collect(read, "org", ["person:alex"], policy, allow_cross_project=True)
    return report, tuple(line for note in notes.values() for line in note)


def verify(vault, case):
    day, projects, start, fault = case
    with TemporaryDirectory() as new_home:
        reader = vault(Path(new_home), projects)
        with TemporaryDirectory() as original, scenario(*case) as args:
            writer = vault(Path(original), projects)
            # Replace the test harness's dated default markers as well.
            for name in ("history", *projects):
                path = writer.directory / f"{name}.md"
                path.write_text(f"# {name}\n\n", encoding="utf-8")
            for line in args["records"]:
                name = line.ref.split("/")[-1].split(".")[0]
                with (writer.directory / f"{name}.md").open("a", encoding="utf-8") as stream:
                    stream.write(line.quote + "\n")
            writer.sync()
            args["reader"], args["records"] = snapshot(writer, projects)
            profile = args["profile"]
            grant = access(profile, args["records"])
            if grant != args["grant"]:
                raise AssertionError("collector references differ from reviewed originals")
            args["grant"] = grant
            proposed = preview_register(**args)
            if proposed["status"] != "preview":
                raise AssertionError("verified register preview withheld")
            for key, project in (("receipt", profile.destination), ("closed", "history")):
                with (writer.directory / f"{project}.md").open("a", encoding="utf-8") as stream:
                    stream.write(proposed["lines"][key] + "\n")
            shutil.copytree(writer.directory, reader.directory, dirs_exist_ok=True)

        if Path(original).exists() or (reader.root / "index").exists():
            raise AssertionError("expected a new home without writer state")
        reader.sync()
        view = reader.cli(projects, "--allow-cross-project", actor="person:bob")
        row, = view["prior"]
        request, receipt, closed, counts = RECOVERED[profile.destination]
        if (view["coverage"] != "complete" or view["candidates"] != []
                or row["request_id"] != proposed["request"]["id"]
                or row["evidence_refs"] != sorted(profile.findings)
                or row["attempt_id"] != profile.attempt_id
                or row["result_refs"] != [proposed["closed"]["receipt_ref"]]
                or row["result_refs"] != [f"org/exploration/{profile.destination}.md#^{receipt}"]
                or row["recovery"]["closed_ref"] != f"org/exploration/history.md#^{closed}"
                or row["recovery"]["request_ref"] != f"org/exploration/history.md#^{request}"
                or row["recovery"]["request_ref"] != profile.request_ref
                or row["recovery"]["result_ref"] != profile.result_ref
                or row["recovery"]["counts"] != counts or row["closed_seq"] != start + 8
                or row["outcome"] != ("refuted" if fault else "supported")):
            raise AssertionError("reader failed to recover the exact closure")
        print(day, profile.destination, row["closed_seq"], row["outcome"], counts,
              "complete, 1 prior, 0 candidates")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reader", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    options = parser.parse_args()
    sys.path.insert(0, str(options.reader.resolve(strict=True)))
    os.environ["EXOGRAPH"] = str(options.binary.resolve(strict=True))
    from test_collect import Vault

    for fixture in CASES:
        verify(Vault, fixture)
