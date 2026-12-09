"""The command line loads at all. Two subcommands with the same name made
argparse refuse to build the parser, so every `ophelia` command (start,
update included) crashed on the phone."""

from __future__ import annotations

import argparse

import pytest

from ophelia import cli



def test_every_command_and_subcommand_loads(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    for name in ("start", "update", "migrate", "auth", "backup", "mcp"):
        assert name in out


@pytest.mark.parametrize("cmd", [
    ["migrate", "export", "--help"], ["migrate", "import", "--help"],
    ["migrate", "harden", "--help"], ["migrate", "hermes", "--help"],
    ["auth", "openai", "--help"], ["update", "--help"], ["mcp", "--help"], ["start", "--help"],
])
def test_subcommand_help(cmd):
    with pytest.raises(SystemExit) as e:
        cli.main(cmd)
    assert e.value.code == 0
