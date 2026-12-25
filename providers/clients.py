"""Four fake clients. They read scripted responses and never start a process."""
import json

from contract import (
    FALLBACK_CAUSES,
    FINDINGS_SCHEMA,
    OPERATOR_CAUSES,
    Outcome,
    is_count,
    strict_json,
    valid_output,
)

USAGE_FIELDS = ("input_tokens", "cached_tokens", "output_tokens", "total_tokens")


def _usage(row, names=USAGE_FIELDS):
    """Return (counts, valid). A bad count becomes None and the others are kept."""
    if row is None:
        return None, True
    if not isinstance(row, dict):
        return None, False
    reported = {field: row.get(name) for field, name in zip(USAGE_FIELDS, names)}
    counts = {field: value if is_count(value) else None for field, value in reported.items()}
    return counts, all(value is None or is_count(value) for value in reported.values())


class FakeClient:
    """Reads one invented envelope, used for clients whose format is not modeled."""

    capabilities = frozenset({"text", "structured_output", "workspace_edit"})

    def __init__(self, responses=()):
        self.responses = list(responses)
        self.invocations = []

    def invocation(self, route, request):
        return {
            "client": "fake-" + route.provider,
            "model": route.model,
            "access": route.access,
            "permission": request.permission,
            "limit_seconds": request.budget.attempt_seconds,
            "output": request.output,
            "prompt": request.prompt(),
        }

    def invoke(self, route, request, attempt, cancel_after=None):
        """Play the next response. `cancel_after` is seconds into this attempt."""
        self.invocations.append(self.invocation(route, request))
        if not self.responses:
            raise LookupError("no scripted response left for " + route.name)
        raw = self.responses.pop(0)
        seconds, limit = raw["seconds"], request.budget.attempt_seconds
        # Whatever arrives after a cancellation or time limit is discarded,
        # including any charge it reports.
        late = seconds > limit
        if cancel_after is not None and cancel_after < seconds and cancel_after <= limit:
            result, seconds = {"status": "cancelled"}, cancel_after
        elif late:
            result, seconds = {"status": "timeout"}, limit
        else:
            # `parse` fills in facts as it reads them, so a malformed response
            # still reports a charge or token count that was already readable.
            result = {}
            try:
                result["status"] = self.parse(raw, route, request, result)
            except ValueError:
                result["status"] = "malformed"
        # Unless the run was cancelled, a denied action stops for a person. A
        # timeout or unreadable response must not turn it into a switch.
        if result["status"] != "cancelled" and self.denied(raw, late):
            result["status"] = "approval_required"
            result.pop("output", None)
        return Outcome(
            request=request.id, attempt=attempt, route=route.name, provider=route.provider,
            access=route.access, model=route.model, seconds=seconds, **result
        )

    def denied(self, raw, late):
        """True if diagnostics outside the envelope suggest an action was denied."""
        return False

    def parse(self, raw, route, request, result):
        """Return a status and record what was reported in `result`.

        Anything that must stop for a person is checked before anything that
        makes the response malformed, because operators may allow a switch on
        malformed responses.
        """
        row = strict_json(raw["stdout"])
        if not isinstance(row, dict):
            raise ValueError("unexpected envelope")
        result["usage"], usage_valid = _usage(row.get("usage"))
        # A charge we cannot interpret, or any charge on a subscription.
        cost = row.get("cost_cents")
        if cost is not None:
            if not is_count(cost):
                return "unexpected_billing"
            result["cost_cents"] = cost
            if cost and route.access == "subscription":
                return "unexpected_billing"
        code, model = row.get("code"), row.get("model")
        if code == "cancelled" or code in OPERATOR_CAUSES:
            return code
        if isinstance(model, str):
            result["reported_model"] = model
            if model != route.model:
                return "model_mismatch"
        if not usage_valid:
            raise ValueError("invalid usage")
        if not set(row) <= {"status", "code", "model", "output", "usage", "cost_cents"}:
            raise ValueError("unexpected field")
        if row.get("status") == "error" and raw["exit_code"] != 0:
            return code if code in FALLBACK_CAUSES else "failed"
        if row.get("status") != "ok" or raw["exit_code"] != 0:
            raise ValueError("status and exit code disagree")
        if not isinstance(model, str):
            raise ValueError("missing model")
        if not valid_output(request.output, row.get("output")):
            raise ValueError("output does not match the request")
        result["output"] = row["output"]
        return "succeeded"


class FakeClaude(FakeClient):
    pass


class FakeCodex(FakeClient):
    pass


class FakeGrok(FakeClient):
    # Invented gap, so that capability checks have something to reject.
    capabilities = frozenset({"text", "workspace_edit"})


class FakeGeminiApi(FakeClient):
    """Metered Gemini access. Kept apart from the subscription CLI on purpose."""


class FakeAntigravity(FakeClient):
    """Gemini through the documented `agy -p ... --output-format json` envelope.

    The envelope, status values and exit codes follow the published headless
    guide. The guide does not list error strings for quota or timeouts, or a
    fixed wording for permission notices, so those prefixes are synthetic.
    """

    NOTICE = "permission notice"

    ERRORS = (
        ("authentication required", "auth_required"),
        ("quota exhausted", "quota_exhausted"),
        ("quota unavailable", "quota_unavailable"),
        ("timed out", "timeout"),
    )

    def invocation(self, route, request):
        # Headless runs otherwise default to `auto`, which approves workspace
        # edits, so the mode is always pinned.
        mode = "plan" if request.permission == "read-only" else "accept-edits"
        argv = [
            "agy", "-p", request.prompt(),
            "--output-format", "json",
            "--model", route.model,
            "--mode", mode,
            "--sandbox",
            "--print-timeout", "%ds" % request.budget.attempt_seconds,
        ]
        if request.output == "findings":
            argv += ["--json-schema", json.dumps(FINDINGS_SCHEMA, sort_keys=True)]
        return dict(super().invocation(route, request), client="fake-antigravity", argv=argv)

    def denied(self, raw, late):
        # A tool that needed approval is denied softly: the run still exits 0
        # with SUCCESS and only stderr says so. Any diagnostic on a run that
        # exits 0 therefore counts, whether or not its wording is recognized.
        stderr = raw.get("stderr", "")
        if stderr.strip() and raw["exit_code"] == 0 and not late:
            return True
        return any(line.strip().lower().startswith(self.NOTICE) for line in stderr.splitlines())

    def _error(self, error, stderr):
        # Classify one message: the envelope's error, or else the last line of
        # stderr. Earlier lines can be progress or echoed text, and model output
        # is never searched.
        message = error.strip() or (stderr.strip().splitlines() or [""])[-1]
        for prefix, status in self.ERRORS:
            if message.strip().lower().startswith(prefix):
                return status
        return "failed"

    def parse(self, raw, route, request, result):
        stdout, stderr, code = raw["stdout"], raw.get("stderr", ""), raw["exit_code"]
        if not stdout.strip() and code != 0:
            return self._error("", stderr)
        row = strict_json(stdout)
        if not isinstance(row, dict) or not isinstance(row.get("status"), str):
            raise ValueError("unexpected envelope")
        names = ("input_tokens", "cache_read_tokens", "output_tokens", "total_tokens")
        result["usage"], usage_valid = _usage(row.get("usage"), names)
        status = row["status"]
        if status in ("CANCELED", "INTERRUPTED"):
            return "cancelled"
        if status == "WAITING":
            return "approval_required"
        if not usage_valid:
            raise ValueError("invalid usage")
        if status in ("INVALID", "RUNNING"):
            return "failed"
        if status == "ERROR" and code != 0:
            error = row.get("error", "")
            if not isinstance(error, str):
                raise ValueError("error must be a string")
            return self._error(error, stderr)
        if status != "SUCCESS" or code != 0:
            raise ValueError("status and exit code disagree")
        if request.output == "findings":
            if row.get("json_schema", FINDINGS_SCHEMA) != FINDINGS_SCHEMA:
                raise ValueError("a different schema was enforced")
            output = row.get("structured_output")
        else:
            output = row.get("response")
        if not valid_output(request.output, output):
            raise ValueError("output does not match the request")
        result["output"] = output
        return "succeeded"


CLIENTS = {
    ("claude", "subscription"): FakeClaude,
    ("claude", "metered_api"): FakeClaude,
    ("codex", "subscription"): FakeCodex,
    ("codex", "metered_api"): FakeCodex,
    ("grok", "subscription"): FakeGrok,
    ("grok", "metered_api"): FakeGrok,
    ("gemini", "subscription"): FakeAntigravity,
    ("gemini", "metered_api"): FakeGeminiApi,
}


def client_type(route):
    return CLIENTS[route.provider, route.access]


def fake_clients(config, responses):
    """One client per route, each with its own scripted responses."""
    unknown = set(responses) - set(config.routes)
    if unknown:
        raise ValueError("responses for unknown routes: %s" % sorted(unknown))
    return {name: client_type(route)(responses.get(name, ())) for name, route in config.routes.items()}
