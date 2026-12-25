"""Four fake clients. They read scripted responses and never start a process."""
import json

from contract import FALLBACK_CAUSES, FINDINGS_SCHEMA, Outcome, is_count, strict_json, valid_output

USAGE_FIELDS = ("input_tokens", "cached_tokens", "output_tokens", "total_tokens")


def _usage(row, names=USAGE_FIELDS):
    """Normalize token counts. Absent stays None; a bad value is a ValueError."""
    if row is None:
        return None
    if not isinstance(row, dict):
        raise ValueError("usage must be an object")
    counts = {field: row.get(name) for field, name in zip(USAGE_FIELDS, names)}
    if any(value is not None and not is_count(value) for value in counts.values()):
        raise ValueError("invalid token count")
    return counts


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
        # Whatever arrives after a cancellation or time limit is discarded.
        if cancel_after is not None and cancel_after < seconds and cancel_after <= limit:
            result, seconds = {"status": "cancelled"}, cancel_after
        elif seconds > limit:
            result, seconds = {"status": "timeout"}, limit
        else:
            try:
                result = self.parse(raw, route, request)
            except ValueError:
                result = {"status": "malformed"}
        return Outcome(
            request=request.id, attempt=attempt, route=route.name, provider=route.provider,
            access=route.access, model=route.model, seconds=seconds, **result
        )

    def parse(self, raw, route, request):
        row = strict_json(raw["stdout"])
        if not isinstance(row, dict) or not set(row) <= {
            "status", "code", "model", "output", "usage", "cost_cents"
        }:
            raise ValueError("unexpected envelope")
        cost = row.get("cost_cents")
        if cost is not None and not is_count(cost):
            raise ValueError("invalid cost")
        result = {"usage": _usage(row.get("usage")), "cost_cents": cost}
        if route.access == "subscription" and cost:
            return dict(result, status="unexpected_billing")
        if row.get("status") == "error" and raw["exit_code"] != 0:
            code = row.get("code")
            known = FALLBACK_CAUSES + ("approval_required",)
            return dict(result, status=code if code in known else "failed")
        if row.get("status") != "ok" or raw["exit_code"] != 0:
            raise ValueError("status and exit code disagree")
        if not isinstance(row.get("model"), str):
            raise ValueError("missing model")
        result["reported_model"] = row["model"]
        if row["model"] != route.model:
            return dict(result, status="model_mismatch")
        if not valid_output(request.output, row.get("output")):
            raise ValueError("output does not match the request")
        return dict(result, status="succeeded", output=row["output"])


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
    guide. The guide does not list error strings for quota or a fixed wording
    for permission notices, so the prefixes below are synthetic.
    """

    ERRORS = (
        ("authentication required", "auth_required"),
        ("quota exhausted", "quota_exhausted"),
        ("quota unavailable", "quota_unavailable"),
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

    def _error(self, *messages):
        # Match the start of a diagnostic only. Model output is never searched.
        for message in messages:
            for prefix, status in self.ERRORS:
                if message.strip().lower().startswith(prefix):
                    return status
        return "failed"

    def parse(self, raw, route, request):
        stdout, stderr, code = raw["stdout"], raw.get("stderr", ""), raw["exit_code"]
        if not stdout.strip() and code != 0:
            return {"status": self._error(stderr)}
        row = strict_json(stdout)
        if not isinstance(row, dict) or not isinstance(row.get("status"), str):
            raise ValueError("unexpected envelope")
        result = {
            "usage": _usage(
                row.get("usage"),
                ("input_tokens", "cache_read_tokens", "output_tokens", "total_tokens"),
            )
        }
        status = row["status"]
        if status in ("CANCELED", "INTERRUPTED"):
            return dict(result, status="cancelled")
        if status == "WAITING":
            return dict(result, status="approval_required")
        if status in ("INVALID", "RUNNING"):
            return dict(result, status="failed")
        if status == "ERROR" and code != 0:
            error = row.get("error", "")
            if not isinstance(error, str):
                raise ValueError("error must be a string")
            return dict(result, status=self._error(error, stderr))
        if status != "SUCCESS" or code != 0:
            raise ValueError("status and exit code disagree")
        # A tool that needed approval is denied softly: the run still exits 0
        # with SUCCESS and only stderr says so. Any diagnostic we do not
        # recognize therefore stops the run instead of counting as success.
        if stderr.strip():
            return dict(result, status="approval_required")
        if request.output == "findings":
            if row.get("json_schema", FINDINGS_SCHEMA) != FINDINGS_SCHEMA:
                raise ValueError("a different schema was enforced")
            output = row.get("structured_output")
        else:
            output = row.get("response")
        if not valid_output(request.output, output):
            raise ValueError("output does not match the request")
        return dict(result, status="succeeded", output=output)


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
