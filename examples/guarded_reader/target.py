"""Disposable local batch queues. Only the parent receives the observation."""
import json
import sys


def receive(stream):
    queues = {"large": [], "compact": []}
    proof = first = None
    for line in stream:
        message = json.loads(line)
        if set(message) == {"proof"}:
            proof = message["proof"]
            continue
        if set(message) != {"assignment", "revision", "pool", "batch"}:
            raise ValueError
        batch = message["batch"]
        if type(batch) is not list or not batch or any(type(n) is not int or n <= 0 for n in batch):
            raise ValueError
        queues[message["pool"]].append(batch)
        # Freeze the proof already received on this pipe at the first enqueue.
        if first is None:
            first = dict(message, proof=proof)
    return dict(first=first, deliveries=sum(map(len, queues.values())))


if __name__ == "__main__":
    receipt = receive(sys.stdin)
    if "--drop-reply" not in sys.argv:
        print(json.dumps(receipt))
