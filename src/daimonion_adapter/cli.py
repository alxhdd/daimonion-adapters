"""The command line: install, remove, the old sessions, and the hooks the host runs.

daimonion-adapter install claude-code [--url URL]
daimonion-adapter remove claude-code
daimonion-adapter send-history claude-code [--folder PATH] [--since DATE] [--yes]
daimonion-adapter hook session-start | send | send-waiting
"""

import os
import sys
import threading

_USAGE = "usage: daimonion-adapter hook session-start | send | send-waiting"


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
        if arguments[:1] in (["send"], ["send-waiting"]):
            _send(arguments)
            os._exit(0)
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


def _send(arguments: list[str]) -> None:
    """A sending hook. The host gets its answer at once; the sending goes on apart from it.

    The hook starts a second process, hands it what the host handed the
    hook, and ends. The second process belongs to no session, so it is
    neither waited for nor stopped when the session ends. Nothing is
    printed: a sending hook has nothing to say to the model.
    """
    given = sys.stdin.buffer.read() if arguments[0] == "send" else b""
    if arguments[1:] != ["--work"]:
        import subprocess

        worker = subprocess.Popen(
            [sys.executable, "-I", "-m", "daimonion_adapter", "hook", arguments[0], "--work"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        assert worker.stdin is not None
        worker.stdin.write(given)
        worker.stdin.close()
        return

    from daimonion_adapter.claude_code import ClaudeCodeAdapter
    from daimonion_adapter.sending import SEND_LIMIT_SECONDS

    # The last resort: a send bounds itself, and this ends one that did not.
    watchdog = threading.Timer(SEND_LIMIT_SECONDS + 60, lambda: os._exit(0))
    watchdog.daemon = True
    watchdog.start()
    adapter = ClaudeCodeAdapter(say=lambda line: None)
    if arguments[0] == "send":
        adapter.send(given.decode(errors="replace"))
    else:
        adapter.send_waiting()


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
    history = commands.add_parser(
        "send-history", help="send the sessions from before the install, after showing how many"
    )
    history.add_argument("host", choices=["claude-code"])
    history.add_argument("--folder", help="only sessions started in this folder or below it")
    history.add_argument(
        "--since", help="only sessions started on or after this date, as YYYY-MM-DD"
    )
    history.add_argument("--yes", action="store_true", help="send without asking")
    # Listed so that --help shows it; the hook itself is handled in main.
    commands.add_parser("hook", help="run by the host, not by hand")
    given = parser.parse_args(arguments)

    adapter = ClaudeCodeAdapter()
    if given.command == "send-history":
        return _send_history(given.folder, given.since, given.yes)
    if given.command == "install":
        try:
            record = adapter.install(given.url)
        except (AlreadyThere, SettingsUnreadable, HostMissing) as problem:
            print(f"Not installed: {problem}.", file=sys.stderr)
            return 1
        print(f"Claude Code is connected to {record.url}.")
        print(f"  session-start hook: {record.hook}")
        print("  sending hooks: after each turn and each tool, in the background")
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


def _send_history(folder: str | None, since: str | None, yes: bool) -> int:
    from datetime import date

    from daimonion_adapter.claude_code import TOKEN_VARIABLE, ClaudeCodeAdapter, HostMissing

    adapter = ClaudeCodeAdapter()
    try:
        day = date.fromisoformat(since) if since else None
    except ValueError:
        print(f"Not sent: {since} is not a date like 2026-12-01.", file=sys.stderr)
        return 1
    try:
        preview = adapter.history(folder, day)
    except HostMissing as problem:
        print(f"Not sent: {problem}.", file=sys.stderr)
        return 1
    if preview.sessions == 0:
        print("No sessions from before the install are left to send.")
        return 0
    print(
        f"{preview.sessions} sessions from before the install, {_size(preview.bytes)} on disk, "
        f"from {preview.oldest} to {preview.newest}."
    )
    if not os.environ.get(TOKEN_VARIABLE):
        print(f"Not sent: {TOKEN_VARIABLE} is not set.", file=sys.stderr)
        return 1
    if not yes:
        try:
            answer = input("Send them to the kernel? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing was sent.")
            return 0
    sent = adapter.send_history(folder, day)
    print(f"Sent {sent.sessions} of {preview.sessions} sessions, {_size(sent.bytes)}.")
    return 0 if sent.sessions == preview.sessions else 1


def _size(count: float) -> str:
    for unit in ("bytes", "KB", "MB"):
        if count < 1024:
            return f"{count:.0f} {unit}" if unit == "bytes" else f"{count:.1f} {unit}"
        count /= 1024
    return f"{count:.1f} GB"
