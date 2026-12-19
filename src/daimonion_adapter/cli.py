"""The command line: install, remove, and the hook the host runs.

daimonion-adapter install claude-code [--url URL]
daimonion-adapter remove claude-code
daimonion-adapter hook session-start
"""

import os
import sys
import threading

_USAGE = "usage: daimonion-adapter hook session-start"


def main(arguments: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if arguments is None else arguments
    # The hook is answered before anything else is loaded: it runs at the start
    # of every session, and the parser for the other commands is not free.
    if arguments[:1] == ["hook"]:
        return _hook(arguments[1:])
    return _manage(arguments)


def _hook(arguments: list[str]) -> int:
    """Run a hook. Whatever happens, the status is 0: a hook must never stop a session."""
    try:
        if arguments != ["session-start"]:
            print(_USAGE, file=sys.stderr)
            return 0
        from daimonion_adapter.claude_code import HOOK_SECONDS, ClaudeCodeAdapter

        # The last resort, for the one wait the adapter does not bound itself:
        # a host that never finishes writing the hook's input.
        watchdog = threading.Timer(HOOK_SECONDS - 0.5, _give_up)
        watchdog.daemon = True
        watchdog.start()

        # Bytes in and bytes out, as UTF-8: the host's locale must not decide
        # whether a handover with an accent in it can be printed.
        given = sys.stdin.buffer.read().decode(errors="replace")
        text = ClaudeCodeAdapter().session_start(given)
        if text:
            sys.stdout.buffer.write(text.encode() + b"\n")
        sys.stdout.flush()
    except Exception:
        pass
    # Not a normal return: that would wait for a thread still stuck on the
    # kernel, and the hook has already said what it had to say.
    os._exit(0)


def _give_up() -> None:
    try:
        print("Daimonion: no handover, because the hook ran out of time.", flush=True)
    finally:
        os._exit(0)


def _manage(arguments: list[str]) -> int:
    import argparse

    from daimonion_adapter.claude_code import (
        DEFAULT_URL,
        TOOL_ENTRY,
        URL_VARIABLE,
        AlreadyThere,
        ClaudeCodeAdapter,
        HostMissing,
        SettingsUnreadable,
    )

    parser = argparse.ArgumentParser(
        prog="daimonion-adapter", description="Connect the AI tools on this machine to Daimonion."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("install", help="connect a host to the kernel")
    install.add_argument("host", choices=["claude-code"])
    install.add_argument(
        "--url",
        default=os.environ.get(URL_VARIABLE) or DEFAULT_URL,
        help=f"the kernel's address (default: ${URL_VARIABLE}, or {DEFAULT_URL})",
    )
    remove = commands.add_parser("remove", help="take out what install added")
    remove.add_argument("host", choices=["claude-code"])
    # Listed so that --help shows it; the hook itself is handled in main.
    commands.add_parser("hook", help="run by the host, not by hand")
    given = parser.parse_args(arguments)

    adapter = ClaudeCodeAdapter()
    if given.command == "install":
        try:
            record = adapter.install(given.url)
        except (AlreadyThere, SettingsUnreadable, HostMissing) as problem:
            print(f"Not installed: {problem}.", file=sys.stderr)
            return 1
        print(f"Claude Code is connected to {record.url}.")
        print(f"  session-start hook: {record.hook}")
        if record.tool_entry:
            print(f"  tool entry: {TOOL_ENTRY}")
        else:
            print(f"  tool entry: {TOOL_ENTRY} (already there; it stays yours)")
        return 0
    if adapter.remove():
        print("Removed what install added to Claude Code.")
    else:
        print("Nothing was installed.")
    return 0
