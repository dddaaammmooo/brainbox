"""Tests for the ``compumedics`` command that gathers the tools of all Compumedics devices."""

from __future__ import annotations

import importlib
import logging
import sys

import pytest

from acquisition.compumedics import cli


def test_every_device_adds_its_command(capsys: pytest.CaptureFixture[str]) -> None:
    """The help lists all devices, and each of them has help of its own."""
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--help"])
    assert stopped.value.code == 0
    text = capsys.readouterr().out
    assert "``" not in text, "documentation markup does not belong in a help text"
    for name in cli.DEVICES:
        assert name in text
        with pytest.raises(SystemExit) as stopped:
            cli.main([name, "--help"])
        assert stopped.value.code == 0
        assert name in capsys.readouterr().out


def test_defect_in_a_device_module_is_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """A module that cannot be imported is an error, not a device that silently disappears."""
    monkeypatch.setitem(sys.modules, "acquisition.compumedics.siesta.cli", None)
    with pytest.raises(ImportError):
        cli.main(["--help"])


def test_a_command_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    """Without a device, the usage is shown and the exit code is that of a wrong command line."""
    with pytest.raises(SystemExit) as stopped:
        cli.main([])
    assert stopped.value.code == 2
    assert "usage: compumedics" in capsys.readouterr().err


@pytest.mark.parametrize(("options", "level"), [([], logging.INFO), (["-v"], logging.DEBUG)])
def test_command_runs_and_its_result_is_the_exit_code(
    monkeypatch: pytest.MonkeyPatch, options: list[str], level: int
) -> None:
    """The command gets its arguments, ``-v`` turns on debug messages, and the exit code is passed on."""
    levels: list[int] = []
    monkeypatch.setattr(logging, "basicConfig", lambda **settings: levels.append(settings["level"]))

    class Module:
        """Stand-in for a device's ``cli`` module."""

        @staticmethod
        def register(subparsers: object) -> None:
            """Add a command that returns its argument."""
            parser = subparsers.add_parser("fake")  # type: ignore[attr-defined]
            parser.add_argument("code", type=int)
            parser.set_defaults(func=lambda args: args.code)

    monkeypatch.setattr(cli, "DEVICES", ("fake",))
    monkeypatch.setattr(importlib, "import_module", lambda name: Module)
    assert cli.main([*options, "fake", "7"]) == 7
    assert levels == [level]
