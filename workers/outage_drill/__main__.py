"""Rehearse an outage against disposable memory and print sanitized observations."""
import json

from . import rehearse

if __name__ == "__main__":
    for observation in rehearse():
        print(json.dumps(observation))
