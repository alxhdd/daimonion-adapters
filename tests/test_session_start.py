"""The session-start hook: what it tells the kernel, and what it prints whatever happens."""

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from conftest import FakeKernel, Machine, git
from daimonion_adapter.claude_code import HOOK_SECONDS, ClaudeCodeAdapter
from daimonion_adapter.repository import without_credentials

TOKEN = "dmn_s3cret-token-value"


def hook_input(folder: Path, source: str = "startup") -> str:
    """What Claude Code 2.1.353 hands a session-start hook."""
    return json.dumps(
        {
            "session_id": "0c3f8a52-session",
            "transcript_path": "/somewhere/transcript.jsonl",
            "cwd": str(folder),
            "hook_event_name": "SessionStart",
            "source": source,
        }
    )


def is_one_plain_line(text: str) -> bool:
    return bool(text.strip()) and "\n" not in text


def unused_address() -> str:
    """An address nothing listens on: the port was free a moment ago."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


@pytest.fixture
def connected(machine: Machine, kernel: FakeKernel, monkeypatch: pytest.MonkeyPatch) -> FakeKernel:
    """A machine with a token whose kernel is the fake one."""
    monkeypatch.setenv("DAIMONION_TOKEN", TOKEN)
    monkeypatch.setenv("DAIMONION_URL", kernel.url)
    return kernel


def test_the_hook_hands_over_what_the_kernel_answers(
    connected: FakeKernel, repository: Path
) -> None:
    git(repository, "remote", "add", "origin", "https://github.com/someone/project.git")
    below = repository / "src" / "deep"
    below.mkdir(parents=True)

    text = ClaudeCodeAdapter().session_start(hook_input(below, source="resume"))

    assert text == "Where you left off."
    assert connected.requests == [
        {
            "path": "/hooks/session-start",
            "authorization": f"Bearer {TOKEN}",
            "body": {
                "host": "claude-code",
                "host_session": "0c3f8a52-session",
                "source": "resume",
                "folder": str(below),
                "root": str(repository),
                "main_root": str(repository),
                "remote": "https://github.com/someone/project.git",
            },
        }
    ]


def test_without_a_token_the_hook_says_so_and_asks_nobody(
    machine: Machine, kernel: FakeKernel, repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DAIMONION_URL", kernel.url)

    text = ClaudeCodeAdapter().session_start(hook_input(repository))

    assert is_one_plain_line(text)
    assert "DAIMONION_TOKEN is not set" in text
    assert kernel.requests == []


def test_with_no_kernel_listening_the_hook_says_it_could_not_be_reached(
    machine: Machine, repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DAIMONION_TOKEN", TOKEN)
    monkeypatch.setenv("DAIMONION_URL", unused_address())

    text = ClaudeCodeAdapter().session_start(hook_input(repository))

    assert is_one_plain_line(text)
    assert "the kernel could not be reached" in text
    assert TOKEN not in text


def test_credentials_in_a_remote_never_leave_the_machine(
    connected: FakeKernel, repository: Path
) -> None:
    git(repository, "remote", "add", "origin", "https://user:secret@host.example/x.git")

    ClaudeCodeAdapter().session_start(hook_input(repository))

    assert connected.requests[0]["body"]["remote"] == "https://host.example/x.git"
    sent = json.dumps(connected.requests[0]["body"])
    assert "secret" not in sent
    assert "user" not in sent


@pytest.mark.parametrize(
    ("remote", "sent"),
    [
        ("https://user:secret@host.example/x.git", "https://host.example/x.git"),
        ("https://ghp_token@github.com/o/r.git", "https://github.com/o/r.git"),
        ("https://user:p@ss@host.example:8443/x.git", "https://host.example:8443/x.git"),
        ("ssh://git@host.example:22/o/r.git", "ssh://host.example:22/o/r.git"),
        ("git@github.com:o/r.git", "github.com:o/r.git"),
        ("https://github.com/o/r.git", "https://github.com/o/r.git"),
        ("https://host.example/team@work/r.git", "https://host.example/team@work/r.git"),
        ("/work/me@home/r.git", "/work/me@home/r.git"),
        ("../r.git", "../r.git"),
    ],
)
def test_a_remote_loses_its_user_name_and_password_and_nothing_else(remote: str, sent: str) -> None:
    assert without_credentials(remote) == sent


def test_in_a_worktree_the_main_root_is_the_repository_it_was_made_from(
    connected: FakeKernel, repository: Path
) -> None:
    worktree = repository.parent / "project-feature"
    git(repository, "worktree", "add", str(worktree), "-b", "feature")

    ClaudeCodeAdapter().session_start(hook_input(worktree))

    body = connected.requests[0]["body"]
    assert body["folder"] == str(worktree)
    assert body["root"] == str(worktree)
    assert body["main_root"] == str(repository)


def test_a_folder_outside_any_repository_sends_no_root_and_no_remote(
    connected: FakeKernel, tmp_path: Path
) -> None:
    folder = Path(os.path.realpath(tmp_path)) / "notes"
    folder.mkdir()

    text = ClaudeCodeAdapter().session_start(hook_input(folder))

    assert text == "Where you left off."
    body = connected.requests[0]["body"]
    assert body["folder"] == str(folder)
    assert (body["root"], body["main_root"], body["remote"]) == (None, None, None)


def test_a_machine_without_git_is_treated_as_having_no_repository(
    connected: FakeKernel, repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(repository))

    text = ClaudeCodeAdapter().session_start(hook_input(repository))

    assert text == "Where you left off."
    body = connected.requests[0]["body"]
    assert (body["root"], body["main_root"], body["remote"]) == (None, None, None)


def test_the_folder_is_sent_with_symbolic_links_followed(
    connected: FakeKernel, repository: Path, tmp_path: Path
) -> None:
    link = tmp_path / "shortcut"
    link.symlink_to(repository)

    ClaudeCodeAdapter().session_start(hook_input(link))

    assert connected.requests[0]["body"]["folder"] == str(repository)


def test_without_an_origin_the_first_remote_is_sent(
    connected: FakeKernel, repository: Path
) -> None:
    git(repository, "remote", "add", "upstream", "https://host.example/upstream.git")

    ClaudeCodeAdapter().session_start(hook_input(repository))

    assert connected.requests[0]["body"]["remote"] == "https://host.example/upstream.git"


def test_a_repository_with_no_remote_sends_none(connected: FakeKernel, repository: Path) -> None:
    ClaudeCodeAdapter().session_start(hook_input(repository))

    body = connected.requests[0]["body"]
    assert body["root"] == str(repository)
    assert body["remote"] is None


@pytest.mark.parametrize(
    ("status", "answer", "expected"),
    [
        (401, b'{"error": "that token is not valid"}', "(that token is not valid)"),
        (503, b'{"error": "the database\\ncannot be reached"}', "(the database cannot be reached)"),
        (400, b"Bad Request", "(it answered 400)"),
        (200, b"<html>not the kernel</html>", "(its answer could not be read)"),
        (200, b'{"session": "s-1"}', "(its answer could not be read)"),
    ],
)
def test_an_answer_that_is_not_a_handover_counts_as_not_reached(
    connected: FakeKernel, repository: Path, status: int, answer: bytes, expected: str
) -> None:
    connected.status, connected.answer = status, answer

    text = ClaudeCodeAdapter().session_start(hook_input(repository))

    assert is_one_plain_line(text)
    assert "the kernel could not be reached" in text
    assert expected in text


def test_an_empty_handover_prints_nothing(connected: FakeKernel, repository: Path) -> None:
    connected.answer = b'{"session": "s-1", "project": null, "text": ""}'

    assert ClaudeCodeAdapter().session_start(hook_input(repository)) == ""


def test_the_address_in_the_environment_wins_over_the_one_install_recorded(
    connected: FakeKernel, repository: Path
) -> None:
    ClaudeCodeAdapter(say=lambda line: None).install(unused_address())

    assert ClaudeCodeAdapter().session_start(hook_input(repository)) == "Where you left off."


def test_without_an_address_in_the_environment_the_recorded_one_is_asked(
    connected: FakeKernel, repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ClaudeCodeAdapter(say=lambda line: None).install(connected.url + "/")
    monkeypatch.delenv("DAIMONION_URL")

    assert ClaudeCodeAdapter().session_start(hook_input(repository)) == "Where you left off."


@pytest.mark.parametrize("given", ["", "not json", "[]", '{"cwd": 7}'])
def test_input_the_hook_cannot_use_never_makes_it_fail(connected: FakeKernel, given: str) -> None:
    text = ClaudeCodeAdapter().session_start(given)

    # Either it could not be read at all, or the missing parts were done without.
    assert text == "Where you left off." or is_one_plain_line(text)


# The command itself, as the host runs it.


def run_hook(
    command: str, given: str, folder: Path
) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run a hook command through the shell from a folder. Returns it and its wall time."""
    started = time.perf_counter()
    done = subprocess.run(
        command, shell=True, input=given, capture_output=True, text=True, cwd=folder, timeout=30
    )
    return done, time.perf_counter() - started


def test_the_installed_command_runs_from_any_folder_and_its_wall_time_is_measured(
    connected: FakeKernel, repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git(repository, "remote", "add", "origin", "https://github.com/someone/project.git")
    command = ClaudeCodeAdapter(say=lambda line: None).install(connected.url).hook
    # A file that would be loaded in place of the real json if the session's
    # folder were on Python's import path.
    (repository / "json.py").write_text("raise SystemExit('loaded from the session folder')\n")

    run_hook(command, hook_input(repository), repository)  # once to warm the caches
    times: list[float] = []
    for _ in range(5):
        done, seconds = run_hook(command, hook_input(repository), repository)
        assert done.returncode == 0
        assert done.stdout == "Where you left off.\n"
        assert done.stderr == ""
        times.append(seconds)

    assert connected.requests[-1]["body"]["root"] == str(repository)
    with capsys.disabled():
        print(
            f"\n    hook session-start wall time over 5 runs: best {min(times) * 1000:.0f} ms,"
            f" median {sorted(times)[2] * 1000:.0f} ms, worst {max(times) * 1000:.0f} ms"
        )
    # Generous: the point is the printed number, and a slow machine must not fail this.
    assert sorted(times)[2] < 2


def test_a_kernel_that_accepts_and_never_answers_does_not_hold_the_session(
    connected: FakeKernel, repository: Path
) -> None:
    connected.hang = threading.Event()
    command = ClaudeCodeAdapter(say=lambda line: None).install(connected.url).hook

    done, seconds = run_hook(command, hook_input(repository), repository)

    assert seconds < HOOK_SECONDS
    assert done.returncode == 0
    assert is_one_plain_line(done.stdout.rstrip("\n"))
    assert "the kernel could not be reached" in done.stdout
    assert len(connected.requests) == 1


@pytest.mark.parametrize("given", ["", "not json", '{"cwd": "/no/such/folder"}'])
def test_the_command_exits_with_status_0_whatever_it_is_handed(
    connected: FakeKernel, repository: Path, given: str
) -> None:
    command = ClaudeCodeAdapter(say=lambda line: None).install(connected.url).hook

    done, _ = run_hook(command, given, repository)

    assert done.returncode == 0
    assert TOKEN not in done.stdout + done.stderr


def test_a_handover_with_accents_is_printed_whatever_the_locale(
    connected: FakeKernel, repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connected.answer = json.dumps({"session": "s", "project": None, "text": "Déjà vu ✓"}).encode()
    command = ClaudeCodeAdapter(say=lambda line: None).install(connected.url).hook
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")

    started = subprocess.run(
        command, shell=True, input=hook_input(repository).encode(), capture_output=True
    )

    assert started.returncode == 0
    assert started.stdout.decode() == "Déjà vu ✓\n"


def test_the_command_exits_with_status_0_and_one_line_without_a_token(
    connected: FakeKernel, repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = ClaudeCodeAdapter(say=lambda line: None).install(connected.url).hook
    monkeypatch.delenv("DAIMONION_TOKEN")

    done, _ = run_hook(command, hook_input(repository), repository)

    assert done.returncode == 0
    assert done.stdout == "Daimonion: no handover, because DAIMONION_TOKEN is not set.\n"
