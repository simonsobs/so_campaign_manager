"""Tests for socm CLI that don't require radical.pilot."""

from unittest.mock import patch

import pytest
import toml
import yaml

from socm.__main__ import get_parser
from socm.execs import SUBCOMMANDS

CAMPAIGN = {"deadline": "2h", "execution_schema": "remote", "requested_resources": 100}
RESOURCES = {"ranks": 1, "threads": 1, "memory": "1GB", "runtime": "10m"}
SPECTRA = {
    "campaign": CAMPAIGN,
    "stages": {"spectra": {"executable": "python", "script": "run.py", "depends": None, "resources": RESOURCES}},
}
LAT_SIMS = {
    "campaign": CAMPAIGN,
    "stages": {"prepare": {"type": "shell-script", "script": "run.sh", "resources": RESOURCES}},
}


class TestCLIHelp:
    """Test that CLI help works without radical.pilot installed."""

    def test_parser_structure(self):
        """Test that the argument parser is correctly structured."""
        from socm.__main__ import get_parser

        parser = get_parser()

        # Check subparsers exist
        assert parser._subparsers is not None

        # Parse help flag to verify parser works
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["--help"])
        assert exc_info.value.code == 0

    def test_main_help_output(self, capsys):
        """Test that main --help output contains expected content."""
        from socm.__main__ import get_parser

        parser = get_parser()

        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["--help"])

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "Run the SO campaign" in captured.out
        assert "lat-mapmaking" in captured.out

    def test_subcommand_help_output(self, capsys):
        """Test that lat-mapmaking --help output contains expected content."""
        from socm.__main__ import get_parser

        parser = get_parser()

        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["lat-mapmaking", "--help"])

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "--toml" in captured.out
        assert "--dry-run" in captured.out

    def test_subcommand_parser_arguments(self):
        """Test that lat-mapmaking subcommand has correct arguments."""
        from socm.__main__ import get_parser

        parser = get_parser()

        # Parse with required args to check structure
        args = parser.parse_args(["lat-mapmaking", "-t", "test.toml"])
        assert args.toml == "test.toml"
        assert args.dry_run is False

    def test_dry_run_flag(self):
        """Test that dry-run flag is correctly parsed."""
        from socm.__main__ import get_parser

        parser = get_parser()

        args = parser.parse_args(["lat-mapmaking", "-t", "test.toml", "--dry-run"])
        assert args.dry_run is True

    def test_enactor_flag(self):
        """Test that the enactor defaults to RADICAL-Pilot and accepts slurm."""
        import pytest

        from socm.__main__ import get_parser

        parser = get_parser()

        assert parser.parse_args(["lat-mapmaking", "-t", "test.toml"]).enactor == "rp"
        args = parser.parse_args(["lat-mapmaking", "-t", "test.toml", "--enactor", "slurm"])
        assert args.enactor == "slurm"
        with pytest.raises(SystemExit):
            parser.parse_args(["lat-mapmaking", "-t", "test.toml", "--enactor", "pbs"])

    def test_no_radical_import_at_parser_level(self):
        """Test that importing the parser doesn't trigger radical imports."""
        # This test verifies that we can import and use the parser
        # without radical.pilot being available (lazy import pattern)
        from socm.__main__ import get_parser
        from socm.execs import SUBCOMMANDS

        # These should work without radical
        parser = get_parser()
        assert "lat-mapmaking" in SUBCOMMANDS
        assert parser is not None


@pytest.mark.parametrize(
    ("command", "option", "config", "dump"),
    [
        ("lat-mapmaking", "--toml", {"campaign": CAMPAIGN}, toml.dump),
        ("spectra", "--yaml", SPECTRA, yaml.safe_dump),
        ("lat-sims", "--yaml", LAT_SIMS, yaml.safe_dump),
    ],
)
@pytest.mark.parametrize(("extra", "expected"), [([], "rp"), (["--enactor", "slurm"], "slurm")])
def test_enactor_option_reaches_the_bookkeeper(tmp_path, command, option, config, dump, extra, expected):
    """Every campaign command passes the selected enactor to the bookkeeper."""
    path = tmp_path / "campaign"
    with open(path, "w") as f:
        dump(config, f)
    args = get_parser().parse_args([command, option, str(path), *extra])

    with patch("socm.bookkeeper.Bookkeeper") as bookkeeper:
        SUBCOMMANDS[command]._main(args)

    assert bookkeeper.call_args.kwargs["enactor"] == expected
    bookkeeper.return_value.run.assert_called_once_with()
