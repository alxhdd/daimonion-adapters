"""Install and remove, against a fake `claude` and a settings folder of the test's own."""

import json
import os
from pathlib import Path

import pytest

from conftest import Machine
from daimonion_adapter import claude_code
from daimonion_adapter.claude_code import (
    AlreadyThere,
    ClaudeCodeAdapter,
    HostMissing,
    Installed,
    SettingsUnreadable,
)
from daimonion_adapter.cli import main

# What an owner might already have: a hook of their own of the same kind, a hook
# of another kind, and settings that have nothing to do with hooks.
OWN_SESSION_START = [
    {"matcher": "startup", "hooks": [{"type": "command", "command": "echo héllo"}]}
]
OWN_SETTINGS: dict[str, object] = {
    "model": "opus",
    "permissions": {"allow": ["Bash(ls:*)"], "deny": []},
    "hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "audit"}]}],
        "SessionStart": OWN_SESSION_START,
    },
    "env": {"EDITOR": "vim"},
}
# When the sending hook runs: the end of a turn, after a tool, after a failed
# tool, and when a subagent stops.
SENDING_EVENTS = ["Stop", "PostToolUse", "PostToolUseFailure", "SubagentStop"]
OUR_ENTRY = {
    "type": "http",
    "url": "http://localhost:8787/mcp",
    "headers": {"Authorization": "Bearer ${DAIMONION_TOKEN}"},
}


def write_own_settings(machine: Machine) -> None:
    machine.settings.write_text(json.dumps(OWN_SETTINGS, indent=4))


def write_tool_entries(machine: Machine, entries: dict[str, object]) -> None:
    (machine.claude_folder / ".claude.json").write_text(json.dumps({"mcpServers": entries}))


def session_start_groups(machine: Machine) -> list[dict[str, object]]:
    return json.loads(machine.settings.read_text())["hooks"]["SessionStart"]


def test_install_then_remove_leaves_settings_as_they_were(machine: Machine) -> None:
    write_own_settings(machine)
    adapter = ClaudeCodeAdapter(say=lambda line: None)

    record = adapter.install()

    assert record == Installed(
        host="claude-code", url="http://localhost:8787", hooks=record.hooks, tool_entry=True
    )
    start, send, waiting = record.hooks
    assert json.loads(machine.record.read_text()) == {
        "host": "claude-code",
        "url": "http://localhost:8787",
        "hooks": [start, send, waiting],
        "tool_entry": True,
    }
    # Everything that was there, in the same order, and after it our hooks.
    after = json.loads(machine.settings.read_text())
    assert list(after) == list(OWN_SETTINGS)
    hooks = after["hooks"]
    assert list(hooks) == ["PreToolUse", "SessionStart", *SENDING_EVENTS]
    assert hooks["SessionStart"] == [
        *OWN_SESSION_START,
        {"hooks": [{"type": "command", "command": start, "timeout": 5}]},
        {"hooks": [{"type": "command", "command": waiting, "async": True}]},
    ]
    for event in SENDING_EVENTS:
        assert hooks.pop(event) == [
            {"hooks": [{"type": "command", "command": send, "async": True}]}
        ]
    del hooks["SessionStart"][-2:]
    assert after == OWN_SETTINGS
    assert machine.tool_entries() == {"daimonion": OUR_ENTRY}

    # A second install changes nothing: not the files, and not the host.
    settings_before = machine.settings.read_bytes(), machine.settings.stat().st_mtime_ns
    record_before = machine.record.read_bytes(), machine.record.stat().st_mtime_ns
    changes_before = machine.changing_calls()
    assert adapter.install() == record
    assert (machine.settings.read_bytes(), machine.settings.stat().st_mtime_ns) == settings_before
    assert (machine.record.read_bytes(), machine.record.stat().st_mtime_ns) == record_before
    assert machine.changing_calls() == changes_before

    assert adapter.remove() is True
    assert json.loads(machine.settings.read_text()) == OWN_SETTINGS
    assert machine.tool_entries() == {}
    assert not machine.record.exists()

    assert adapter.remove() is False


def test_the_hook_runs_for_every_way_a_session_starts_with_its_own_time_limit(
    machine: Machine,
) -> None:
    record = ClaudeCodeAdapter(say=lambda line: None).install()

    # No matcher: a matcher would limit the hook to some ways of starting.
    assert session_start_groups(machine) == [
        {"hooks": [{"type": "command", "command": record.hook, "timeout": 5}]},
        {"hooks": [{"type": "command", "command": record.hooks[2], "async": True}]},
    ]
    # A full path, so the command does not depend on the folder or the shell's PATH.
    assert os.path.isabs(record.hook.split()[0])
    assert record.hook.endswith(" -m daimonion_adapter hook session-start")


def test_the_tool_entry_is_added_with_the_variable_left_for_the_host_to_fill_in(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DAIMONION_TOKEN", "dmn_a-real-looking-token")

    ClaudeCodeAdapter().install("http://kernel.example:9000/")

    assert machine.changing_calls() == [
        [
            "mcp",
            "add",
            "--transport",
            "http",
            "--scope",
            "user",
            "daimonion",
            "http://kernel.example:9000/mcp",
            "--header",
            "Authorization: Bearer ${DAIMONION_TOKEN}",
        ]  # fmt: skip
    ]


def test_with_no_settings_file_install_makes_one_and_remove_takes_it_away(
    machine: Machine,
) -> None:
    adapter = ClaudeCodeAdapter(say=lambda line: None)

    adapter.install()
    assert len(session_start_groups(machine)) == 2

    adapter.remove()
    assert not machine.settings.exists()
    assert sorted(os.listdir(machine.claude_folder)) == [".claude.json", "calls.jsonl"]


def test_a_hand_written_tool_entry_stops_install_and_nothing_is_changed(machine: Machine) -> None:
    write_own_settings(machine)
    by_hand = {
        "type": "http",
        "url": "https://elsewhere.example/mcp",
        "headers": {"Authorization": "Bearer hand-written-secret"},
    }
    write_tool_entries(machine, {"daimonion": by_hand})
    settings_before = machine.settings.read_bytes()

    with pytest.raises(AlreadyThere) as stopped:
        ClaudeCodeAdapter().install()

    assert "https://elsewhere.example/mcp" in stopped.value.what
    # The owner's entry may hold a real token: it must not be repeated.
    assert "hand-written-secret" not in str(stopped.value)
    assert machine.settings.read_bytes() == settings_before
    assert machine.tool_entries() == {"daimonion": by_hand}
    assert machine.changing_calls() == []
    assert not machine.kit.exists()


def test_a_hand_written_entry_identical_to_ours_is_kept_and_never_removed(
    machine: Machine,
) -> None:
    write_tool_entries(machine, {"daimonion": OUR_ENTRY})
    adapter = ClaudeCodeAdapter(say=lambda line: None)

    record = adapter.install()
    assert record.tool_entry is False
    assert adapter.install() == record

    assert adapter.remove() is True
    assert machine.tool_entries() == {"daimonion": OUR_ENTRY}
    assert machine.changing_calls() == []


def test_other_tool_entries_and_their_order_are_not_touched(machine: Machine) -> None:
    other: dict[str, object] = {"type": "http", "url": "https://mcp.example/mcp", "headers": {}}
    write_tool_entries(machine, {"other": other})
    adapter = ClaudeCodeAdapter(say=lambda line: None)

    adapter.install()
    assert machine.tool_entries() == {"other": other, "daimonion": OUR_ENTRY}

    adapter.remove()
    assert machine.tool_entries() == {"other": other}


def test_installing_to_a_new_address_moves_the_entry_install_added(machine: Machine) -> None:
    adapter = ClaudeCodeAdapter(say=lambda line: None)
    adapter.install()

    record = adapter.install("http://kernel.example:9000")

    assert record.url == "http://kernel.example:9000"
    assert record.tool_entry is True
    assert machine.tool_entries()["daimonion"]["url"] == "http://kernel.example:9000/mcp"
    assert len(session_start_groups(machine)) == 2


@pytest.mark.parametrize(
    "text",
    ['{"model": "opus",', "[1, 2]", '{"hooks": []}', '{"hooks": {"SessionStart": {}}}'],
    ids=["cut short", "not an object", "hooks not an object", "session-start not a list"],
)
def test_settings_that_cannot_be_read_stop_install_before_anything_changes(
    machine: Machine, text: str
) -> None:
    machine.settings.write_text(text)

    with pytest.raises(SettingsUnreadable) as stopped:
        ClaudeCodeAdapter().install()

    assert stopped.value.path == str(machine.settings)
    assert machine.settings.read_text() == text
    assert machine.claude_calls() == []
    assert not machine.kit.exists()


def test_without_the_claude_command_install_fails_and_changes_nothing(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_own_settings(machine)
    settings_before = machine.settings.read_bytes()
    monkeypatch.setenv("PATH", str(machine.home))

    with pytest.raises(HostMissing):
        ClaudeCodeAdapter().install()

    assert machine.settings.read_bytes() == settings_before
    assert not machine.kit.exists()


def test_a_claude_command_that_fails_is_reported_and_settings_are_not_changed(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Status 2 from `claude mcp get` reads as "no entry"; the add that follows fails.
    monkeypatch.setenv("FAKE_CLAUDE_FAILS", "1")

    with pytest.raises(HostMissing, match="claude mcp add"):
        ClaudeCodeAdapter().install()

    assert not machine.settings.exists()
    assert not machine.kit.exists()


def test_a_failure_while_replacing_settings_leaves_the_old_file_whole(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_own_settings(machine)
    settings_before = machine.settings.read_bytes()

    def fail(source: object, target: object) -> None:
        raise OSError("the disk is full")

    monkeypatch.setattr(claude_code.os, "replace", fail)
    with pytest.raises(OSError, match="the disk is full"):
        ClaudeCodeAdapter().install()

    assert machine.settings.read_bytes() == settings_before
    # No half-written file is left lying beside it either.
    assert sorted(os.listdir(machine.claude_folder)) == [
        ".claude.json",
        "calls.jsonl",
        "settings.json",
        "settings.json.before-daimonion",
    ]


def test_the_token_is_not_written_printed_or_handed_to_claude(
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    token = "dmn_s3cret-token-value"
    monkeypatch.setenv("DAIMONION_TOKEN", token)
    write_own_settings(machine)

    assert main(["install", "claude-code"]) == 0
    assert main(["install", "claude-code"]) == 0
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert machine.record in files
    for path in files:
        assert token not in path.read_text(), path
    assert main(["remove", "claude-code"]) == 0

    printed = capsys.readouterr()
    assert token not in printed.out + printed.err
    assert token not in json.dumps(machine.claude_calls())


def test_install_says_so_without_failing_when_the_token_is_not_set(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[str] = []
    adapter = ClaudeCodeAdapter(say=said.append)

    adapter.install()
    assert len(said) == 1
    assert "DAIMONION_TOKEN is not set" in said[0]

    said.clear()
    monkeypatch.setenv("DAIMONION_TOKEN", "dmn_x")
    adapter.install()
    assert said == []


def test_one_copy_of_the_settings_before_the_first_install_is_kept_beside_them(
    machine: Machine,
) -> None:
    write_own_settings(machine)
    original = machine.settings.read_bytes()
    copy = machine.claude_folder / "settings.json.before-daimonion"
    adapter = ClaudeCodeAdapter(say=lambda line: None)

    adapter.install()
    assert copy.read_bytes() == original

    # A later install must not replace the copy with settings that hold our hook.
    adapter.install("http://kernel.example:9000")
    adapter.remove()
    adapter.install()
    assert copy.read_bytes() == original


def test_a_hook_the_owner_edited_is_left_and_remove_says_so(machine: Machine) -> None:
    said: list[str] = []
    adapter = ClaudeCodeAdapter(say=said.append)
    adapter.install()
    said.clear()
    settings = json.loads(machine.settings.read_text())
    settings["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] = 30
    machine.settings.write_text(json.dumps(settings))

    assert adapter.remove() is True

    # The sending hooks go; the one that was edited is all that is left.
    edited = settings["hooks"]["SessionStart"][0]
    assert json.loads(machine.settings.read_text()) == {"hooks": {"SessionStart": [edited]}}
    assert len(said) == 1
    assert "edited" in said[0]
    assert not machine.record.exists()
    assert machine.tool_entries() == {}


def test_a_group_the_owner_added_hooks_to_keeps_them_when_ours_is_removed(
    machine: Machine,
) -> None:
    adapter = ClaudeCodeAdapter(say=lambda line: None)
    adapter.install()
    settings = json.loads(machine.settings.read_text())
    mine = {"type": "command", "command": "echo mine"}
    settings["hooks"]["SessionStart"][0]["hooks"].append(mine)
    machine.settings.write_text(json.dumps(settings))

    adapter.remove()

    assert json.loads(machine.settings.read_text()) == {
        "hooks": {"SessionStart": [{"hooks": [mine]}]}
    }


def test_a_tool_entry_the_owner_changed_is_left_and_remove_says_so(machine: Machine) -> None:
    said: list[str] = []
    adapter = ClaudeCodeAdapter(say=said.append)
    adapter.install()
    said.clear()
    changed = {**OUR_ENTRY, "url": "https://moved.example/mcp"}
    write_tool_entries(machine, {"daimonion": changed})

    assert adapter.remove() is True

    assert machine.tool_entries() == {"daimonion": changed}
    assert len(said) == 1
    assert "tool entry" in said[0]


def test_settings_reached_through_a_link_stay_a_link(machine: Machine, tmp_path: Path) -> None:
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    real = dotfiles / "claude-settings.json"
    real.write_text(json.dumps(OWN_SETTINGS))
    machine.settings.symlink_to(real)
    adapter = ClaudeCodeAdapter(say=lambda line: None)

    adapter.install()
    assert machine.settings.is_symlink()
    assert "SessionStart" in json.loads(real.read_text())["hooks"]

    adapter.remove()
    assert machine.settings.is_symlink()
    assert json.loads(real.read_text()) == OWN_SETTINGS


def test_the_command_line_reports_a_stopped_install_with_status_1(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.settings.write_text("not json")

    assert main(["install", "claude-code"]) == 1

    assert "is not valid JSON" in capsys.readouterr().err


def test_the_command_line_installs_to_the_address_it_is_given(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["install", "claude-code", "--url", "http://kernel.example:9000"]) == 0
    assert "http://kernel.example:9000" in capsys.readouterr().out
    assert machine.tool_entries()["daimonion"]["url"] == "http://kernel.example:9000/mcp"

    assert main(["remove", "claude-code"]) == 0
    assert main(["remove", "claude-code"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Nothing was installed."


def test_installing_over_a_record_from_before_adds_the_sending_hooks(machine: Machine) -> None:
    adapter = ClaudeCodeAdapter(say=lambda line: None)
    record = adapter.install()
    # As an install from before there were sending hooks left things: one
    # hook in the settings, and a record that names it under "hook".
    settings = json.loads(machine.settings.read_text())
    settings["hooks"] = {"SessionStart": settings["hooks"]["SessionStart"][:1]}
    machine.settings.write_text(json.dumps(settings))
    old = {"host": "claude-code", "url": record.url, "hook": record.hook, "tool_entry": True}
    machine.record.write_text(json.dumps(old))

    assert adapter.install() == record
    assert json.loads(machine.record.read_text())["hooks"] == list(record.hooks)
    hooks = json.loads(machine.settings.read_text())["hooks"]
    assert list(hooks) == ["SessionStart", *SENDING_EVENTS]
    assert len(hooks["SessionStart"]) == 2

    assert adapter.remove() is True
    assert json.loads(machine.settings.read_text()) == {}
