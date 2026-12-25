"""Feed synthetic proposals to one pressure gate. No dispatch or external inputs."""
from .gate import Gate, Policy, Snapshot, Work


def main():
    gate = Gate(Policy(cap=5))
    active = Work("orchard", "index", "blue", "build")
    build = Work("orchard", "search", "green", "build")
    guide = Work("grove", "guide", "blue", "light")
    review = Work("grove", "audit", "green", "review")
    recovery = Work("orchard", "retry", "blue", "recovery")
    for minute, host in [(0, 90), (2, 70), (4, 55), (6, 50), (8, 50)]:
        sample = Snapshot(minute, host, 0, 1, (active,), (), (active.identity,))
        proposals = (build, guide, review, recovery) if minute == 0 else (build,)
        result = gate.poll(minute, sample, proposals)
        decisions = " ".join(f"{d.work.key}={d.reason}" for d in result.decisions)
        print(f"{minute} {decisions} next={result.next_evaluation}")


if __name__ == "__main__":
    main()
