"""Guard: command names quoted in doctor hints and user-facing fix strings
must resolve in the real Click CLI tree (#1369).

`apx-agent scaffold` (and the other pre-move top-level names) is rejected at
runtime with "'scaffold' moved. Use: apx-agent agents scaffold", so any hint
that still names it sends the user to a command that cannot run. This test
extracts backticked `apx-agent ...` commands from the modules that emit
doctor/fix/user-facing messages and asserts each one resolves against the
live Click tree, with the moved-command map treated as "must not be used".
Offline, no workspace, no network.
"""
from __future__ import annotations

import re
from pathlib import Path

import click

from apx_agent.cli import _MOVED_COMMANDS, main

_SRC = Path(__file__).resolve().parents[1] / "src" / "apx_agent"

# Modules whose strings reach the user (doctor output, logs, dev UI, deploy
# messages). Extend when a module gains user-facing command hints.
_SCANNED = (
    "_doctor.py",
    "data_agent.py",
    "_dev.py",
    "_ui_edit.py",
    "_ui_setup.py",
    "_meta.py",
    "_topology.py",
    "_dev_routes/deploy.py",
)

# A backticked (single or double) `apx-agent <word> [<word> ...]` command.
# Words are CLI-ish tokens only; placeholders (<name>), flags (--target) and
# prose stop the capture.
_BACKTICKED_COMMAND = re.compile(r"`+(apx-agent(?:\s+[a-zA-Z][\w-]*)+)`+")


def _extract(path: Path) -> list[str]:
    return _BACKTICKED_COMMAND.findall(path.read_text(encoding="utf-8"))


def _resolve(tokens: list[str]) -> str | None:
    """Return None when the command resolves, else why it does not.

    Walks the Click tree token by token. A token that names a moved top-level
    command is a hard failure (the CLI rejects it with a "moved" error). The
    first token that is neither a subcommand nor moved is treated as a
    positional argument (project name, placeholder text, …) and ends the
    walk — hints legitimately include arguments.
    """
    node: click.Command = main
    if not tokens:
        return "no subcommand named"
    for index, token in enumerate(tokens):
        if isinstance(node, click.Group) and token in node.commands:
            node = node.commands[token]
            continue
        # Not a subcommand here. A name the CLI rejects with a "moved" error
        # must never appear where a subcommand was expected — unless it is
        # genuinely a subcommand at this position (handled above), e.g.
        # `agents deploy` is fine even though bare `deploy` moved.
        if token in _MOVED_COMMANDS:
            return f"'{token}' moved — use {_MOVED_COMMANDS[token]!r}"
        if index == 0:
            return f"'{token}' is not a command"
        break  # positional argument — the command path resolved
    return None


def test_quoted_commands_resolve_in_the_cli_tree():
    failures: list[str] = []
    checked = 0
    for rel in _SCANNED:
        path = _SRC / rel
        for command in _extract(path):
            checked += 1
            tokens = command.split()[1:]  # drop "apx-agent"
            problem = _resolve(tokens)
            if problem is not None:
                failures.append(f"{rel}: `{command}` — {problem}")
    assert checked > 0, "extraction found nothing — the regex or paths broke"
    assert not failures, "stale command names in user-facing hints:\n" + "\n".join(failures)


def test_no_bare_apx_moved_command_in_hints():
    """`apx scaffold` / `apx deploy` (no `-agent`) never existed as a binary —
    the only console script is `apx-agent`."""
    bare = re.compile(r"`+apx\s+(" + "|".join(re.escape(k) for k in _MOVED_COMMANDS) + r")\b")
    offenders = [
        f"{rel}: {match.group(0)}"
        for rel in _SCANNED
        for match in bare.finditer((_SRC / rel).read_text(encoding="utf-8"))
    ]
    assert not offenders, "bare `apx` moved commands in user-facing hints:\n" + "\n".join(offenders)


def test_the_guard_itself_catches_a_moved_command():
    # The resolver must reject exactly the drift this test exists for.
    assert _resolve(["scaffold"]) is not None
    assert _resolve(["deploy", "--target", "apps"]) is not None
    assert _resolve(["agents", "scaffold", "my-agent"]) is None
    assert _resolve(["agents", "deploy", "--target", "apps"]) is None
    assert _resolve(["doctor"]) is None
