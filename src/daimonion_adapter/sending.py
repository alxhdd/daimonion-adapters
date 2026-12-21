"""Sending a session's own store to the kernel, raw.

Written from spec/adapter.hhhop.

The outside agent's own files are the outbox. Nothing of a transcript is
copied on the machine: entries go from those files to the kernel, and the kit
folder keeps one small note per session saying how far the kernel has each
file. What is sent is never parsed, trimmed or replaced here; the kernel has
a reader for each outside agent and makes sense of it there.

A note names an entry, never a place in bytes: an outside agent may compress
or rewrite its files. The byte offset kept beside it is only a shortcut, used
when the entry is still found there and ignored otherwise.

The note is written after the kernel has answered for the entries, in one
step. A crash before that leaves the note behind the kernel, never ahead of
it: the entries are then sent again, and the kernel ignores what it has.
"""

import hashlib
import json
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO, NamedTuple, cast

SEND_SECONDS = 30  # one delivery to the kernel
LOOK_AGAIN_SECONDS = 3  # how long a send waits before looking for more
SEND_LIMIT_SECONDS = 600  # the whole of one send, looking again included
DELIVERY_BYTES = 4 * 1024 * 1024  # the most one delivery carries; well under what the kernel takes
ENTRY_BYTES = 8 * 1024 * 1024  # a single entry larger than this is not sent: its size is

Json = dict[str, object]


class Target(NamedTuple):
    """Where to send, and as whom."""

    url: str  # the kernel's address
    token: str  # the machine's token; only ever held in memory
    host: str  # the outside agent's name, for example claude-code
    adapter: str  # the adapter's own version


class Place(NamedTuple):
    """Where a session was started. Any user name or password is already out of the remote."""

    folder: str
    root: str | None
    main_root: str | None
    remote: str | None


class StoreFile(NamedTuple):
    """One file of a session's store."""

    # What the note and the kernel know it by: 'transcript' for the session
    # file itself, otherwise its path below the session's own folder.
    name: str
    path: Path
    # A file that grows by lines is sent line by line; any other is sent
    # whole, once it has stopped changing.
    by_lines: bool
    # The outside agent's id for the session its entries belong to. A
    # subagent's transcript is a session of its own.
    session: str
    parent: str | None


class _Look(NamedTuple):
    sent: int  # entries the kernel answered for
    reached: bool  # False when a delivery was not answered with 200
    unsettled: bool  # a file is still being written, so there may be more


def send_session(
    target: Target,
    kit: Path,
    session: str,
    transcript: Path,
    place: Place,
    files: Callable[[], list[StoreFile]],
    look_again: bool,
    deadline: float,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Send every entry of a session's store that comes after its note.

    Returns how many entries the kernel answered for. Two sends for one
    session never run at once: the second leaves a mark and the work to the
    first, which looks again before it stops.

    With `look_again`, which is how a hook sends, a look is followed by
    another after LOOK_AGAIN_SECONDS until one finds nothing new: the outside
    agent's file may lag behind what just happened. Without it, which is how
    a session that is not running is sent, one look is the whole send.
    """
    notes = kit / "sent"
    notes.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = _file_name(session)
    mark = notes / (name + ".again")
    total = 0
    while True:
        lock = _lock(notes / (name + ".lock"))
        if lock is None:
            # Somebody is sending this session. Tell them there is more.
            mark.touch()
            return total
        try:
            first = True
            while True:
                mark.unlink(missing_ok=True)
                note = read_note(kit, session) or {}
                if note.get("transcript") != str(transcript) or "files" not in note:
                    # Written before anything is sent, with no entry marked:
                    # it is how a later session start knows this one exists.
                    note = _new_note(session, transcript, place, note)
                    write_note(kit, session, note)
                look = _look(target, kit, session, note, place, files())
                total += look.sent
                if not look.reached or time.monotonic() >= deadline:
                    return total
                # Without `look_again` one look is the whole send, unless a
                # file was caught while it was still being written.
                more = look_again and (first or look.sent > 0)
                if not (more or look.unsettled or mark.exists()):
                    break
                first = False
                sleep(LOOK_AGAIN_SECONDS)
        finally:
            _unlock(lock)
        # A send that found the lock taken in the moment between the last
        # look and the unlock left its mark for nobody. Pick it up.
        if not mark.exists():
            return total


def _look(
    target: Target, kit: Path, session: str, note: Json, place: Place, files: list[StoreFile]
) -> _Look:
    """Send what is new in each file once. The session's own file goes first."""
    held = cast("dict[str, Json]", note["files"])
    sent, unsettled = 0, False
    for file in files:
        before = held.get(file.name)
        try:
            batches = _new_lines(file, before) if file.by_lines else _whole_file(file, before)
            for entries, after in batches:
                if entries is None:
                    unsettled = True
                    continue
                if entries and not _deliver(target, place, file, entries):
                    if note.get("unfinished") is not True:
                        note["unfinished"] = True
                        write_note(kit, session, note)
                    return _Look(sent, False, unsettled)
                sent += len(entries)
                # Only now, past entries the kernel has answered for.
                held[file.name] = after
                write_note(kit, session, note)
        except OSError:
            # A file that vanished or cannot be read is looked at again next time.
            continue
    if note.get("unfinished") is not False:
        note["unfinished"] = False
        write_note(kit, session, note)
    return _Look(sent, True, unsettled)


# The outside agent's files


def _key(text: bytes) -> str:
    return hashlib.sha256(text).hexdigest()


def _entry(name: str, position: int, content: bytes) -> Json:
    """One raw entry, as the kernel takes it. The content is not looked into."""
    if len(content) > ENTRY_BYTES:
        return {
            "file": name, "position": position, "key": _key(content), "raw": None,
            "size": len(content),
        }  # fmt: skip
    # Bytes that are not text cannot travel as JSON; they are marked, not dropped.
    text = content.decode(errors="replace")
    return {
        "file": name, "position": position, "key": _key(text.encode()), "raw": text,
        "size": len(content),
    }  # fmt: skip


def _new_lines(file: StoreFile, noted: Json | None) -> Iterator[tuple[list[Json] | None, Json]]:
    """The whole lines after the note, in batches, each with the note that follows it."""
    with file.path.open("rb") as handle:
        position = _resume(handle, noted)
        entries: list[Json] = []
        carried = 0
        after: Json = noted or {}
        while True:
            start = handle.tell()
            line = handle.readline()
            if not line.endswith(b"\n"):
                # The end, or a line still being written: only whole lines are sent.
                break
            entry = _entry("transcript", position, line[:-1])
            after = {"position": position, "key": entry["key"], "offset": start}
            entries.append(entry)
            carried += len(line)
            position += 1
            if carried >= DELIVERY_BYTES:
                yield entries, after
                entries, carried = [], 0
        if entries:
            yield entries, after


def _resume(file: BinaryIO, noted: Json | None) -> int:
    """Put the file at the first line the kernel does not have; return that line's place.

    When the entry the note names is no longer where the note says, the file
    was rewritten: start again from the top, and the kernel ignores what it has.
    """
    if not noted:
        return 0
    position, key, offset = noted.get("position"), noted.get("key"), noted.get("offset")
    if not isinstance(position, int) or not isinstance(key, str):
        return 0

    def is_noted(line: bytes) -> bool:
        return line.endswith(b"\n") and _entry("", 0, line[:-1])["key"] == key

    if isinstance(offset, int):
        file.seek(offset)
        if is_noted(file.readline()):
            return position + 1
    file.seek(0)
    for place in range(position + 1):
        line = file.readline()
        if not line:
            break
        if place == position and is_noted(line):
            return position + 1
    file.seek(0)
    return 0


def _whole_file(file: StoreFile, noted: Json | None) -> Iterator[tuple[list[Json] | None, Json]]:
    """The file as one entry, unless the kernel has it as it is or it is still changing."""
    status = file.path.stat()
    seen = {"size": status.st_size, "changed": status.st_mtime_ns}
    if noted and all(noted.get(name) == value for name, value in seen.items()):
        return
    if time.time() - status.st_mtime < LOOK_AGAIN_SECONDS:
        yield None, noted or {}
        return
    if status.st_size > ENTRY_BYTES:
        digest = hashlib.sha256()
        with file.path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
        entry: Json = {
            "file": file.name, "position": 0, "key": digest.hexdigest(), "raw": None,
            "size": status.st_size,
        }  # fmt: skip
    else:
        entry = _entry(file.name, 0, file.path.read_bytes())
    after: Json = {"position": 0, "key": entry["key"], **seen}
    if noted and noted.get("key") == entry["key"]:
        # Touched, not changed: nothing to send, and the note learns the new time.
        yield [], after
        return
    yield [entry], after


# The kernel


def _deliver(target: Target, place: Place, file: StoreFile, entries: list[Json]) -> bool:
    """Send one delivery. True only when the kernel answered 200."""
    body: Json = {
        "host": target.host,
        "adapter": target.adapter,
        "host_session": file.session,
        "parent_host_session": file.parent,
        "folder": place.folder,
        "root": place.root,
        "main_root": place.main_root,
        "remote": place.remote,
        "entries": entries,
    }
    status = _post(target, body)
    if status == 413 and len(entries) == 1 and entries[0]["raw"] is not None:
        # One entry that is too much for the kernel once written as JSON: its size goes instead.
        body["entries"] = [{**entries[0], "raw": None}]
        status = _post(target, body)
    return status == 200


def _post(target: Target, body: Json) -> int | None:
    """The status the kernel answered with, or None when it could not be reached."""
    import http.client
    from urllib.parse import urlsplit

    try:
        address = urlsplit(target.url)
        if address.scheme not in ("http", "https") or not address.hostname:
            return None
        connection_type = (
            http.client.HTTPSConnection if address.scheme == "https" else http.client.HTTPConnection
        )
        connection = connection_type(address.hostname, address.port, timeout=SEND_SECONDS)
        try:
            connection.request(
                "POST",
                address.path.rstrip("/") + "/hooks/transcript",
                # Not escaped to ASCII: that would make other alphabets six times the size.
                json.dumps(body, ensure_ascii=False).encode(errors="replace"),
                {
                    "Authorization": "Bearer " + target.token,
                    "Content-Type": "application/json",
                },
            )
            answer = connection.getresponse()
            answer.read()
            return answer.status
        finally:
            connection.close()
    except (OSError, http.client.HTTPException, ValueError):
        return None


# The notes


def _file_name(session: str) -> str:
    """A name for the session's note that is safe as a file name."""
    if session and all(character.isalnum() or character in "-_" for character in session):
        return session
    return "s-" + hashlib.sha256(session.encode()).hexdigest()[:32]


def _new_note(session: str, transcript: Path, place: Place, old: Json) -> Json:
    files = old.get("files") if old.get("transcript") == str(transcript) else None
    return {
        "session": session,
        "transcript": str(transcript),
        "place": place._asdict(),
        "files": files if isinstance(files, dict) else {},
        # True until a look has gone through every file with the kernel
        # answering: what a later session start goes by to try again.
        "unfinished": True,
    }


def read_note(kit: Path, session: str) -> Json | None:
    try:
        held = json.loads((kit / "sent" / (_file_name(session) + ".json")).read_text())
    except (OSError, ValueError):
        return None
    return cast(Json, held) if isinstance(held, dict) else None


def notes(kit: Path) -> list[tuple[Path, Json]]:
    """Every session's note, with the file it is kept in."""
    found: list[tuple[Path, Json]] = []
    try:
        paths = sorted((kit / "sent").glob("*.json"))
    except OSError:
        return found
    for path in paths:
        try:
            held = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(held, dict) and isinstance(cast(Json, held).get("transcript"), str):
            found.append((path, cast(Json, held)))
    return found


def place_of(note: Json) -> Place | None:
    held = note.get("place")
    if not isinstance(held, dict):
        return None
    place = cast(Json, held)
    folder = place.get("folder")
    if not isinstance(folder, str):
        return None

    def text(name: str) -> str | None:
        value = place.get(name)
        return value if isinstance(value, str) else None

    return Place(folder, text("root"), text("main_root"), text("remote"))


def write_note(kit: Path, session: str, note: Json) -> None:
    """Put the note in place in one step, so that a crash never leaves half of one."""
    import tempfile

    folder = kit / "sent"
    path = folder / (_file_name(session) + ".json")
    handle, name = tempfile.mkstemp(dir=folder, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(json.dumps(note, ensure_ascii=False))
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


# One send per session


def _lock(path: Path) -> int | None:
    """Take the session's lock, or None when another send holds it.

    The lock is the system's own, on an open file, so it is let go when the
    process ends however it ends. Where the system has none, every send
    goes ahead: the kernel ignores what it is sent twice.
    """
    handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        import fcntl
    except ImportError:
        return handle
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(handle)
        return None
    return handle


def _unlock(handle: int) -> None:
    os.close(handle)
