"""The sending hooks: a session's own files go to the kernel, raw, and a note says how far.

Every session here is made up. The lines only look like JSON because the
adapter must not care: it sends what it finds and understands none of it.
"""

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeKernel, Machine, git
from daimonion_adapter import sending
from daimonion_adapter.claude_code import ClaudeCodeAdapter, HistoryPreview, HostMissing
from daimonion_adapter.cli import main
from daimonion_adapter.sending import Place, StoreFile, Target

TOKEN = "dmn_made-up-token-for-the-tests"


class Session:
    """A made-up session in the layout Claude Code keeps: a file, and a folder beside it."""

    def __init__(self, machine: Machine, id: str = "abc", folder: Path | None = None) -> None:
        self.id = id
        self.cwd = folder or machine.home
        self.file = machine.claude_folder / "projects" / "-made-up-project" / f"{id}.jsonl"
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.beside = self.file.with_suffix("")
        self.note = machine.kit / "sent" / f"{id}.json"
        self.written = 0

    def write(self, count: int) -> list[str]:
        """Add whole lines to the session file, and return them."""
        lines = [
            json.dumps({"n": self.written + n, "cwd": str(self.cwd), "said": f"line é {n}"})
            for n in range(count)
        ]
        with self.file.open("a") as file:
            file.write("".join(line + "\n" for line in lines))
        self.written += count
        return lines

    def put(self, name: str, text: str, settled: bool = True) -> None:
        """Put a file in the folder beside the session file."""
        path = self.beside / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if settled:
            long_ago = time.time() - 60
            os.utime(path, (long_ago, long_ago))

    @property
    def input(self) -> str:
        """What Claude Code hands a hook of this session."""
        return json.dumps(
            {
                "session_id": self.id,
                "transcript_path": str(self.file),
                "cwd": str(self.cwd),
                "hook_event_name": "Stop",
            }
        )

    def noted(self) -> dict[str, Any]:
        return json.loads(self.note.read_text())


def key(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def sent(kernel: FakeKernel) -> list[dict[str, Any]]:
    """Every delivery the kernel received, in order."""
    assert all(request["path"] == "/hooks/transcript" for request in kernel.requests)
    assert all(request["authorization"] == f"Bearer {TOKEN}" for request in kernel.requests)
    return [request["body"] for request in kernel.requests]


def raws(kernel: FakeKernel, host_session: str = "abc", file: str = "transcript") -> list[str]:
    return [
        entry["raw"]
        for body in sent(kernel)
        if body["host_session"] == host_session
        for entry in body["entries"]
        if entry["file"] == file
    ]


@pytest.fixture
def connected(machine: Machine, kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch) -> FakeKernel:
    monkeypatch.setenv("DAIMONION_TOKEN", TOKEN)
    monkeypatch.setenv("DAIMONION_URL", kernel.url)
    kernel.answer = b'{"session": "s-1", "stored": 1, "already": 0}'
    return kernel


@pytest.fixture
def adapter() -> ClaudeCodeAdapter:
    return ClaudeCodeAdapter(say=lambda line: None)


def test_a_send_delivers_only_what_is_new_and_the_note_names_the_last_entry(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter
) -> None:
    session = Session(machine)
    first = session.write(10)

    assert adapter.send(session.input, look_again=False) == 10
    (delivery,) = sent(connected)
    assert delivery["host"] == "claude-code" and delivery["host_session"] == "abc"
    assert delivery["parent_host_session"] is None
    assert delivery["folder"] == os.path.realpath(session.cwd)
    assert (delivery["root"], delivery["main_root"], delivery["remote"]) == (None, None, None)
    # Exactly the lines, each with its place, its own id and its size.
    assert delivery["entries"] == [
        {
            "file": "transcript",
            "position": place,
            "key": key(line),
            "raw": line,
            "size": len(line.encode()),
        }
        for place, line in enumerate(first)
    ]
    noted = session.noted()["files"]["transcript"]
    assert (noted["position"], noted["key"]) == (9, key(first[9]))

    more = session.write(2)
    assert adapter.send(session.input, look_again=False) == 2
    assert [entry["raw"] for entry in sent(connected)[1]["entries"]] == more
    assert [entry["position"] for entry in sent(connected)[1]["entries"]] == [10, 11]
    assert session.noted()["files"]["transcript"]["position"] == 11

    # Nothing new: nothing is sent, and the kernel is not asked.
    assert adapter.send(session.input, look_again=False) == 0
    assert len(connected.requests) == 2


def test_nothing_of_a_transcript_is_copied_on_the_machine(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter
) -> None:
    session = Session(machine)
    session.write(5)
    session.put("tool-results/bmadeup.txt", "a made-up output that is nobody's business")
    adapter.send(session.input, look_again=False)

    kept = [path for path in machine.kit.rglob("*") if path.is_file()]
    assert sorted(path.name for path in kept) == ["abc.json", "abc.lock"]
    everything = "".join(path.read_text() for path in kept)
    assert "line é" not in everything and "nobody's business" not in everything
    assert TOKEN not in everything


def test_a_line_still_being_written_waits_until_it_is_whole(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter
) -> None:
    session = Session(machine)
    whole = session.write(2)
    with session.file.open("a") as file:
        file.write('{"half": "a li')
    assert adapter.send(session.input, look_again=False) == 2
    with session.file.open("a") as file:
        file.write('ne"}\n')
    assert adapter.send(session.input, look_again=False) == 1
    assert raws(connected) == [*whole, '{"half": "a line"}']


def test_with_the_kernel_unreachable_nothing_is_lost(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter
) -> None:
    session = Session(machine)
    lines = session.write(4)
    session.put("tool-results/bmadeup.txt", "made-up output")

    connected.status = 503
    assert adapter.send(session.input, look_again=False) == 0
    # The note names the session and marks no entry as sent.
    assert session.noted()["files"] == {}
    connected.requests.clear()

    # Later, with the kernel back and another session starting: the whole of it.
    connected.status = 200
    assert adapter.send_waiting() == 5
    assert raws(connected) == lines
    assert raws(connected, file="tool-results/bmadeup.txt") == ["made-up output"]
    assert session.noted()["files"]["transcript"]["position"] == 3

    # And once it is delivered, a session start has nothing left to send.
    connected.requests.clear()
    assert adapter.send_waiting() == 0
    assert connected.requests == []


def test_no_kernel_listening_leaves_the_note_where_it_was(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter, monkeypatch: Any
) -> None:
    session = Session(machine)
    session.write(3)
    adapter.send(session.input, look_again=False)
    before = session.noted()["files"]

    later = session.write(2)
    monkeypatch.setenv("DAIMONION_URL", "http://127.0.0.1:1")
    assert adapter.send(session.input, look_again=False) == 0
    assert session.noted()["files"] == before

    monkeypatch.setenv("DAIMONION_URL", connected.url)
    assert adapter.send(session.input, look_again=False) == 2
    assert raws(connected)[3:] == later


def test_the_last_lines_of_a_session_arrive_when_another_session_starts(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter
) -> None:
    session = Session(machine)
    session.write(3)
    adapter.send(session.input, look_again=False)
    # Written after the session's last hook fired: nothing in that session sends them.
    last = session.write(2)
    soon = time.time() + 5
    os.utime(session.file, (soon, soon))

    assert adapter.send_waiting() == 2
    assert raws(connected)[3:] == last
    # A session without a note is history, and a session start leaves it alone.
    Session(machine, "from-before").write(3)
    assert adapter.send_waiting() == 0
    assert raws(connected, "from-before") == []


def test_a_send_looks_again_until_nothing_is_new(machine: Machine, connected: FakeKernel) -> None:
    session = Session(machine)
    session.write(2)
    waits: list[float] = []

    def wait(seconds: float) -> None:
        # The outside agent's file lags: more arrives while the send waits.
        waits.append(seconds)
        if len(waits) <= 2:
            session.write(1)

    delivered = sending.send_session(
        Target(connected.url, TOKEN, "claude-code", "test"),
        machine.kit,
        session.id,
        session.file,
        Place(str(session.cwd), None, None, None),
        lambda: [StoreFile("transcript", session.file, True, session.id, None)],
        True,
        time.monotonic() + 60,
        wait,
    )
    assert delivered == 4 and len(raws(connected)) == 4
    # Two looks found something; the third found nothing and ended the send.
    assert waits == [3, 3, 3]


def test_a_second_send_for_a_session_leaves_the_work_to_the_first(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter
) -> None:
    import fcntl

    session = Session(machine)
    session.write(2)
    (machine.kit / "sent").mkdir(parents=True)
    held = os.open(machine.kit / "sent" / "abc.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        assert adapter.send(session.input, look_again=False) == 0
        assert connected.requests == []
        # It left a mark, so that the send under way looks again before it stops.
        assert (machine.kit / "sent" / "abc.again").exists()
    finally:
        os.close(held)
    assert adapter.send(session.input, look_again=False) == 2


def test_the_files_beside_a_session_are_sent_whole_and_a_subagent_as_its_own_session(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter
) -> None:
    session = Session(machine)
    session.write(2)
    session.put("tool-results/bmadeup.txt", "made-up\noutput\n")
    session.put("subagents/agent-a1.meta.json", '{"agentType": "made-up"}')
    session.put("subagents/agent-a1.jsonl", '{"n": 1}\n{"n": 2}\n')
    session.put("subagents/workflows/wf_1/agent-a2.jsonl", '{"n": 3}\n')

    assert adapter.send(session.input, look_again=False) == 7
    deliveries = sent(connected)
    # The session's own file goes first.
    assert [entry["file"] for entry in deliveries[0]["entries"]] == ["transcript"] * 2
    assert raws(connected, file="tool-results/bmadeup.txt") == ["made-up\noutput\n"]
    assert raws(connected, file="subagents/agent-a1.meta.json") == ['{"agentType": "made-up"}']
    # A subagent's transcript: the parent's id and its own, joined, naming its parent.
    assert raws(connected, "abc/subagents/agent-a1") == ['{"n": 1}', '{"n": 2}']
    assert raws(connected, "abc/subagents/workflows/wf_1/agent-a2") == ['{"n": 3}']
    children = [body for body in deliveries if body["host_session"] != "abc"]
    assert {body["parent_host_session"] for body in children} == {"abc"}
    assert {body["parent_host_session"] for body in deliveries} == {"abc", None}

    # Sent once: a file that did not change is not sent again, one that did is.
    assert adapter.send(session.input, look_again=False) == 0
    session.put("subagents/agent-a1.meta.json", '{"agentType": "made-up", "finished": true}')
    assert adapter.send(session.input, look_again=False) == 1
    assert len(raws(connected, file="subagents/agent-a1.meta.json")) == 2


def test_a_file_still_changing_is_sent_once_it_has_stopped(
    machine: Machine, connected: FakeKernel
) -> None:
    session = Session(machine)
    session.write(1)
    session.put("tool-results/bmadeup.txt", "half of the out", settled=False)
    looks: list[int] = []

    def wait(seconds: float) -> None:
        looks.append(len(raws(connected, file="tool-results/bmadeup.txt")))
        session.put("tool-results/bmadeup.txt", "half of the output, and the rest")

    files = [
        StoreFile("transcript", session.file, True, "abc", None),
        StoreFile(
            "tool-results/bmadeup.txt",
            session.beside / "tool-results/bmadeup.txt",
            False,
            "abc",
            None,
        ),
    ]
    sending.send_session(
        Target(connected.url, TOKEN, "claude-code", "test"),
        machine.kit,
        "abc",
        session.file,
        Place(str(session.cwd), None, None, None),
        lambda: files,
        False,
        time.monotonic() + 60,
        wait,
    )
    # Not sent while it was changing; sent whole afterwards.
    assert looks[0] == 0
    assert raws(connected, file="tool-results/bmadeup.txt") == ["half of the output, and the rest"]


def test_a_file_that_was_rewritten_is_sent_again_from_the_top(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter
) -> None:
    session = Session(machine)
    session.write(5)
    adapter.send(session.input, look_again=False)

    # Rewritten by the outside agent: the entry the note names is gone.
    session.file.unlink()
    session.written = 100
    rewritten = session.write(3)
    assert adapter.send(session.input, look_again=False) == 3
    assert raws(connected)[5:] == rewritten
    assert session.noted()["files"]["transcript"]["position"] == 2

    # A note whose shortcut is wrong still finds its entry by counting lines.
    note = session.noted()
    note["files"]["transcript"]["offset"] = 1
    session.note.write_text(json.dumps(note))
    more = session.write(1)
    assert adapter.send(session.input, look_again=False) == 1
    assert raws(connected)[8:] == more


def test_deliveries_are_limited_and_an_entry_too_large_is_sent_as_its_size(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sending, "DELIVERY_BYTES", 200)
    monkeypatch.setattr(sending, "ENTRY_BYTES", 300)
    session = Session(machine)
    lines = session.write(6)
    large = "x" * 400
    with session.file.open("a") as file:
        file.write(large + "\n")
    session.put("tool-results/bmadeup.txt", "y" * 500)

    assert adapter.send(session.input, look_again=False) == 8
    transcript = [body for body in sent(connected) if body["entries"][0]["file"] == "transcript"]
    assert len(transcript) > 1
    assert raws(connected) == [*lines, None]
    too_large = transcript[-1]["entries"][-1]
    assert (too_large["size"], too_large["key"]) == (400, key(large))
    (output,) = [
        entry
        for body in sent(connected)
        for entry in body["entries"]
        if entry["file"] != "transcript"
    ]
    assert (output["raw"], output["size"], output["key"]) == (None, 500, key("y" * 500))


def test_bytes_that_are_not_text_are_marked_and_the_key_is_of_what_is_sent(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter
) -> None:
    session = Session(machine)
    session.file.write_bytes(b'{"said": "caf\xff"}\n')
    assert adapter.send(session.input, look_again=False) == 1
    (entry,) = sent(connected)[0]["entries"]
    assert entry["raw"] == '{"said": "caf\ufffd"}' and entry["key"] == key(entry["raw"])
    assert entry["size"] == 16


def test_a_session_in_a_repository_is_sent_with_its_place_and_no_credentials(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter, repository: Path
) -> None:
    git(repository, "remote", "add", "origin", "https://someone:s3cret@example.org/me/shop.git")
    session = Session(machine, folder=repository)
    session.write(1)
    adapter.send(session.input, look_again=False)

    (delivery,) = sent(connected)
    assert delivery["root"] == delivery["main_root"] == str(repository)
    assert delivery["remote"] == "https://example.org/me/shop.git"
    assert "s3cret" not in json.dumps(connected.requests) + session.note.read_text()


@pytest.mark.parametrize(
    "given",
    [
        "",
        "not json",
        "[]",
        "{}",
        '{"session_id": "abc"}',
        '{"session_id": 7, "transcript_path": 8}',
    ],
)
def test_input_the_hook_cannot_use_sends_nothing(
    connected: FakeKernel, adapter: ClaudeCodeAdapter, given: str
) -> None:
    assert adapter.send(given, look_again=False) == 0
    assert connected.requests == []


def test_without_a_token_nothing_is_sent_and_nothing_is_noted(
    machine: Machine, kernel: FakeKernel, adapter: ClaudeCodeAdapter, monkeypatch: Any
) -> None:
    monkeypatch.setenv("DAIMONION_URL", kernel.url)
    session = Session(machine)
    session.write(2)
    assert adapter.send(session.input, look_again=False) == 0
    assert adapter.send_waiting() == 0
    assert kernel.requests == [] and not session.note.exists()


def test_old_sessions_are_previewed_and_sent_only_when_asked(
    machine: Machine, connected: FakeKernel, adapter: ClaudeCodeAdapter, tmp_path: Path
) -> None:
    here, there = tmp_path / "work" / "here", tmp_path / "work" / "there"
    (here / "below").mkdir(parents=True)
    there.mkdir()
    first, second = Session(machine, "old-1", here / "below"), Session(machine, "old-2", there)
    first.write(3)
    first.put("tool-results/bmadeup.txt", "made-up output")
    second.write(2)
    current = Session(machine)
    current.write(1)
    adapter.send(current.input, look_again=False)
    connected.requests.clear()
    size = first.file.stat().st_size + second.file.stat().st_size + len("made-up output")
    today = date.today()

    # The preview sends nothing.
    assert adapter.history() == HistoryPreview(2, size, today, today)
    assert adapter.history(since=today + timedelta(days=1)).sessions == 0
    assert adapter.history(folder=str(here)).sessions == 1
    assert adapter.history(folder=str(tmp_path / "work" / "the")).sessions == 0
    assert connected.requests == [] and not first.note.exists()

    assert adapter.send_history(folder=str(here)).sessions == 1
    assert len(raws(connected, "old-1")) == 3 and raws(connected, "old-2") == []
    assert sent(connected)[0]["folder"] == os.path.realpath(here / "below")
    # Sent in full, it has a note and is no longer history.
    assert adapter.history().sessions == 1
    assert adapter.send_history() == HistoryPreview(1, second.file.stat().st_size, today, today)
    assert adapter.history().sessions == 0
    assert adapter.send_history().sessions == 0


def test_history_that_the_kernel_did_not_take_stays_history_for_the_next_run(
    machine: Machine, connected: FakeKernel
) -> None:
    said: list[str] = []
    adapter = ClaudeCodeAdapter(say=said.append)
    Session(machine, "old-1").write(3)
    connected.status = 503
    assert adapter.send_history().sessions == 0
    assert len(said) == 1 and "again" in said[0]
    connected.status = 200
    connected.requests.clear()
    # It has a note now, with nothing marked as sent: the next session start sends it.
    assert adapter.send_waiting() == 3


def test_the_history_command_shows_how_much_and_asks_before_sending(
    machine: Machine, connected: FakeKernel, capsys: pytest.CaptureFixture[str], monkeypatch: Any
) -> None:
    Session(machine, "old-1").write(3)
    asked: list[str] = []

    def answer(reply: str) -> None:
        def ask(prompt: str) -> str:
            asked.append(prompt)
            return reply

        monkeypatch.setattr("builtins.input", ask)

    answer("")
    assert main(["send-history", "claude-code"]) == 0
    shown = capsys.readouterr().out
    assert "1 sessions from before the install" in shown and "Nothing was sent." in shown
    assert len(asked) == 1 and connected.requests == []

    assert main(["send-history", "claude-code", "--since", "tomorrow"]) == 1
    assert main(["send-history", "claude-code", "--since", "2999-01-01"]) == 0
    assert "No sessions from before the install" in capsys.readouterr().out

    answer("y")
    assert main(["send-history", "claude-code"]) == 0
    assert "Sent 1 of 1 sessions" in capsys.readouterr().out
    assert len(raws(connected, "old-1")) == 3

    Session(machine, "old-2").write(1)
    assert main(["send-history", "claude-code", "--yes"]) == 0
    assert len(asked) == 2 and len(raws(connected, "old-2")) == 1


def test_history_without_claude_codes_folder_is_reported(
    machine: Machine, adapter: ClaudeCodeAdapter
) -> None:
    with pytest.raises(HostMissing):
        adapter.history()
    assert main(["send-history", "claude-code", "--yes"]) == 1


def test_the_installed_sending_hook_answers_at_once_and_sends_apart_from_the_session(
    machine: Machine, connected: FakeKernel
) -> None:
    record = ClaudeCodeAdapter(say=lambda line: None).install(connected.url)
    session = Session(machine)
    lines = session.write(3)
    send = record.hooks[1]

    started = time.monotonic()
    done = subprocess.run(
        send, shell=True, input=session.input.encode(), capture_output=True, cwd="/", timeout=30
    )
    took = time.monotonic() - started
    # The host is not kept waiting, and a sending hook says nothing to the model.
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    assert took < 2, f"the sending hook took {took:.2f}s to answer"

    deadline = time.monotonic() + 20
    while len(raws(connected)) < 3 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert raws(connected) == lines

    # The one that runs at every session start sends what waits, the same way.
    more = session.write(1)
    soon = time.time() + 5
    os.utime(session.file, (soon, soon))
    done = subprocess.run(record.hooks[2], shell=True, input=b"{}", capture_output=True, timeout=30)
    assert (done.returncode, done.stdout) == (0, b"")
    while len(raws(connected)) < 4 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert raws(connected)[3:] == more


@pytest.mark.parametrize("given", [b"", b"not json", b"\xff\xfe"])
def test_a_sending_hook_exits_with_status_0_whatever_it_is_handed(
    machine: Machine, connected: FakeKernel, given: bytes
) -> None:
    for name in ("send", "send-waiting"):
        done = subprocess.run(
            [sys.executable, "-m", "daimonion_adapter", "hook", name],
            input=given,
            capture_output=True,
            timeout=30,
        )
        assert (done.returncode, done.stdout) == (0, b"")
