"""What each client documents about hosted MCP, and the path that follows from it."""
import re
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

DOCS_READ = "2026-12-25"
CLAUDE = "https://code.claude.com/docs/en/"
CODEX = "https://learn.chatgpt.com/docs/"
CODEX_SANDBOX = "https://github.com/openai/codex/blob/main/codex-rs/linux-sandbox/README.md"
ANTIGRAVITY = "https://antigravity.google/docs/mcp"
GROK = "https://docs.x.ai/build/"
GROK_GUIDE = (
    "https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/"
)

# A direct connection needs every one of these to be documented.
REQUIREMENTS = {
    "remote_http": "Hosted HTTP servers",
    "secret_by_reference": "Credential by reference",
    "only_named_servers": "Loads only named servers",
    "hidden_from_children": "Hides it from child commands",
    "limits_tools": "Limits tools per server",
}


@dataclass(frozen=True)
class Fact:
    """`documented` is None when the docs read do not say."""

    documented: Optional[bool]
    detail: str
    source: str


@dataclass(frozen=True)
class Runner:
    client: str
    facts: Dict[str, Fact]
    isolation: str  # how Factory keeps servers it did not name away from the worker
    # Conditions on the machine, used only when every fact is documented.
    minimum_version: Optional[Tuple[int, int, int]] = None
    systems: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Host:
    """What the launcher observed. The defaults mean unknown, which is never enough.

    Set the last three only after running this client, at this version and on this
    machine, with a made-up credential. `child_hides_secret`: a command it started
    could read the credential neither from its own environment nor from the
    client's process. `sibling_hides_secret`: a build that Factory started while
    the client ran could not read it either, which usually takes a separate user.
    `peer_hides_secret`: nor could another worker running at the same time, on
    either path and with any provider, as Factory starts them on this machine.
    Documentation, or a check that could not finish, is not enough.
    """

    system: str = "unknown"
    client_version: Optional[str] = None
    child_hides_secret: Optional[bool] = None
    sibling_hides_secret: Optional[bool] = None
    peer_hides_secret: Optional[bool] = None


RUNNERS = {
    "claude": Runner(
        "Claude Code",
        {
            "remote_http": Fact(True, "`type: http` with `url` and `headers`", CLAUDE + "mcp"),
            "secret_by_reference": Fact(True, "`${VAR}` expands in `headers`", CLAUDE + "mcp"),
            "only_named_servers": Fact(
                True, "`--strict-mcp-config`, with account connectors and artifacts turned off",
                CLAUDE + "cli-reference",
            ),
            "hidden_from_children": Fact(
                True, "`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`, with a separate process view on Linux",
                CLAUDE + "env-vars",
            ),
            "limits_tools": Fact(True, "`mcp__<server>__<tool>` permission rules", CLAUDE + "permissions"),
        },
        "client setting",
        minimum_version=(2, 1, 251),  # earlier scrubs kept most credential names
        systems=("linux",),
    ),
    "codex": Runner(
        "Codex CLI",
        {
            "remote_http": Fact(True, "`mcp_servers.<id>.url`", CODEX + "extend/mcp"),
            "secret_by_reference": Fact(True, "`bearer_token_env_var`", CODEX + "extend/mcp"),
            "only_named_servers": Fact(
                False, "`--ignore-user-config` skips the user's file, but system settings still load",
                CODEX + "config-file/config-advanced",
            ),
            "hidden_from_children": Fact(
                None, "variables can be filtered, but commands may keep a view of the parent's `/proc`",
                CODEX_SANDBOX,
            ),
            "limits_tools": Fact(True, "`enabled_tools`", CODEX + "extend/mcp"),
        },
        "client setting and file check",
    ),
    "gemini": Runner(
        "Antigravity CLI",
        {
            "remote_http": Fact(True, "`serverUrl` with `headers`", ANTIGRAVITY),
            "secret_by_reference": Fact(None, "examples put the token itself in the file", ANTIGRAVITY),
            "only_named_servers": Fact(
                None, "global, workspace and plugin files load, with no switch described", ANTIGRAVITY
            ),
            "hidden_from_children": Fact(
                None, "nothing about hiding a header value from commands", ANTIGRAVITY
            ),
            "limits_tools": Fact(True, "`enabledTools`", ANTIGRAVITY),
        },
        "file check",
    ),
    "grok": Runner(
        "Grok Build",
        {
            "remote_http": Fact(True, "`mcp_servers.<name>.url`", GROK + "features/mcp-servers"),
            "secret_by_reference": Fact(True, "`bearer_token_env_var`", GROK + "settings/reference"),
            "only_named_servers": Fact(
                False, "project `.grok/config.toml` and `.mcp.json` are merged in",
                GROK_GUIDE + "07-mcp-servers.md",
            ),
            "hidden_from_children": Fact(
                None, "variables can be filtered, but reading the parent process is not covered",
                GROK_GUIDE + "18-sandbox.md",
            ),
            "limits_tools": Fact(True, "`MCPTool(server__tool)` rules", GROK + "settings/reference"),
        },
        "client setting and file check",
    ),
}


def _version(text):
    match = re.fullmatch(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})", text if isinstance(text, str) else "")
    return tuple(map(int, match.groups())) if match else None


def choose_path(provider, host):
    """Return ("direct", ()) or ("handoff", reasons). It never names another provider."""
    if provider not in RUNNERS:
        raise ValueError("unknown provider")
    runner = RUNNERS[provider]
    reasons = [name + "_unmet" for name in REQUIREMENTS if not runner.facts[name].documented]
    if not reasons:
        version = _version(host.client_version)
        if version is None:
            reasons.append("client_version_unknown")
        elif runner.minimum_version is None or version < runner.minimum_version:
            reasons.append("client_version_unsupported")
        if host.system not in runner.systems:
            reasons.append("system_unsupported")
        if host.child_hides_secret is not True:
            reasons.append("child_isolation_unobserved")
        if host.sibling_hides_secret is not True:
            reasons.append("sibling_isolation_unobserved")
        if host.peer_hides_secret is not True:
            reasons.append("peer_isolation_unobserved")
    return ("handoff", tuple(reasons)) if reasons else ("direct", ())


def markdown():
    mark = {True: "Yes", False: "No", None: "Not documented"}
    lines = [
        "| Requirement | " + " | ".join(runner.client for runner in RUNNERS.values()) + " |",
        "| --- |" + " --- |" * len(RUNNERS),
    ]
    for name, title in REQUIREMENTS.items():
        cells = []
        for runner in RUNNERS.values():
            fact = runner.facts[name]
            cells.append("[%s](%s): %s" % (mark[fact.documented], fact.source, fact.detail))
        lines.append("| %s | %s |" % (title, " | ".join(cells)))
    best = []
    for runner in RUNNERS.values():
        complete = all(fact.documented for fact in runner.facts.values())
        best.append("Direct, if the checks below pass" if complete else "Handoff")
    lines.append("| **Path** | " + " | ".join("**%s**" % path for path in best) + " |")
    lines.append("| Other servers kept out by | " + " | ".join(r.isolation for r in RUNNERS.values()) + " |")
    return "\n".join(lines)


if __name__ == "__main__":
    print(markdown())
