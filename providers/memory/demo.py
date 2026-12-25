"""Show the memory path each synthetic worker gets. Nothing starts or connects."""
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from providers.memory.access import Approval, MemoryAdapter
from providers.memory.matrix import RUNNERS, Host
from providers.memory.settings import MODES, Attempt, load_config
from providers.memory.synthetic import NOW, SyntheticMemory, retrieve

CONFIG = Path(__file__).with_name("fixtures") / "operator.json"
HOST = Host("linux", "2.1.354", child_hides_secret=True, sibling_hides_secret=True, peer_hides_secret=True)


def attempt(provider, number=1):
    return Attempt("run-%d" % number, "demo/log#7", "0" * 40, provider, provider + "-example")


def show(label, access):
    details = ", ".join(filter(None, (access.reason,) + tuple(access.path_reasons)))
    print("%-24s %-9s %-8s %s" % (label, access.state, access.path, details or "-"))


def main():
    config = load_config(CONFIG)
    with tempfile.TemporaryDirectory() as root:
        checkout, home = Path(root, "checkout"), Path(root, "home")
        checkout.mkdir()
        home.mkdir()

        def adapter(config, memory, approve=None):
            return MemoryAdapter(
                config, memory.broker, memory.connect, retrieve, approve, lambda: NOW, system=root
            )

        print("%-24s %-9s %-8s %s" % ("worker", "state", "path", "why"))
        for mode in MODES:
            memory = SyntheticMemory(write_vaults=("team/example",) if mode == "approved_write" else ())
            for provider in RUNNERS:
                with adapter(replace(config, mode=mode), memory).open(attempt(provider), checkout, home, HOST) as access:
                    show(mode + " " + provider, access)

        memory = SyntheticMemory()
        memory.outage = True
        with adapter(config, memory).open(attempt("codex"), checkout, home, HOST) as access:
            show("outage codex", access)

        Path(checkout, ".mcp.json").write_text("{}", encoding="utf-8")
        with adapter(config, SyntheticMemory()).open(attempt("grok"), checkout, home, HOST) as access:
            show("checkout server grok", access)

        memory = SyntheticMemory(write_vaults=("team/example",))
        decisions = [None, "person:example-operator"]

        def approve(proposal):
            approver = decisions.pop(0)
            return approver and Approval(proposal.digest, approver, NOW + 60)

        writer = adapter(replace(config, mode="approved_write"), memory, approve)
        with writer.open(attempt("gemini"), checkout, home, HOST) as access:
            proposal = access.propose("decisions/format.md", ["Checked: the reader accepts JSON Lines."])
            print("write before approval:   " + access.commit(proposal).status)
            print("write after approval:    " + access.commit(proposal).status)
    return 0


if __name__ == "__main__":
    sys.exit(main())
