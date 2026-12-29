"""The host adapter for Claude Code.

Written from spec/adapter.hhhop.

Install connects Claude Code to the kernel in two places. The tool entry (how
Claude Code reaches the kernel's tools) goes in through Claude Code's own
`claude mcp` command, because the file it lives in is one Claude Code rewrites
while it runs. The hooks go into settings.json, which is the owner's file to
edit, so it is changed with care: only our own hooks are added or taken out,
and the file is replaced in a single step.

There are two kinds of hook. One runs when a session starts and prints the
handover. The others send: at the end of a turn, after a tool and when a
subagent stops they send the kernel what is new in the session's own files,
in the background, so that a session never waits for them (sending.py).

The token is only ever read from the environment. Nothing here writes it to a
file, prints it or puts it in an error.
"""

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, cast

# Only for the type checker: the session-start hook runs this module at every
# session start, and must not pay for what only sending needs.
if TYPE_CHECKING:
    from datetime import date, datetime

    from daimonion_adapter.sending import Place, StoreFile

TOKEN_VARIABLE = "DAIMONION_TOKEN"  # the machine's token; read from the environment, kept nowhere
URL_VARIABLE = "DAIMONION_URL"  # the kernel's address; wins over the one install recorded
HOME_VARIABLE = "DAIMONION_HOME"  # the kit's folder; ~/.daimonion unless set
DEFAULT_URL = "http://localhost:8787"
TOOL_ENTRY = "daimonion"  # the name of the tool entry in the host
HOOK_SECONDS = 5  # the whole hook, from start to exit
GIT_SECONDS = 2  # each question put to git
KERNEL_SECONDS = 3  # the request to the kernel

_HOST = "claude-code"
_VERSION = "0.0.1"
# When the sending hook runs: at the end of a turn, after a tool, after a
# failed tool and when a subagent stops.
_SENDING_EVENTS = ("Stop", "PostToolUse", "PostToolUseFailure", "SubagentStop")
_EVENTS = ("SessionStart", *_SENDING_EVENTS)
# The header exactly as Claude Code must store it: Claude Code fills the
# variable in from its own environment each time it connects.
_AUTHORIZATION = "Bearer ${" + TOKEN_VARIABLE + "}"
# The hook's own limit is a little under HOOK_SECONDS, which leaves time for
# Python to start and to exit inside the limit the host enforces.
_HOOK_BUDGET = HOOK_SECONDS - 1.0
# `claude mcp get` tries to connect to the entry it shows, so it can be slow
# when the kernel is down. Past this, something is wrong with the host itself.
_CLAUDE_SECONDS = 60
# A handover is a page or two of text. Anything far larger is not one.
_LARGEST_ANSWER = 1_000_000

_NO_TOKEN = f"Daimonion: no handover, because {TOKEN_VARIABLE} is not set."
_UNREACHABLE = "Daimonion: no handover, because the kernel could not be reached"

Json = dict[str, object]


# Plain tuples and not dataclasses, here and below: loading the dataclasses
# module costs the hook about ten milliseconds at every session start.
class Installed(NamedTuple):
    """What install added, kept in installed.json so that remove can take out exactly that."""

    host: str  # claude-code
    url: str  # the kernel's address
    # Every hook command install wrote, exactly as written into the host's
    # settings: the session-start hook first, then the sending hooks.
    hooks: tuple[str, ...]
    tool_entry: bool  # whether install added the tool entry itself

    @property
    def hook(self) -> str:
        """The session-start hook's command."""
        return self.hooks[0]


class HistoryPreview(NamedTuple):
    """The sessions from before the install: how many, and how much they hold."""

    sessions: int
    bytes: int
    oldest: "date | None"
    newest: "date | None"


class AlreadyThere(Exception):
    """An entry was found that install did not write and that differs from its own."""

    def __init__(self, what: str) -> None:
        super().__init__(f"there is already a different entry: {what}")
        self.what = what


class SettingsUnreadable(Exception):
    """The host's settings file is not valid JSON, so it cannot be changed safely."""

    def __init__(self, path: str) -> None:
        super().__init__(f"{path} is not valid JSON; fix it by hand and try again")
        self.path = path


class HostMissing(Exception):
    """The claude command is not on the path."""

    def __init__(self, detail: str = "the claude command is not on the path") -> None:
        super().__init__(detail)


class _ToolEntry(NamedTuple):
    """A tool entry as `claude mcp get` describes it. Never holds more of a header than ours."""

    scope: str
    kind: str
    address: str
    ours: bool  # whether its Authorization header is exactly the one install writes

    def is_ours_for(self, url: str) -> bool:
        return (
            self.ours
            and self.scope.startswith("User config")
            and self.kind == "http"
            and self.address == url + "/mcp"
        )


class ClaudeCodeAdapter:
    """Install, remove and the session-start hook, for Claude Code on this machine."""

    def __init__(self, say: Callable[[str], None] | None = None) -> None:
        # `say` receives the things worth telling the owner that are not
        # failures. It is never used by the hook, whose output goes to the model.
        self._say = say or _to_stderr

    def install(self, url: str = DEFAULT_URL) -> Installed:
        """Connect Claude Code to the kernel at url. Doing it twice changes nothing."""
        url = url.rstrip("/")
        path = _settings_path()
        settings = _read_settings(path)
        record = _read_record()

        found = _tool_entry()
        if found is None:
            _add_tool_entry(url)
            added = True
        elif found.is_ours_for(url):
            # Already as install would write it. If install did not write it,
            # it stays the owner's, and remove will leave it alone.
            added = record is not None and record.tool_entry
        elif record is not None and record.tool_entry and found.is_ours_for(record.url):
            # Ours from an earlier install to another address: move it.
            _remove_tool_entry()
            _add_tool_entry(url)
            added = True
        else:
            raise AlreadyThere(f"{TOOL_ENTRY} ({found.scope}; {found.kind} {found.address})")

        hooks = _hook_commands()
        changed = False
        for old in record.hooks if record is not None else ():
            if old not in hooks:
                # An earlier install from another Python: its hook would run a stale copy.
                changed = _take_out_hook(settings, old) or changed
        for command in hooks:
            for event, hook in _placements(command):
                if hook not in _hooks_at(settings, event):
                    _put_in_hook(settings, event, hook)
                    changed = True
        if changed:
            _keep_first_copy(path)
            _replace_file(path, _as_text(settings))

        new = Installed(host=_HOST, url=url, hooks=hooks, tool_entry=added)
        if new != record:
            folder = _kit_folder()
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            _replace_file(folder / "installed.json", _as_text(new._asdict()))
        if not os.environ.get(TOKEN_VARIABLE):
            self._say(
                f"{TOKEN_VARIABLE} is not set here. Claude Code needs it in its environment"
                " to reach the kernel."
            )
        return new

    def remove(self) -> bool:
        """Take out what install added. False when nothing was installed."""
        record = _read_record()
        if record is None:
            return False

        path = _settings_path()
        try:
            settings = _read_settings(path)
        except SettingsUnreadable:
            self._say(f"{path} is not valid JSON, so the hook was left in it.")
        else:
            removed = [_take_out_hook(settings, command) for command in record.hooks]
            if any(removed):
                if settings or _first_copy(path).exists():
                    _replace_file(path, _as_text(settings))
                else:
                    # No copy was kept, so there was no file before install:
                    # an empty one is not how things were.
                    path.unlink()
            if any(_mentions(settings, command) for command in record.hooks):
                self._say(f"The hook in {path} has been edited since install, so it was left.")

        if record.tool_entry:
            try:
                found = _tool_entry()
                if found is not None and found.is_ours_for(record.url):
                    _remove_tool_entry()
                elif found is not None:
                    self._say(
                        f"The tool entry {TOOL_ENTRY} has been edited since install,"
                        " so it was left."
                    )
            except HostMissing as problem:
                self._say(f"The tool entry {TOOL_ENTRY} was left: {problem}.")

        (_kit_folder() / "installed.json").unlink(missing_ok=True)
        return True

    def session_start(self, input: str) -> str:
        """The hook itself: what to print at the start of a session.

        Takes what Claude Code hands a session-start hook and returns the
        handover, or one line saying why there is none. It never raises and
        never takes longer than the hook is allowed.
        """
        if not os.environ.get(TOKEN_VARIABLE):
            return _NO_TOKEN
        # The work runs on a second thread so that this one can stop waiting at
        # the limit whatever the work is stuck on: a name lookup, for example,
        # obeys no timeout of ours.
        deadline = time.monotonic() + _HOOK_BUDGET
        result: list[str] = []

        def work() -> None:
            try:
                result.append(_handover(input, deadline))
            except Exception as problem:
                # Only the kind of problem is named: its text is not ours and
                # could hold anything.
                result.append(
                    f"Daimonion: no handover, because the hook failed ({type(problem).__name__})."
                )

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        thread.join(_HOOK_BUDGET)
        return result[0] if result else f"{_UNREACHABLE} in time."

    def send(self, input: str, look_again: bool = True) -> int:
        """The sending hook: send the kernel what is new in a session's own files.

        Takes what Claude Code hands a hook. Understands none of what it
        sends. Returns how many entries the kernel answered for; nothing is
        sent without a token or when the input names no session file.
        """
        token = os.environ.get(TOKEN_VARIABLE)
        try:
            given = _as_object(json.loads(input))
        except ValueError:
            given = None
        if not token or given is None:
            return 0
        session, transcript = given.get("session_id"), given.get("transcript_path")
        if not isinstance(session, str) or not session or not isinstance(transcript, str):
            return 0
        cwd = given.get("cwd")
        return _send(
            token,
            session,
            Path(transcript),
            _place(cwd if isinstance(cwd, str) and cwd else os.getcwd()),
            look_again,
            time.monotonic() + _send_limit(),
        )

    def send_waiting(self) -> int:
        """Send what other sessions on this machine still have unsent.

        Run in the background whenever any session starts: the last lines of
        a session nobody opened again, and whatever waited while the kernel
        could not be reached. Only sessions that already have a note are
        looked at; a session from before the install is history.
        """
        from daimonion_adapter import sending

        token = os.environ.get(TOKEN_VARIABLE)
        if not token:
            return 0
        deadline = time.monotonic() + _send_limit()
        sent = 0
        for path, note in sending.notes(_kit_folder()):
            session, transcript = note.get("session"), Path(cast(str, note["transcript"]))
            if not isinstance(session, str) or time.monotonic() >= deadline:
                continue
            try:
                waiting = note.get("unfinished") is not False or (
                    _last_change(transcript) > path.stat().st_mtime_ns
                )
            except OSError:
                # The session's file is gone: Claude Code removed it, and what
                # was sent of it is all there will be.
                continue
            if waiting:
                place = sending.place_of(note) or _place(_folder_of(transcript))
                sent += _send(token, session, transcript, place, False, deadline)
        return sent

    def history(self, folder: str | None = None, since: "date | None" = None) -> HistoryPreview:
        """What send_history would send: the sessions on this machine that have no note."""
        return _preview(_history(folder, since))

    def send_history(
        self, folder: str | None = None, since: "date | None" = None
    ) -> HistoryPreview:
        """Send the sessions from before the install, oldest first; return what was sent.

        Only ever run by the owner, from the command line. A session sent in
        full has a note and is no longer history, so running it again sends
        only what the kernel does not have.
        """
        from daimonion_adapter import sending

        token = os.environ.get(TOKEN_VARIABLE)
        sent: list[_Old] = []
        if not token:
            return _preview(sent)
        for old in _history(folder, since):
            place = _place(_folder_of(old.transcript))
            # No end to wait for: an old session has stopped growing.
            _send(token, old.session, old.transcript, place, False, time.monotonic() + 3600)
            note = sending.read_note(_kit_folder(), old.session)
            if note is None or note.get("unfinished") is not False:
                # The kernel stopped answering. What is left is sent by the next run.
                self._say("The kernel stopped answering; run the command again for the rest.")
                break
            sent.append(old)
        return _preview(sent)


# The hook's work


def _to_stderr(line: str) -> None:
    print(line, file=sys.stderr)


def _handover(input: str, deadline: float) -> str:
    try:
        given = _as_object(json.loads(input))
    except ValueError:
        given = None
    if given is None:
        return "Daimonion: no handover, because what the host handed the hook could not be read."

    # Imported here so that a session without a token does not pay for it.
    from daimonion_adapter.repository import repository_of

    # Loading the network code takes about as long as git takes to answer, so
    # it is loaded while git is being waited for.
    threading.Thread(target=_load_network_code, daemon=True).start()

    cwd = given.get("cwd")
    folder = os.path.realpath(cwd if isinstance(cwd, str) and cwd else os.getcwd())
    repository = repository_of(folder, min(GIT_SECONDS, deadline - time.monotonic()))
    body = {
        "host": _HOST,
        "host_session": given.get("session_id"),
        "source": given.get("source"),
        "folder": folder,
        "root": repository.root,
        "main_root": repository.main_root,
        "remote": repository.remote,
    }
    seconds = min(KERNEL_SECONDS, deadline - time.monotonic())
    if seconds <= 0:
        return f"{_UNREACHABLE} in time."
    return _ask_kernel(_kernel_url(), json.dumps(body).encode(), seconds)


def _load_network_code() -> None:
    import http.client  # noqa: F401  # pyright: ignore[reportUnusedImport]


def _ask_kernel(url: str, body: bytes, seconds: float) -> str:
    # http.client and not urllib.request: it is what urllib uses underneath and
    # loads in a fraction of the time, which every session start would pay.
    import http.client
    from urllib.parse import urlsplit

    try:
        address = urlsplit(url)
        if address.scheme not in ("http", "https") or not address.hostname:
            return f"{_UNREACHABLE} ({URL_VARIABLE} is not an http address)."
        connection_type = (
            http.client.HTTPSConnection if address.scheme == "https" else http.client.HTTPConnection
        )
        connection = connection_type(address.hostname, address.port, timeout=seconds)
        try:
            connection.request(
                "POST",
                address.path.rstrip("/") + "/hooks/session-start",
                body,
                {
                    "Authorization": "Bearer " + os.environ[TOKEN_VARIABLE],
                    "Content-Type": "application/json",
                },
            )
            answer = connection.getresponse()
            status = answer.status
            content = answer.read(_LARGEST_ANSWER)
        finally:
            connection.close()
    except (OSError, http.client.HTTPException, ValueError):
        return f"{_UNREACHABLE}."

    try:
        said = _as_object(json.loads(content))
    except ValueError:
        said = None
    if status != 200:
        error = said.get("error") if said else None
        if isinstance(error, str) and error.strip():
            # One line, whatever the kernel sent.
            return f"{_UNREACHABLE} ({' '.join(error.split())[:200]})."
        return f"{_UNREACHABLE} (it answered {status})."
    text = said.get("text") if said else None
    if not isinstance(text, str):
        return f"{_UNREACHABLE} (its answer could not be read)."
    return text


# Sending


def _send_limit() -> int:
    from daimonion_adapter.sending import SEND_LIMIT_SECONDS

    return SEND_LIMIT_SECONDS


class _Old(NamedTuple):
    session: str
    transcript: Path
    bytes: int
    started: "datetime"


def _send(
    token: str, session: str, transcript: Path, place: "Place", look_again: bool, deadline: float
) -> int:
    from daimonion_adapter import sending

    target = sending.Target(_kernel_url(), token, _HOST, _VERSION)
    return sending.send_session(
        target,
        _kit_folder(),
        session,
        transcript,
        place,
        lambda: _store_files(session, transcript),
        look_again,
        deadline,
    )


def _store_files(session: str, transcript: Path) -> "list[StoreFile]":
    """A session's store: its own file first, then every file in the folder beside it.

    Claude Code keeps subagents' transcripts and large tool output in a
    folder named like the session file. That layout was seen on disk and is
    not documented, so nothing here depends on what a file is: a subagent's
    transcript is known by where it is and how it is named, and any other
    file is sent whole for the kernel's reader to decide.
    """
    from daimonion_adapter.sending import StoreFile

    files = [StoreFile("transcript", transcript, True, session, None)]
    folder = transcript.with_suffix("")
    if not folder.is_dir():
        return files
    for path in sorted(folder.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        name = path.relative_to(folder).as_posix()
        if name.startswith("subagents/") and name.endswith(".jsonl"):
            # A session of its own: the parent's id and the subagent's, joined.
            child = f"{session}/{name.removesuffix('.jsonl')}"
            files.append(StoreFile(name, path, True, child, session))
        else:
            files.append(StoreFile(name, path, False, session, None))
    return files


def _last_change(transcript: Path) -> int:
    """When a session's store last changed. Raises OSError when its file is gone."""
    newest = transcript.stat().st_mtime_ns
    folder = transcript.with_suffix("")
    if folder.is_dir():
        for path in folder.rglob("*"):
            try:
                newest = max(newest, path.stat().st_mtime_ns)
            except OSError:
                continue
    return newest


def _place(folder: str) -> "Place":
    from daimonion_adapter.repository import repository_of
    from daimonion_adapter.sending import Place

    folder = os.path.realpath(folder)
    repository = repository_of(folder, GIT_SECONDS)
    return Place(folder, repository.root, repository.main_root, repository.remote)


def _folder_of(transcript: Path) -> str:
    """The folder a session was started in, read from its own file.

    The one place the adapter looks inside a session file, and only for
    this: a hook is told the folder, and a session found on disk is not.
    Claude Code writes it on most lines as "cwd". When no line near the top
    has one, the folder is the one the file is in, which is in no repository.
    """
    try:
        with transcript.open("rb") as handle:
            for _ in range(200):
                line = handle.readline(1024 * 1024)
                if not line:
                    break
                try:
                    held = _as_object(json.loads(line))
                except ValueError:
                    continue
                cwd = held.get("cwd") if held else None
                if isinstance(cwd, str) and os.path.isabs(cwd):
                    return cwd
    except OSError:
        pass
    return str(transcript.parent)


def _history(folder: str | None, since: "date | None") -> list[_Old]:
    """The sessions on this machine that have no note, oldest first."""
    from datetime import datetime

    from daimonion_adapter import sending

    projects = _settings_path().parent / "projects"
    if not projects.is_dir():
        raise HostMissing(f"Claude Code keeps no sessions in {projects}")
    within = os.path.realpath(folder) if folder else None
    found: list[_Old] = []
    for transcript in projects.glob("*/*.jsonl"):
        session = transcript.stem
        if sending.read_note(_kit_folder(), session) is not None:
            continue
        try:
            status = transcript.stat()
            size = status.st_size
            beside = transcript.with_suffix("")
            if beside.is_dir():
                size += sum(p.stat().st_size for p in beside.rglob("*") if p.is_file())
        except OSError:
            continue
        # When it was made, where the system records that; otherwise when it last changed.
        started = datetime.fromtimestamp(getattr(status, "st_birthtime", status.st_mtime))
        if since is not None and started.date() < since:
            continue
        if within is not None:
            at = os.path.realpath(_folder_of(transcript))
            if at != within and not at.startswith(within.rstrip(os.sep) + os.sep):
                continue
        found.append(_Old(session, transcript, size, started))
    return sorted(found, key=lambda old: old.started)


def _preview(sessions: list[_Old]) -> HistoryPreview:
    days = [old.started.date() for old in sessions]
    return HistoryPreview(
        len(sessions),
        sum(old.bytes for old in sessions),
        min(days) if days else None,
        max(days) if days else None,
    )


def _kernel_url() -> str:
    url = os.environ.get(URL_VARIABLE)
    if not url:
        record = _read_record()
        url = record.url if record else DEFAULT_URL
    return url.rstrip("/")


# The kit folder


def _kit_folder() -> Path:
    named = os.environ.get(HOME_VARIABLE)
    return Path(named) if named else Path.home() / ".daimonion"


def _read_record() -> Installed | None:
    try:
        held = _as_object(json.loads((_kit_folder() / "installed.json").read_text()))
    except (OSError, ValueError):
        return None
    if held is None:
        return None
    host, url, tool_entry = (held.get(key) for key in ("host", "url", "tool_entry"))
    # A record from before there were sending hooks holds one command, under "hook".
    hooks = held.get("hooks", [held.get("hook")])
    if (
        host != _HOST
        or not isinstance(url, str)
        or not isinstance(hooks, list)
        or not hooks
        or not all(isinstance(hook, str) for hook in cast("list[object]", hooks))
        or not isinstance(tool_entry, bool)
    ):
        return None
    return Installed(
        host=_HOST, url=url, hooks=tuple(cast("list[str]", hooks)), tool_entry=tool_entry
    )


# The host's settings file


def _settings_path() -> Path:
    named = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(named) if named else Path.home() / ".claude") / "settings.json"


def _read_settings(path: Path) -> Json:
    """The settings as they are; empty when there is no file yet."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as problem:
        raise SettingsUnreadable(str(path)) from problem
    try:
        settings = _as_object(json.loads(text))
    except ValueError as problem:
        raise SettingsUnreadable(str(path)) from problem
    # Valid JSON of a shape hooks cannot be added to is just as unsafe to edit.
    if settings is None or any(_hook_groups(settings, event) is None for event in _EVENTS):
        raise SettingsUnreadable(str(path))
    return settings


def _hook_groups(settings: Json, event: str) -> list[object] | None:
    """An event's groups, empty when there are none; None when the shape is not known."""
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        return None
    groups = cast(Json, hooks).get(event, [])
    return cast("list[object]", groups) if isinstance(groups, list) else None


def _placements(command: str) -> list[tuple[str, Json]]:
    """Where a hook command of ours goes: each event, and the hook exactly as written there."""
    if command.endswith(" hook session-start"):
        # The timeout is always written: the host's own default is far too
        # long for something that runs before every session.
        return [("SessionStart", {"type": "command", "command": command, "timeout": HOOK_SECONDS})]
    # Marked to run in the background, so that the session never waits for it.
    background: Json = {"type": "command", "command": command, "async": True}
    if command.endswith(" hook send-waiting"):
        return [("SessionStart", background)]
    if command.endswith(" hook send"):
        return [(event, background) for event in _SENDING_EVENTS]
    return []


def _hooks_in(group: object) -> list[object]:
    held = _as_object(group)
    hooks = held.get("hooks") if held else None
    return cast("list[object]", hooks) if isinstance(hooks, list) else []


def _hooks_at(settings: Json, event: str) -> list[object]:
    """Every hook the settings hold for an event, whichever group it is in."""
    return [hook for group in _hook_groups(settings, event) or [] for hook in _hooks_in(group)]


def _mentions(settings: Json, command: str) -> bool:
    """Whether some hook still runs the command, though no longer exactly as install wrote it."""
    return any(
        (_as_object(hook) or {}).get("command") == command
        for event in _EVENTS
        for hook in _hooks_at(settings, event)
    )


def _put_in_hook(settings: Json, event: str, hook: Json) -> None:
    # A group of its own with no matcher, so that it runs every time and the
    # owner's groups are not touched.
    hooks = cast(Json, settings.setdefault("hooks", {}))
    groups = cast("list[object]", hooks.setdefault(event, []))
    groups.append({"hooks": [hook]})


def _take_out_hook(settings: Json, command: str) -> bool:
    """Remove the hook where it is exactly as install wrote it. True if anything was removed."""
    removed = False
    for event, ours in _placements(command):
        groups = _hook_groups(settings, event) or []
        here = False
        for group in list(groups):
            held = _hooks_in(group)
            if ours not in held:
                continue
            held[:] = [hook for hook in held if hook != ours]
            here = True
            if not held:
                groups.remove(group)
        if here:
            removed = True
            # Whatever the removal left empty goes too, so the file ends as it began.
            hooks = cast(Json, settings["hooks"])
            if not groups:
                del hooks[event]
            if not hooks:
                del settings["hooks"]
    return removed


def _first_copy(path: Path) -> Path:
    return path.with_name(path.name + ".before-daimonion")


def _keep_first_copy(path: Path) -> None:
    import shutil

    copy = _first_copy(path)
    if path.exists() and not copy.exists():
        shutil.copy2(path, copy)


def _as_text(value: object) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def _replace_file(path: Path, text: str) -> None:
    """Put text at path in one step: a failure part-way leaves the old file whole."""
    # Where the file is a link (settings kept in a dotfiles folder, say), the
    # file it points to is replaced and the link stays.
    import shutil
    import tempfile

    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        if path.exists():
            shutil.copymode(path, name)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


# The host's own command


def _hook_commands() -> tuple[str, ...]:
    # The full path of the Python this adapter is installed in, so the command
    # works from any folder and whatever the shell's PATH is. -I keeps the
    # session's folder off Python's import path: without it a file named
    # json.py in some project would be run in place of the real one.
    import shlex

    run = f"{shlex.quote(sys.executable)} -I -m daimonion_adapter hook "
    return (run + "session-start", run + "send", run + "send-waiting")


def _claude(*arguments: str) -> "subprocess.CompletedProcess[str]":
    home = Path.home()
    try:
        return subprocess.run(
            ["claude", *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_CLAUDE_SECONDS,
            # From the home folder, so that an entry of the same name that
            # belongs to one project is not mistaken for the owner's.
            cwd=home if home.is_dir() else None,
        )
    except FileNotFoundError as problem:
        raise HostMissing() from problem
    except (OSError, subprocess.SubprocessError) as problem:
        raise HostMissing(
            f"`claude {' '.join(arguments[:2])}` could not be run ({type(problem).__name__})"
        ) from problem


def _tool_entry() -> _ToolEntry | None:
    """The tool entry named TOOL_ENTRY as the host describes it, or None when there is none."""
    done = _claude("mcp", "get", TOOL_ENTRY)
    if done.returncode != 0:
        return None
    fields: dict[str, str] = {}
    for line in done.stdout.splitlines():
        key, colon, value = line.strip().partition(":")
        if colon:
            fields.setdefault(key, value.strip())
    return _ToolEntry(
        scope=fields.get("Scope", "unknown scope"),
        kind=fields.get("Type", "unknown type"),
        address=fields.get("URL") or fields.get("Command", "unknown address"),
        # Only compared, never kept: a hand-written entry may hold a real token here.
        ours=fields.get("Authorization") == _AUTHORIZATION,
    )


def _add_tool_entry(url: str) -> None:
    done = _claude(
        "mcp", "add", "--transport", "http", "--scope", "user", TOOL_ENTRY, url + "/mcp",
        "--header", "Authorization: " + _AUTHORIZATION,
    )  # fmt: skip
    if done.returncode != 0:
        raise HostMissing(f"`claude mcp add` failed with status {done.returncode}")


def _remove_tool_entry() -> None:
    done = _claude("mcp", "remove", "--scope", "user", TOOL_ENTRY)
    if done.returncode != 0:
        raise HostMissing(f"`claude mcp remove` failed with status {done.returncode}")


def _as_object(value: object) -> Json | None:
    """The value as a JSON object, or None when it is anything else."""
    return cast(Json, value) if isinstance(value, dict) else None
