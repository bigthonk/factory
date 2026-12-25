"""Client arguments and environment that admit one named memory server or none."""
import json
import os
import re
from pathlib import Path

SERVER = "memory"
READ_TOOLS = ("status", "search", "read", "links")
WRITE_TOOL = "note_append"
# Claude Code expands this name in a header (checked with 2.1.354) and its scrub
# removes names that look like credentials.
TOKEN_VARIABLE = "FACTORY_MEMORY_TOKEN"

# Everything a worker or a build gets from Factory's own environment. Client
# sign-in lives under HOME. Other names have to be passed on purpose.
BASE_NAMES = ("HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "PATH", "SHELL", "TERM", "TMPDIR", "TZ", "USER")

# These would move a client away from the home that was checked.
REDIRECTS = ("HOME", "GROK_CONFIG", "GROK_HOME")

# Documented places a client can pick up servers Factory did not name. A file in
# a checkout is refused because it exists. A home or system file is refused if
# it defines servers or plugins.
CHECKOUT_FILES = {
    "claude": (),
    "codex": (".codex/config.toml",),
    "gemini": (".agents/mcp_config.json", ".agents/plugins"),
    "grok": (".grok/config.toml", ".grok/plugins", ".mcp.json"),
}
HOME_FILES = {
    "claude": (),
    "codex": (),
    "gemini": (".gemini/config/mcp_config.json", ".gemini/config/plugins"),
    "grok": (".grok/config.toml", ".grok/managed_config.toml", ".grok/requirements.toml", ".grok/plugins"),
}
SYSTEM_FILES = {
    "claude": (),
    "codex": ("etc/codex/config.toml",),
    "gemini": (),
    "grok": ("etc/grok/managed_config.toml", "etc/grok/requirements.toml"),
}


def base_environment(ambient, pass_names=()):
    """Copy named variables only. Use the adapter's methods, which also check the values."""
    return {name: ambient[name] for name in BASE_NAMES + tuple(pass_names) if name in ambient}


def _defines_servers(path):
    try:
        if not path.exists() and not path.is_symlink():
            return False
        if path.is_dir():
            return any(path.iterdir())
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".json":
            row = json.loads(text) if text.strip() else {}
            return not isinstance(row, dict) or bool(row.get("mcpServers"))
    except (OSError, ValueError, RecursionError):
        return True  # unreadable is not the same as empty
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    # No TOML parser before Python 3.11. A backslash could hide a key name.
    return any(re.search(r"mcp_servers|plugins|\\", line) for line in lines)


def _up_to_git_root(checkout):
    """The folders a client may search. Only the checkout itself outside a repository."""
    folders = [checkout] + list(checkout.parents)
    for count, folder in enumerate(folders, 1):
        if (folder / ".git").exists():
            return folders[:count]
    return folders[:1]


def personal_servers(provider, checkout, home, system="/"):
    """List files that could add a server. Paths are relative, for a log or an operator."""
    checkout, home, system = Path(checkout).resolve(), Path(home), Path(system)
    found = [
        "checkout:" + os.path.relpath(str(folder / name), str(checkout))
        for folder in _up_to_git_root(checkout)
        for name in CHECKOUT_FILES[provider]
        if (folder / name).exists() or (folder / name).is_symlink()
    ]
    found += ["home:" + name for name in HOME_FILES[provider] if _defines_servers(home / name)]
    found += ["system:" + name for name in SYSTEM_FILES[provider] if _defines_servers(system / name)]
    return found


def isolation(provider):
    """Arguments and variables that turn off servers Factory did not name."""
    if provider == "claude":
        return _claude({}), {
            "CLAUDE_CODE_DISABLE_ARTIFACT": "1",
            "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        }
    if provider == "codex":  # for `codex exec`
        return ("--ignore-user-config", "--disable=apps"), {}
    if provider == "grok":
        return (), {"GROK_CLAUDE_MCPS_ENABLED": "false", "GROK_CURSOR_MCPS_ENABLED": "false"}
    return (), {}


def _claude(servers):
    # The `=` form keeps these list options from swallowing a prompt that follows.
    row = json.dumps({"mcpServers": servers}, sort_keys=True)
    return ("--mcp-config=" + row, "--strict-mcp-config")


def direct(provider, endpoint):
    """Arguments and variables for a direct connection. The token is named, not included."""
    if provider != "claude":
        raise ValueError("no direct connection is modeled for this client")
    server = {
        "type": "http",
        "url": endpoint,
        "headers": {"Authorization": "Bearer ${%s}" % TOKEN_VARIABLE},
    }
    arguments = _claude({SERVER: server}) + (
        "--allowedTools=" + ",".join("mcp__%s__%s" % (SERVER, tool) for tool in READ_TOOLS),
        "--disallowedTools=mcp__%s__%s" % (SERVER, WRITE_TOOL),
    )
    return arguments, dict(isolation(provider)[1], CLAUDE_CODE_SUBPROCESS_ENV_SCRUB="1")
