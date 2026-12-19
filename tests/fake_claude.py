"""A stand-in for the `claude` command, so that no test runs the real one.

It understands `claude mcp add | get | remove` the way install and remove use
them, keeps its tool entries in .claude.json inside CLAUDE_CONFIG_DIR (where
the real one keeps them), and appends every call's arguments to calls.jsonl
beside it. What it prints follows Claude Code 2.1.353.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any


def main() -> int:
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"])
    arguments = sys.argv[1:]
    with (folder / "calls.jsonl").open("a") as calls:
        calls.write(json.dumps(arguments) + "\n")
    if os.environ.get("FAKE_CLAUDE_FAILS"):
        return 2

    state = folder / ".claude.json"
    config: dict[str, Any] = json.loads(state.read_text()) if state.exists() else {}
    servers: dict[str, Any] = config.setdefault("mcpServers", {})

    match arguments:
        case ["mcp", "get", name]:
            if name not in servers:
                print(f'No MCP server named "{name}". Run `claude mcp add` to add one.')
                return 1
            entry = servers[name]
            print(f"{name}:")
            print("  Scope: User config (available in all your projects)")
            print("  Status: ✘ Failed to connect")
            print(f"  Type: {entry['type']}")
            if "url" in entry:
                print(f"  URL: {entry['url']}")
            else:
                print(f"  Command: {entry['command']}")
            if entry.get("headers"):
                print("  Headers:")
                for key, value in entry["headers"].items():
                    print(f"    {key}: {value}")
            return 0
        case [
            "mcp", "add", "--transport", "http", "--scope", "user", name, url, "--header", header
        ]:  # fmt: skip
            if name in servers:
                print(f"MCP server {name} already exists in user config")
                return 1
            key, _, value = header.partition(": ")
            servers[name] = {"type": "http", "url": url, "headers": {key: value}}
        case ["mcp", "remove", "--scope", "user", name]:
            if name not in servers:
                print(f'No MCP server named "{name}" in user scope')
                return 1
            del servers[name]
        case _:
            print(f"fake claude does not understand {arguments}", file=sys.stderr)
            return 64
    state.write_text(json.dumps(config, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
