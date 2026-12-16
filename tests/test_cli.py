"""Tests for socm CLI that don't require radical.pilot."""

from unittest.mock import Mock, patch

import pytest
import toml
import yaml

from socm.__main__ import get_parser
from socm.execs import SUBCOMMANDS
from socm.workflows.ml_null_tests.base import NullTestWorkflow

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


ML_MAPMAKING = {"context": "ctx", "area": "area", "output_dir": "out", "preprocess_config": "pre"}


def _campaign_workflows(path, command, option, config, dump):
    """Run ``command`` on ``config`` and return the workflows it creates."""
    with open(path, "w") as f:
        dump(config, f)
    args = get_parser().parse_args([command, option, str(path)])
    with patch("socm.bookkeeper.Bookkeeper") as bookkeeper, patch("socm.workflows.ml_mapmaking._load_context"):
        SUBCOMMANDS[command]._main(args)
    return list(bookkeeper.call_args.kwargs["campaign"].workflows)


@pytest.mark.parametrize(
    ("command", "option", "section", "stage", "dump"),
    [
        (
            "lat-mapmaking",
            "--toml",
            "campaign",
            {"ml-mapmaking": ML_MAPMAKING},
            toml.dump,
        ),
        ("spectra", "--yaml", "stages", {"s1": {"executable": "x", "script": "x", "depends": None}}, yaml.safe_dump),
        ("lat-sims", "--yaml", "stages", {"s1": {"type": "shell-script", "script": "x"}}, yaml.safe_dump),
    ],
)
def test_memory_without_a_unit_is_mb(tmp_path, command, option, section, stage, dump):
    """Every campaign command reads a bare memory number as MB."""
    stage = {name: {**values, "resources": {**RESOURCES, "memory": "80000"}} for name, values in stage.items()}
    config = {"campaign": dict(CAMPAIGN)}
    config.setdefault(section, {}).update(stage)

    (workflow,) = _campaign_workflows(tmp_path / "campaign", command, option, config, dump)

    assert workflow.resources.memory == 80000


def test_spectra_stages_can_share_resources(tmp_path):
    """Stages using one YAML anchor for their resources each get the converted values once."""
    stage = {"executable": "x", "script": "x", "depends": None, "resources": RESOURCES}
    config = {"campaign": CAMPAIGN, "stages": {"s1": stage, "s2": dict(stage)}}  # dumped with an anchor

    workflows = _campaign_workflows(tmp_path / "campaign", "spectra", "--yaml", config, yaml.safe_dump)

    assert [(w.resources.memory, w.resources.runtime) for w in workflows] == [(1000, 10), (1000, 10)]


def test_null_tests_can_share_resources(tmp_path):
    """Null tests using the resources table of their subcampaign each get the converted values once."""
    names = ["mission-tests", "wafer-tests"]
    config = {"campaign": {**CAMPAIGN, "ml-null-tests": {"resources": RESOURCES, **{name: {} for name in names}}}}
    factories = {f"ml-null-tests.{name}": Mock(**{"get_workflows.return_value": []}) for name in names}

    with patch.dict("socm.execs.mapmaking.registered_workflows", factories):
        _campaign_workflows(tmp_path / "campaign", "lat-mapmaking", "--toml", config, toml.dump)

    for factory in factories.values():
        resources = factory.get_workflows.call_args.args[0]["resources"]
        assert (resources["memory"], resources["runtime"]) == (1000, 10)


@pytest.mark.parametrize(
    ("campaign", "table", "expected"),
    [
        ({"base-path": "/campaign"}, {}, "/campaign"),
        ({"base-path": "/campaign"}, {"base-path": "/table"}, "/table"),
        ({}, {}, None),
    ],
)
def test_mapmaking_workflows_use_the_base_path(tmp_path, campaign, table, expected):
    """Mapmaking workflows and null tests run under ``base-path``, which is not a make-ml-map option."""
    with patch("socm.workflows.ml_null_tests.base.Context"):
        null_test = NullTestWorkflow(**ML_MAPMAKING, name="split")
    factory = Mock(**{"get_workflows.return_value": [null_test]})
    config = {
        "campaign": {
            **CAMPAIGN,
            **campaign,
            "ml-mapmaking": {**ML_MAPMAKING, **table, "resources": dict(RESOURCES)},
            "ml-null-tests": {"mission-tests": {**table, "resources": dict(RESOURCES)}},
        }
    }

    with patch.dict("socm.execs.mapmaking.registered_workflows", {"ml-null-tests.mission-tests": factory}):
        workflows = _campaign_workflows(tmp_path / "campaign", "lat-mapmaking", "--toml", config, toml.dump)

    assert len(workflows) == 2
    for workflow in workflows:
        assert getattr(workflow, "base_path", None) == expected
        assert not [arg for arg in workflow.get_arguments() if "base" in arg]
    assert "base-path" not in factory.get_workflows.call_args.args[0]
