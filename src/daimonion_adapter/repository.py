"""Which repository a folder belongs to, as git tells it.

Every question goes to the git command, so that worktrees, submodules and
unusual layouts are answered by git itself and not by a guess about what a
.git folder looks like. A question that fails, takes too long, or finds no git
on the machine simply has no answer: the folder is then treated as not being
in a repository.
"""

import os
import subprocess
import threading
from typing import NamedTuple


class Repository(NamedTuple):
    root: str | None  # the top of the working tree; None outside a repository
    main_root: str | None  # for a worktree, the top of the repository it was made from
    remote: str | None  # where origin points, with any user name and password removed


def repository_of(folder: str, seconds: float) -> Repository:
    """Describe the repository around a folder. Each question to git gets at most `seconds`."""
    # Starting git is the slowest thing the hook does, so the remote is asked
    # for at the same time as the roots and not after them.
    remote: list[str | None] = []
    asking = threading.Thread(target=lambda: remote.append(_remote(folder, seconds)), daemon=True)
    asking.start()
    root, main_root = _roots(folder, seconds)
    if root is None:
        return Repository(None, None, None)
    asking.join()
    return Repository(root, main_root, remote[0] if remote else None)


def without_credentials(remote: str) -> str:
    """The same address with any user name and password taken out.

    Both are removed, not only the password: a token is often put where the
    user name goes (https://TOKEN@host/…), so the name cannot be trusted to be
    harmless.
    """
    scheme, separator, rest = remote.partition("://")
    if separator:
        # scheme://user:password@host/path. The password may itself hold an "@",
        # so the host starts after the last one before the path.
        end = len(rest)
        for mark in "/?#":
            found = rest.find(mark)
            if found != -1:
                end = min(end, found)
        host = rest[:end].rpartition("@")[2]
        return scheme + separator + host + rest[end:]
    # The short form git also accepts: user@host:path. A plain path that only
    # happens to hold an "@" further in (/work/me@home/x) is left as it is.
    before, at, after = remote.partition("@")
    if at and "/" not in before and ":" not in before and ":" in after:
        return after
    return remote


def _roots(folder: str, seconds: float) -> tuple[str | None, str | None]:
    """The top of the working tree and of the main repository; None twice outside one."""
    # One question with three answers, a line each: the top of the working
    # tree, the git folder all worktrees of the repository share, and this
    # working tree's own git folder.
    answer = _ask(
        folder,
        seconds,
        "rev-parse",
        "--show-toplevel",
        "--path-format=absolute",
        "--git-common-dir",
        "--git-dir",
    )
    if answer is None:
        return None, None
    lines = answer.splitlines()
    root = lines[0]
    # A git too old to know --path-format answers with more lines than three,
    # and a path may itself hold a line break. Either way only the first
    # answer can be relied on.
    if len(lines) != 3 or lines[1] == lines[2]:
        return root, root
    # The two git folders differ, so this is a worktree. Usually the shared
    # folder is <main repository>/.git. When the worktree was made from a bare
    # repository there is no working tree above it, and the bare repository
    # itself is the nearest thing to a main root.
    common = lines[1]
    return root, os.path.dirname(common) if os.path.basename(common) == ".git" else common


def _remote(folder: str, seconds: float) -> str | None:
    address = _ask(folder, seconds, "remote", "get-url", "origin")
    if address is None:
        names = _ask(folder, seconds, "remote")
        if not names:
            return None
        address = _ask(folder, seconds, "remote", "get-url", names.splitlines()[0])
    return without_credentials(address) if address else None


def _ask(folder: str, seconds: float, *question: str) -> str | None:
    """Git's answer, or None when it has none, takes too long, or is not installed."""
    if seconds <= 0:
        return None
    try:
        done = subprocess.run(
            ["git", "-C", folder, *question],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=seconds,
            # Asking must not change anything: without this git may refresh its
            # index while another git command of the owner's is running.
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode(errors="replace").strip() or None
