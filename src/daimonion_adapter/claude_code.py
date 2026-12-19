"""The host adapter for Claude Code.

Written from spec/adapter.hhhop.

Install connects Claude Code to the kernel in two places. The tool entry (how
Claude Code reaches the kernel's tools) goes in through Claude Code's own
`claude mcp` command, because the file it lives in is one Claude Code rewrites
while it runs. The session-start hook goes into settings.json, which is the
owner's file to edit, so it is changed with care: only our one hook is added or
taken out, and the file is replaced in a single step.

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
from typing import NamedTuple, cast

TOKEN_VARIABLE = "DAIMONION_TOKEN"  # the machine's token; read from the environment, kept nowhere
URL_VARIABLE = "DAIMONION_URL"  # the kernel's address; wins over the one install recorded
HOME_VARIABLE = "DAIMONION_HOME"  # the kit's folder; ~/.daimonion unless set
DEFAULT_URL = "http://localhost:8787"
TOOL_ENTRY = "daimonion"  # the name of the tool entry in the host
HOOK_SECONDS = 5  # the whole hook, from start to exit
GIT_SECONDS = 2  # each question put to git
KERNEL_SECONDS = 3  # the request to the kernel

_HOST = "claude-code"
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
    hook: str  # the hook command, exactly as written into the host's settings
    tool_entry: bool  # whether install added the tool entry itself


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

        hook = _hook_command()
        changed = False
        if record is not None and record.hook != hook:
            # An earlier install from another Python: its hook would run a stale copy.
            changed = _take_out_hook(settings, record.hook)
        if not _has_hook(settings, hook):
            _put_in_hook(settings, hook)
            changed = True
        if changed:
            _keep_first_copy(path)
            _replace_file(path, _as_text(settings))

        new = Installed(host=_HOST, url=url, hook=hook, tool_entry=added)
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
            if _take_out_hook(settings, record.hook):
                if settings or _first_copy(path).exists():
                    _replace_file(path, _as_text(settings))
                else:
                    # No copy was kept, so there was no file before install:
                    # an empty one is not how things were.
                    path.unlink()
            elif _mentions(settings, record.hook):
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
    host, url, hook, tool_entry = (held.get(key) for key in ("host", "url", "hook", "tool_entry"))
    if (
        host != _HOST
        or not isinstance(url, str)
        or not isinstance(hook, str)
        or not isinstance(tool_entry, bool)
    ):
        return None
    return Installed(host=_HOST, url=url, hook=hook, tool_entry=tool_entry)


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
    if settings is None or _hook_groups(settings) is None:
        raise SettingsUnreadable(str(path))
    return settings


def _hook_groups(settings: Json) -> list[object] | None:
    """The session-start groups, empty when there are none; None when the shape is not known."""
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        return None
    groups = cast(Json, hooks).get("SessionStart", [])
    return cast("list[object]", groups) if isinstance(groups, list) else None


def _our_hook(command: str) -> Json:
    # The timeout is always written: the host's own default is far too long for
    # something that runs before every session.
    return {"type": "command", "command": command, "timeout": HOOK_SECONDS}


def _hooks_in(group: object) -> list[object]:
    held = _as_object(group)
    hooks = held.get("hooks") if held else None
    return cast("list[object]", hooks) if isinstance(hooks, list) else []


def _has_hook(settings: Json, command: str) -> bool:
    ours = _our_hook(command)
    return any(hook == ours for group in _hook_groups(settings) or [] for hook in _hooks_in(group))


def _mentions(settings: Json, command: str) -> bool:
    """Whether some hook still runs the command, though no longer exactly as install wrote it."""
    return any(
        (_as_object(hook) or {}).get("command") == command
        for group in _hook_groups(settings) or []
        for hook in _hooks_in(group)
    )


def _put_in_hook(settings: Json, command: str) -> None:
    # A group of its own with no matcher, so that it runs however the session
    # starts and the owner's groups are not touched.
    hooks = cast(Json, settings.setdefault("hooks", {}))
    groups = cast("list[object]", hooks.setdefault("SessionStart", []))
    groups.append({"hooks": [_our_hook(command)]})


def _take_out_hook(settings: Json, command: str) -> bool:
    """Remove the hook where it is exactly as install wrote it. True if anything was removed."""
    ours = _our_hook(command)
    groups = _hook_groups(settings) or []
    removed = False
    for group in list(groups):
        held = _hooks_in(group)
        if ours not in held:
            continue
        held[:] = [hook for hook in held if hook != ours]
        removed = True
        if not held:
            groups.remove(group)
    if removed:
        # Whatever the removal left empty goes too, so the file ends as it began.
        hooks = cast(Json, settings["hooks"])
        if not groups:
            del hooks["SessionStart"]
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


def _hook_command() -> str:
    # The full path of the Python this adapter is installed in, so the command
    # works from any folder and whatever the shell's PATH is. -I keeps the
    # session's folder off Python's import path: without it a file named
    # json.py in some project would be run in place of the real one.
    import shlex

    return f"{shlex.quote(sys.executable)} -I -m daimonion_adapter hook session-start"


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
