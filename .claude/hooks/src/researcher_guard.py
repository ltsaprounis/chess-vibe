"""A PreToolUse hook that keeps the lab-researcher agent to its own work.

The researcher proposes changes to the lab engine and never judges them. So it
works in one folder, ``engines/lab-engine/`` of its candidate's worktree, and
can read two files outside it: the rules and the log. Its shell commands can
name files only in that folder, and run only the programs and git commands
listed here, none of which pushes, moves another ref, or plays a game.

It's a guard rail for an honest agent, not a sandbox. It sees each tool call,
not what a program does once it runs: a script could still reach anything, and
git can show other commits, by their hash or with ``log --all``. Shell syntax
it doesn't follow is refused rather than guessed at.

Claude Code writes the call to stdin as JSON. Exit 0 lets it through, and exit
2 blocks it and shows the agent what's on stderr. A crash blocks it too, since
the agent's definition sets ``onFailure: block``.

It runs on whatever ``python3`` is on PATH, so it uses nothing newer than
Python 3.9, and only the standard library.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

# The only folder the researcher works in, from the root of its worktree.
ENGINE = Path("engines/lab-engine")

# What else it may read, from the root of the run's checkout, which holds its worktree.
READABLE = (Path("lab/RESEARCH.md"), Path("local_docs/lab-log.md"))

# None of these moves a ref other than the candidate's own branch, and only commit moves that.
GIT_COMMANDS = (
    "add",
    "blame",
    "commit",
    "diff",
    "log",
    "ls-files",
    "mv",
    "restore",
    "rev-parse",
    "rm",
    "show",
    "status",
)

# Besides cd, git, time and uv, which have rules of their own.
PROGRAMS = (
    "cat",
    "cp",
    "cut",
    "diff",
    "echo",
    "grep",
    "head",
    "ls",
    "mkdir",
    "mv",
    "printf",
    "pwd",
    "pyright",
    "pytest",
    "python",
    "python3",
    "rm",
    "ruff",
    "sed",
    "sort",
    "tail",
    "tee",
    "touch",
    "tr",
    "true",
    "uniq",
    "wc",
)

# The shell's operators: the ones that end a command, and the ones a file name follows.
_OPERATOR_CHARACTERS = "();<>|&\n"
_SEPARATORS = ("", ";", "&&", "||", "|")  # "" is a newline, or several
_REDIRECTS = ("<", ">", ">>", ">&", "&>")

# A quoted string, or a character after a backslash. What would be special outside one is
# plain text inside it, so it gets a stand-in until the command is split. The shell still
# expands $ and backquotes in double quotes, though.
_QUOTED = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\.""")
_EXPANDED = "$`{!"
_HIDE = {ord(c): chr(0xE000 + i) for i, c in enumerate(_OPERATOR_CHARACTERS + "#" + _EXPANDED)}
_HIDE_IN_DOUBLE_QUOTES = {c: stand_in for c, stand_in in _HIDE.items() if chr(c) not in "$`"}
_SHOW = {ord(stand_in): chr(character) for character, stand_in in _HIDE.items()}

# What a path can be made of, so that one inside a longer word, such as
# --file=/x or a script given to python -c, is found too. A slash right after
# a closing bracket divides, and one after ^ or $ ends a pattern, as in sed's.
_PIECE = re.compile(r"(?<![)\]}^$])[\w./~*?@%+#-]+")

# main, or a revision that starts from it: main~3, ^main, origin/main:x.
_MAIN = re.compile(r"\^?(?:refs/heads/|(?:refs/remotes/)?origin/)?main(?![\w./-])")

_STOP = "That isn't yours to fix: stop, and say so in your report"


class _Refused(Exception):
    """The researcher may not make this call. The message says why."""


@dataclass(frozen=True)
class ToolCall:
    """A tool call the agent is about to make.

    Attributes:
        tool: The tool's name.
        inputs: What the agent passes it.
        cwd: The folder the agent works from.
    """

    tool: str
    inputs: Mapping[str, object]
    cwd: Path


@dataclass(frozen=True)
class _Place:
    """The folder the researcher may work in, and the files it may only read."""

    engine: Path
    readable: tuple[Path, ...]


def refusal(call: ToolCall) -> str | None:
    """Say why the researcher may not make a call, or None if it may."""
    try:
        place = _place(call.cwd)
        if call.tool in ("Read", "Edit", "Write"):
            _check_file(call, place)
        elif call.tool == "Bash":
            _check_bash(call, place)
        elif call.tool != "TaskStop":  # which ends a command that got away
            raise _Refused(f"`{call.tool}` isn't a tool the researcher uses")
    except _Refused as e:
        return str(e)
    return None


def _place(cwd: Path) -> _Place:
    """Find the candidate's worktree around ``cwd``, which must be in its engine folder."""
    checkouts = [folder for folder in (cwd, *cwd.parents) if (folder / ".git").exists()]
    if not checkouts or not (checkouts[0] / ".git").is_file():
        raise _Refused(f"{cwd} isn't in a candidate's worktree. {_STOP}")
    worktree = checkouts[0]
    git_dir = worktree / _line(worktree / ".git").removeprefix("gitdir: ")
    branch = _line(git_dir / "HEAD").removeprefix("ref: refs/heads/")
    # On a Mac, lab/Main can be the same file as lab/main.
    if not branch.startswith("lab/") or branch.casefold() == "lab/main":
        raise _Refused(f"{worktree} isn't on a candidate's branch, lab/<name>. {_STOP}")
    engine = (worktree / ENGINE).resolve()
    if not cwd.resolve().is_relative_to(engine):
        raise _Refused(f"the researcher works in {engine}, not in {cwd}. {_STOP}")
    readable = [(run / name).resolve() for run in checkouts[1:2] for name in READABLE]
    return _Place(engine, tuple(readable))


def _line(file: Path) -> str:
    """What one of git's one-line files holds."""
    return file.read_text(encoding="utf-8").strip()


def _check_file(call: ToolCall, place: _Place) -> None:
    """Allow edits in the engine's folder, and reads there and of the files it may only read."""
    name = call.inputs.get("file_path")
    if not isinstance(name, str):
        raise _Refused(f"{call.tool} needs a file_path")
    path = (call.cwd / name).resolve()
    if path.is_relative_to(place.engine):
        return
    if call.tool != "Read":
        raise _Refused(f"{path} is outside {place.engine}, the only folder you may change")
    if path not in place.readable:
        yours = ", ".join(str(path) for path in (place.engine, *place.readable))
        raise _Refused(f"{path} isn't yours to read: you may read {yours}")


def _check_bash(call: ToolCall, place: _Place) -> None:
    """Allow the listed programs, joined by the simplest shell syntax, on the engine's files."""
    command = call.inputs.get("command")
    if not isinstance(command, str):
        raise _Refused("Bash needs a command")
    if call.inputs.get("run_in_background"):
        raise _Refused(
            "nothing may be left running in the background: it would take the cores the lab's "
            "games need"
        )
    words: list[str] = []
    after_redirect = False
    for token in [*_tokens(command), "\n"]:
        if not token or not set(token) <= set(_OPERATOR_CHARACTERS):
            if token.startswith("#"):
                raise _Refused("leave comments out of commands: the guard doesn't follow them")
            word = token.translate(_SHOW)
            _check_paths(word, place)
            if not after_redirect:
                words.append(word)
            after_redirect = False
        elif token in _REDIRECTS:
            after_redirect = True
        elif token.strip("\n") in _SEPARATORS:
            _check_program(words)
            words, after_redirect = [], False
        else:
            raise _Refused(
                f"the guard can't follow {token!r} here: use plain commands joined by `;`, `&&`, "
                "`||` or `|`, redirect with `<` or `>` and a file, and put a script in a file"
            )


def _tokens(command: str) -> list[str]:
    """Split a command into words and operators, as the shell would.

    A quoted operator comes back as its stand-in, so it doesn't look like one.
    """
    if "\\\n" in command:
        raise _Refused("write each command on one line, without a backslash at its end")
    command = _QUOTED.sub(_hide, command)
    for character in _EXPANDED:
        if character in command:
            shown = "a backquote" if character == "`" else f"`{character}`"
            raise _Refused(
                f"the guard doesn't follow {shown} here: put it in single quotes or a file if "
                "it's text, or write the command without it"
            )
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_OPERATOR_CHARACTERS)
    lexer.whitespace = " \t"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError as e:
        raise _Refused(f"the command can't be read: {e}") from e


def _hide(quoted: re.Match[str]) -> str:
    """Swap what the shell leaves alone in a quoted string for stand-ins."""
    text = quoted.group()
    return text.translate(_HIDE_IN_DOUBLE_QUOTES if text.startswith('"') else _HIDE)


def _check_paths(word: str, place: _Place) -> None:
    """Refuse a word that names a path outside the engine's folder."""
    word = re.sub(r"^-\w(?=/|~|\.\.)", "", word)  # an option's path can follow it directly: -F/x
    for found in _PIECE.finditer(word):
        piece = found.group()
        if set(piece) == {"/"} and found.start() > 0:
            continue  # a division, in a script or a message
        home = re.match(r"~(?!\d)", piece)  # ~100 is "about 100", in a message
        absolute = piece.startswith("/") and piece != "/dev/null"
        inside = f"{piece}/".startswith(f"{place.engine}/")
        if home or ".." in piece.split("/") or (absolute and not inside):
            raise _Refused(
                f"`{piece}` is outside {place.engine}, the only folder a command may name. Name "
                "files from the folder you're in, without `..`. Open the rules and the log with "
                "Read. If it isn't a path, put the script or message it's in in a file"
            )


def _check_program(words: Sequence[str]) -> None:
    """Refuse a command unless it runs something the researcher may run."""
    if not words:
        return
    program, *rest = words
    in_virtualenv = re.fullmatch(r"(?:[^=]*/)?\.venv/bin/([^/=]+)", program)
    name = in_virtualenv.group(1) if in_virtualenv else program
    if name == "time":
        _check_program(rest)
    elif name == "uv":
        _check_uv(rest)
    elif name == "git":
        _check_git(rest)
    elif name == "cd":
        if len(rest) != 1 or rest[0].startswith("-"):
            raise _Refused("give `cd` one folder")
    elif name not in PROGRAMS:
        raise _Refused(
            f"`{program}` isn't a program you may run. These are: cd, git, time, uv, "
            f"{', '.join(PROGRAMS)}"
        )


def _check_uv(words: Sequence[str]) -> None:
    """Allow ``uv sync``, and ``uv run`` with a program the researcher may run."""
    if words[:1] == ["sync"]:
        return
    program = words[3:] if words[1:3] == ["--python", "3.13"] else words[1:]
    if words[:1] != ["run"] or (program and program[0].startswith("-")):
        raise _Refused("use uv only as `uv sync` or `uv run [--python 3.13] <program>`")
    _check_program(program)


def _check_git(words: Sequence[str]) -> None:
    """Allow the listed git commands, on the engine's files and history."""
    if words[:1] == ["--no-pager"]:
        words = words[1:]
    if not words or words[0] not in GIT_COMMANDS:
        given = f"`{words[0]}`" if words else "nothing"
        raise _Refused(f"after `git`, use one of {', '.join(GIT_COMMANDS)}, not {given}")
    for word in words[1:]:
        if re.search(r"\s", word):
            continue  # a message
        if any(_MAIN.match(end) for end in re.split(r"\.{2,3}", word)):
            raise _Refused(
                f"`{word}` has the whole repository in it: compare with lab/main, which has only "
                "the engine and its ledger"
            )
        # git reads <revision>:<path> and :/<path> from the top of the tree, wherever it runs.
        before, colon, path = word.partition(":")
        of_lines = "," in before  # log -L 10,20:<file>
        left_out = not before and path.startswith(("!", "^"))  # diff -- . ':!<file>'
        if not colon or before.startswith("-") or of_lines or left_out:
            continue
        if not f"{path}/".startswith(("./", f"{ENGINE}/")):
            raise _Refused(
                f"`{word}` isn't in {ENGINE}/, the only folder you may name to git: name files "
                "from the folder you're in, or as <revision>:./<file>"
            )


def main() -> int:
    """Check the tool call on stdin, and return the hook's exit code."""
    call = cast("dict[str, object]", json.load(sys.stdin))
    reason = refusal(
        ToolCall(
            tool=cast(str, call["tool_name"]),
            inputs=cast("dict[str, object]", call["tool_input"]),
            cwd=Path(cast(str, call["cwd"])),
        )
    )
    if reason is None:
        return 0
    sys.stderr.write(f"Refused: {reason}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
