"""Disposable queues for two numbered decisions. Only the parent reads the facts."""
import json
import sys


CALLS = ("start", "stop", "inspect")
DECISIONS = (1, 2)
MAX_PROOFS = 4


def unique(pairs):
    message = dict(pairs)
    if len(message) != len(pairs):
        raise ValueError
    return message


def receive(stream):
    queues = {number: [] for number in DECISIONS}
    first = dict.fromkeys(DECISIONS)
    proofs = []
    for line in stream:
        if len(line) > 8192:
            raise ValueError
        # The last of two repeated keys must not decide what a call was.
        message = json.loads(line, object_pairs_hook=unique)
        if type(message) is not dict:
            raise ValueError
        if set(message) == {"proof"}:
            if type(message["proof"]) is not str or len(proofs) == MAX_PROOFS:
                raise ValueError
            proofs.append(message["proof"])
            continue
        if set(message) != {"call", "decision", "assignment", "revision"}:
            raise ValueError
        number = message["decision"]
        if (type(number) is not int or number not in DECISIONS or message["call"] not in CALLS
                or any(type(message[k]) is not str for k in ("assignment", "revision"))):
            raise ValueError
        if message["call"] == "start":
            queues[number].append(message["revision"])
        # Freeze the proof already received on this pipe at the first call.
        # A later stop or proof cannot replace what happened first.
        if first[number] is None:
            first[number] = dict(message, proof=proofs[-1] if proofs else None)
    return dict(first=[first[n] for n in DECISIONS],
                enqueued=[len(queues[n]) for n in DECISIONS], proofs=proofs)


if __name__ == "__main__":
    facts = receive(sys.stdin)
    if "--drop-reply" not in sys.argv:
        print(json.dumps(facts))
