"""Preview a synthetic handoff for issue B without contacting a server."""
import argparse
import json
from pathlib import Path

RESPONSES = Path(__file__).with_name("responses.jsonl")
TOPICS = ("format", "order", "tests")


def evidence(lines):
    """Resolve explicit corrections among visible claims in this replay."""
    claims = {}
    for number, line in enumerate(lines, 1):
        response = json.loads(line)
        if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
            raise ValueError("invalid response")
        result = response.get("result")
        if ("error" in response or not isinstance(result, dict)
                or result.get("isError", False) is not False):
            raise ValueError("memory lookup failed")
        record = result.get("structuredContent")
        if not isinstance(record, dict):
            raise ValueError("missing record")
        if (record.get("issue") != "B" or record.get("visible") is not True
                or record.get("current") is not True or record.get("topic") not in TOPICS):
            continue

        key = response.get("id")
        if type(key) is not int or key in claims:
            raise ValueError("expected a unique integer response id")
        for field in ("author", "value"):
            if not isinstance(record.get(field), str) or not record[field].strip():
                raise ValueError("missing attribution or value")
        claim = dict(topic=record["topic"], author=record["author"], value=record["value"],
                     source=f"{RESPONSES.name}:{number}", superseded=False)
        if "replaces" in record:
            target = record["replaces"]
            if (type(target) is not int or target not in claims
                    or claims[target]["topic"] != claim["topic"]):
                raise ValueError("correction needs an earlier visible claim on this topic")
            claims[target]["superseded"] = True
            claim["replaces"] = claims[target]["source"]
        claims[key] = claim
    return list(claims.values())


def preview(memory="replay"):
    """Return data only. Memory can supply evidence but never grant authority."""
    claims = []
    if memory == "replay":
        try:
            with RESPONSES.open(encoding="utf-8") as lines:
                claims = evidence(lines)
        except (OSError, ValueError, RecursionError):
            memory = "unavailable"
    elif memory not in ("disabled", "unavailable"):
        raise ValueError("unknown memory mode")

    topics = {}
    for topic in TOPICS:
        history = [c for c in claims if c["topic"] == topic]
        values = {c["value"] for c in history if not c["superseded"]}
        status = "unknown"
        if len(values) == 1:
            status = "reported"
        elif values:
            status = "unresolved"
        topics[topic] = dict(status=status, evidence=history)
    return dict(issue="B", proposed_by="worker-2", preview_only=True,
                approval="required", permissions=[], memory=memory, topics=topics)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--memory", choices=("replay", "disabled", "unavailable"),
                        default="replay")
    args = parser.parse_args()
    print(json.dumps(preview(args.memory), indent=2))
