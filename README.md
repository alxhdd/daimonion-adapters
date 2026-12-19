# daimonion-adapter

The part of Daimonion that runs on your machine, beside each AI tool. It
connects the tool to your kernel and, at the start of every session, asks the
kernel for the handover and puts it in front of the model.

Today it knows one host: Claude Code. It needs Python 3.11 or newer and `git`,
and nothing else: it has no dependencies outside Python's standard library.

## Install

```sh
uv tool install git+https://github.com/alxhdd/daimonion-adapters
export DAIMONION_TOKEN=dmn_…         # in your shell profile, so Claude Code sees it
daimonion-adapter install claude-code --url http://localhost:8787
```

Installing again with the same address changes nothing.

## What it writes

| Where | What |
| --- | --- |
| Claude Code's tool entries (`~/.claude.json`) | An entry named `daimonion`, added with `claude mcp add` at user scope: HTTP to `<url>/mcp`, with the header `Authorization: Bearer ${DAIMONION_TOKEN}`. The variable is stored as written; Claude Code fills it in each time it connects. |
| `~/.claude/settings.json` | One `SessionStart` hook that runs `<python> -I -m daimonion_adapter hook session-start` with a 5 second timeout. Nothing else in the file is changed. |
| `~/.claude/settings.json.before-daimonion` | A copy of your settings as they were before the first install. |
| `~/.daimonion/installed.json` | A record of what was added, so that remove takes out exactly that. |

Your token is never written to any file, printed or logged.

Install stops without changing anything if `settings.json` is not valid JSON,
if `claude` is not on your path, or if you already have a different tool entry
named `daimonion`.

The hook command holds the full path of the Python the adapter is installed in.
If you move or reinstall the adapter, run install again.

## The hook

`daimonion-adapter hook session-start` is run by Claude Code, not by hand. It
reads the session's id and folder, asks git which repository the folder is in,
and asks the kernel what to hand over. Any user name or password in the git
remote is removed before it is sent. The hook always exits with status 0 and
gives up within 5 seconds; when there is no handover it prints one line saying
why (no token, or the kernel could not be reached).

## Remove

```sh
daimonion-adapter remove claude-code
```

This takes out the hook and, if install added it, the tool entry. A hook or
tool entry you have edited since is left alone, and remove says so. The copy of
your earlier settings is left in place.

## Environment variables

| Variable | Meaning |
| --- | --- |
| `DAIMONION_TOKEN` | This machine's token. Read from the environment by the hook and by Claude Code; kept nowhere. |
| `DAIMONION_URL` | The kernel's address. Wins over the one install recorded. |
| `DAIMONION_HOME` | The adapter's own folder. `~/.daimonion` unless set. |

Claude Code's own `CLAUDE_CONFIG_DIR` is respected for where `settings.json` is.

## Development

```sh
uv run pytest
uv run ruff check && uv run ruff format --check
uv run pyright
```

The tests never touch your real configuration and never run the real `claude`.
