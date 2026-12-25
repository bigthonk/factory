"""Read-only review by another provider, blind to earlier conclusions."""
import copy
import re

from contract import PROVIDERS, Request

INSTRUCTIONS = (
    "Review the change against the acceptance criteria. Do not modify files. "
    "Report each defect with severity, path, line and claim."
)


def _flat(text):
    """Words only, so diff markers, comments and wrapping do not hide a quote."""
    return " ".join(re.findall(r"\w+", text.lower()))


class BlindReview:
    """Holds earlier conclusions back until independent findings are recorded."""

    def __init__(self, change, prior):
        if change["author_provider"] not in PROVIDERS:
            raise ValueError("unknown author provider")
        self._change = copy.deepcopy(change)
        self._prior = copy.deepcopy(prior)
        self._findings = None
        visible = " %s " % _flat(" ".join(str(value) for value in change.values()))
        claims = [_flat(row["claim"]) for row in prior]
        if any(claim and " %s " % claim in visible for claim in claims):
            raise ValueError("the change already quotes an earlier conclusion")

    def _request_id(self):
        return "review-%s-%s" % (self._change["id"], self._change["revision"])

    def request(self, budget, policy="review"):
        """Build the reviewer's request. It never mentions that a prior review exists."""
        change = self._change
        return Request(
            id=self._request_id(),
            issue=change["issue"],
            policy=policy,
            instructions=INSTRUCTIONS,
            budget=budget,
            untrusted=tuple((key, change[key]) for key in ("criteria", "revision", "diff")),
            permission="read-only",
            output="findings",
            exclude_providers=frozenset({change["author_provider"]}),
        )

    def record(self, result):
        outcome = result.outcome
        if self._findings is not None:
            raise ValueError("independent findings are already recorded")
        if result.state != "succeeded" or outcome.request != self._request_id():
            raise ValueError("no completed review of this revision")
        if outcome.provider == self._change["author_provider"]:
            raise ValueError("the author's provider cannot review its own change")
        self._findings = copy.deepcopy(outcome.output["findings"])

    def prior_conclusions(self):
        if self._findings is None:
            raise PermissionError("record independent findings first")
        return copy.deepcopy(self._prior)

    def compare(self):
        """Match by location only. Whether two claims agree is for a person."""
        prior = {(row["path"], row["line"]) for row in self.prior_conclusions()}
        found = {(row["path"], row["line"]) for row in self._findings}
        name = "{0[0]}:{0[1]}".format
        return {
            "both": sorted(map(name, prior & found)),
            "only_independent": sorted(map(name, found - prior)),
            "only_prior": sorted(map(name, prior - found)),
        }
