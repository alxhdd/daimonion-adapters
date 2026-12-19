"""What every test stands on: a machine of its own, a fake `claude` and a fake kernel.

No test may touch the owner's real configuration, so the three places the
adapter looks (the home folder, Claude Code's folder and the kit folder) are
all moved into the test's temporary folder before anything runs.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Generator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

FAKE_CLAUDE = Path(__file__).with_name("fake_claude.py")


@dataclass(frozen=True)
class Machine:
    """One test's stand-in for the owner's machine."""

    home: Path
    claude_folder: Path  # what CLAUDE_CONFIG_DIR names
    kit: Path  # what DAIMONION_HOME names
    bin: Path  # where the fake claude is

    @property
    def settings(self) -> Path:
        return self.claude_folder / "settings.json"

    @property
    def record(self) -> Path:
        return self.kit / "installed.json"

    def tool_entries(self) -> dict[str, Any]:
        state = self.claude_folder / ".claude.json"
        return json.loads(state.read_text())["mcpServers"] if state.exists() else {}

    def claude_calls(self) -> list[list[str]]:
        calls = self.claude_folder / "calls.jsonl"
        return (
            [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        )

    def changing_calls(self) -> list[list[str]]:
        """The calls that change something: everything but `claude mcp get`."""
        return [call for call in self.claude_calls() if call[:2] != ["mcp", "get"]]


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    made = Machine(
        home=tmp_path / "home",
        claude_folder=tmp_path / "home" / "claude-config",
        kit=tmp_path / "home" / "kit",
        bin=tmp_path / "bin",
    )
    made.claude_folder.mkdir(parents=True)
    made.bin.mkdir()
    fake = made.bin / "claude"
    fake.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE_CLAUDE} "$@"\n')
    fake.chmod(0o755)

    monkeypatch.setenv("HOME", str(made.home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(made.claude_folder))
    monkeypatch.setenv("DAIMONION_HOME", str(made.kit))
    monkeypatch.setenv("PATH", f"{made.bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("DAIMONION_TOKEN", raising=False)
    monkeypatch.delenv("DAIMONION_URL", raising=False)
    monkeypatch.delenv("FAKE_CLAUDE_FAILS", raising=False)
    # Git must not read the owner's own settings either.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return made


@dataclass
class FakeKernel:
    """A kernel that records what it is sent and answers what the test tells it to."""

    url: str
    status: int = 200
    answer: bytes = b'{"session": "s-1", "project": "p-1", "text": "Where you left off."}'
    hang: threading.Event | None = None  # when set, requests are held until it fires
    requests: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])


@pytest.fixture
def kernel() -> Generator[FakeKernel]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            fake.requests.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "body": json.loads(self.rfile.read(length)),
                }
            )
            if fake.hang is not None:
                fake.hang.wait(30)
                return
            self.send_response(fake.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(fake.answer)))
            self.end_headers()
            self.wfile.write(fake.answer)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    fake = FakeKernel(url=f"http://127.0.0.1:{server.server_address[1]}")
    # The short interval is how often the server looks for the order to stop: at
    # the default, every test would spend half a second shutting it down.
    thread = threading.Thread(target=lambda: server.serve_forever(0.01), daemon=True)
    thread.start()
    yield fake
    if fake.hang is not None:
        fake.hang.set()
    server.shutdown()
    server.server_close()


def git(folder: Path, *arguments: str) -> None:
    """Run git in a folder, as someone with a name, so that it can commit."""
    git_path = shutil.which("git")
    assert git_path is not None, "these tests need git"
    subprocess.run(
        [
            git_path,
            "-C",
            str(folder),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "init.defaultBranch=main",
            "-c",
            "commit.gpgsign=false",
            *arguments,
        ],  # fmt: skip
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repository(tmp_path: Path, machine: Machine) -> Path:
    """A repository with one commit and no remote. Returns its root, links followed."""
    root = tmp_path / "work" / "project"
    root.mkdir(parents=True)
    git(root, "init")
    git(root, "commit", "--allow-empty", "-m", "start")
    return Path(os.path.realpath(root))
