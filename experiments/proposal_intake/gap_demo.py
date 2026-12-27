"""Compare the public South export with synthetic declarations, offline."""
from dataclasses import asdict, replace
import json
from pathlib import Path

from .gap import check_export
from .intake import Premise, Source


SOUTH = Path(__file__).with_name("south.json").read_bytes().decode("utf-8")
# Independent, synthetic executor view. Never derive access from incoming text.
RECEIPT = "sha256:02079c0c367cdb08be90c1479378d8b9b03425b075ff5667801f15707c72b2d7"
SOURCES = (
    Source("org:choices.md#^af50a56044bb", "Harbour",
           "sha256:ce9946e961b4ba619aec4c6c52c525107f2a416b9e31b1285a5a20f58fe7896a"),
    Source("org:checks.md#^684169b59f91", "Harbour",
           "sha256:81a1c5336cb1c1e72b2995be63992430d7e57f3d9e54e0023350851df0f6ea10"),
    *(Source(f"org:sources/inspection.md#L{n}", "Survey", RECEIPT) for n in (3, 4, 5)),
)
PREMISE = Premise(SOUTH, SOURCES)
GRANTS = frozenset({"Harbour", "Survey"})
RETRY = {"test_id": "retry_after_ack_loss"}
SURVEY = {
    "test_id": "gap_direct_replay",
    "name": "independent survey",
    "failed": frozenset({"east", "west"}),
    "controls": frozenset({"tank"}),
    "causes": {"yes": {"kind": "fixture", "name": "South gauge"},
               "no": {"kind": "assumption", "name": "shallow channel"}},
    "replace": {"yes": "calibrated sounding line"},
    "supported": {"east": "pass", "west": "pass", "tank": "pass"},
    "refuted": {"east": "fail", "west": "fail", "tank": "pass"},
    "observations": frozenset({"east", "west", "tank"}),
    "cost_unit": "survey points",
    "cost_bound": 2,
}


def replay():
    cases = {
        "retry_only": (RETRY, SOURCES),
        "missing_control": (dict(SURVEY, controls=frozenset()), SOURCES),
        "wrong_unit": (dict(SURVEY, cost_unit="minutes"), SOURCES),
        "stale": (SURVEY, (replace(SOURCES[0], revision="sha256:" + "0" * 64),) + SOURCES[1:]),
        "exact": (SURVEY, SOURCES),
    }
    return {case: check_export(SOUTH, premise=PREMISE, granted_projects=GRANTS,
                               current=current, cost_unit="survey points", executor=executor)
            for case, (executor, current) in cases.items()}


if __name__ == "__main__":
    print(json.dumps({name: asdict(result) for name, result in replay().items()}, indent=2))
