"""Tests for socm.utils.misc module."""

import humanfriendly
import pytest
from loguru import logger

from socm.utils.misc import get_query_from_file, get_workflow_entries, parse_memory, read_par_file


@pytest.mark.parametrize(
    ("value", "expected", "warns"),
    [("80GB", 80000, False), ("80G", 80000, False), ("80000", 80000, True), (80000, 80000, True)],
)
def test_parse_memory(value, expected, warns):
    """Memory is converted to MB; a number without a unit is MB, with a warning."""
    messages = []
    sink = logger.add(messages.append, level="WARNING")
    try:
        assert parse_memory(value, "stage1") == expected
    finally:
        logger.remove(sink)

    assert len(messages) == warns
    assert all("stage1" in message and "has no unit" in message for message in messages)


@pytest.mark.parametrize("value", ["abc", "-5GB"])
def test_parse_memory_rejects_invalid_sizes(value):
    """A value that is not a size is an error, not a guess."""
    with pytest.raises(humanfriendly.InvalidSize):
        parse_memory(value, "stage1")


def test_get_workflow_entries_empty_dict():
    """Test get_workflow_entries with empty campaign dict."""
    result = get_workflow_entries({})
    assert result == {}


def test_get_workflow_entries_no_campaign_key():
    """Test get_workflow_entries with dict that has no campaign key."""
    campaign_dict = {"other": {"some": "value"}}
    result = get_workflow_entries(campaign_dict)
    assert result == {}


def test_get_workflow_entries_empty_campaign():
    """Test get_workflow_entries with empty campaign section."""
    campaign_dict = {"campaign": {}}
    result = get_workflow_entries(campaign_dict)
    assert result == {}


def test_get_workflow_entries_simple_workflow():
    """Test get_workflow_entries with a simple workflow."""
    campaign_dict = {
        "campaign": {
            "simple-workflow": {"context": "context.yaml", "output_dir": "output"}
        }
    }

    result = get_workflow_entries(campaign_dict)
    expected = {"simple-workflow": {"context": "context.yaml", "output_dir": "output"}}
    assert result == expected


def test_get_workflow_entries_multiple_workflows():
    """Test get_workflow_entries with multiple simple workflows."""
    campaign_dict = {
        "campaign": {
            "workflow1": {"context": "context1.yaml", "output_dir": "output1"},
            "workflow2": {"context": "context2.yaml", "output_dir": "output2"},
        }
    }

    result = get_workflow_entries(campaign_dict)
    expected = {
        "workflow1": {"context": "context1.yaml", "output_dir": "output1"},
        "workflow2": {"context": "context2.yaml", "output_dir": "output2"},
    }
    assert result == expected


def test_get_workflow_entries_with_subcampaign():
    """Test get_workflow_entries with subcampaign mapping."""
    campaign_dict = {
        "campaign": {
            "ml-null-tests": {
                "context": "context.yaml",
                "area": "area.fits",
                "output_dir": "output/null_tests",
                "mission-tests": {
                    "chunk_nobs": 5,
                    "nsplits": 4,
                },
                "wafer-tests": {
                    "chunk_nobs": 10,
                    "nsplits": 8,
                },
            }
        }
    }

    subcampaign_map = {"ml-null-tests": ["mission-tests", "wafer-tests"]}

    result = get_workflow_entries(campaign_dict, subcampaign_map)

    expected = {
        "ml-null-tests.mission-tests": {
            "chunk_nobs": 5,
            "nsplits": 4,
            "context": "context.yaml",
            "area": "area.fits",
            "output_dir": "output/null_tests",
        },
        "ml-null-tests.wafer-tests": {
            "chunk_nobs": 10,
            "nsplits": 8,
            "context": "context.yaml",
            "area": "area.fits",
            "output_dir": "output/null_tests",
        },
    }
    assert result == expected


def test_get_workflow_entries_common_overrides_specific():
    """Test that common subcampaign config overrides specific workflow config."""
    campaign_dict = {
        "campaign": {
            "test-campaign": {
                "common_param": "common_value",
                "override_param": "common_override",
                "sub-workflow": {
                    "specific_param": "specific_value",
                    "override_param": "specific_override",
                },
            }
        }
    }

    subcampaign_map = {"test-campaign": ["sub-workflow"]}

    result = get_workflow_entries(campaign_dict, subcampaign_map)

    expected = {
        "test-campaign.sub-workflow": {
            "specific_param": "specific_value",
            "override_param": "common_override",  # Common config overwrites specific
            "common_param": "common_value",
        }
    }
    assert result == expected


def test_get_workflow_entries_mixed_workflows():
    """Test get_workflow_entries with mix of direct workflows and subcampaigns."""
    campaign_dict = {
        "campaign": {
            "direct-workflow": {
                "context": "direct.yaml",
                "output_dir": "direct_output",
            },
            "subcampaign": {
                "common_context": "common.yaml",
                "sub1": {"specific_param": "value1"},
                "sub2": {"specific_param": "value2"},
            },
        }
    }

    subcampaign_map = {"subcampaign": ["sub1", "sub2"]}

    result = get_workflow_entries(campaign_dict, subcampaign_map)

    expected = {
        "direct-workflow": {"context": "direct.yaml", "output_dir": "direct_output"},
        "subcampaign.sub1": {
            "specific_param": "value1",
            "common_context": "common.yaml",
        },
        "subcampaign.sub2": {
            "specific_param": "value2",
            "common_context": "common.yaml",
        },
    }
    assert result == expected


def test_get_workflow_entries_skips_non_dict_values():
    """Test that get_workflow_entries skips non-dictionary values."""
    campaign_dict = {
        "campaign": {
            "string_value": "should_be_ignored",
            "int_value": 123,
            "list_value": [1, 2, 3],
            "valid_workflow": {"context": "context.yaml"},
        }
    }

    result = get_workflow_entries(campaign_dict)

    expected = {"valid_workflow": {"context": "context.yaml"}}
    assert result == expected


def test_get_workflow_entries_none_subcampaign_map():
    """Test get_workflow_entries with None subcampaign_map."""
    campaign_dict = {"campaign": {"workflow": {"context": "context.yaml"}}}

    result = get_workflow_entries(campaign_dict, None)

    expected = {"workflow": {"context": "context.yaml"}}
    assert result == expected


def test_get_workflow_entries_missing_subcampaign_workflow():
    """Test behavior when subcampaign references non-existent workflow."""
    campaign_dict = {
        "campaign": {
            "subcampaign": {
                "common_param": "value",
                "existing_workflow": {"specific_param": "specific"},
            }
        }
    }

    subcampaign_map = {"subcampaign": ["existing_workflow", "missing_workflow"]}

    result = get_workflow_entries(campaign_dict, subcampaign_map)

    # Should only include existing workflow
    expected = {
        "subcampaign.existing_workflow": {
            "specific_param": "specific",
            "common_param": "value",
        }
    }
    assert result == expected


def test_get_workflow_entries_non_dict_workflow_config():
    """Test behavior when workflow config creates a non-dict after processing."""
    # This test is designed to cover the isinstance(workflow_config, dict) branch
    # but the current implementation assumes workflow configs are dicts with .copy() method
    # So this is more of a robustness test

    # The only way to get to the isinstance check is if workflow_config somehow
    # becomes non-dict after the copy() and update() operations
    # This is actually difficult with the current implementation since
    # .copy() is called on the value which must be a dict to have that method

    # Let's just document this edge case for now and test a regular case
    campaign_dict = {
        "campaign": {
            "subcampaign": {
                "common_param": "value",
                "workflow_dict": {"specific_param": "specific"},
            }
        }
    }

    subcampaign_map = {"subcampaign": ["workflow_dict"]}

    result = get_workflow_entries(campaign_dict, subcampaign_map)

    # Should include the workflow since it's a proper dict
    expected = {
        "subcampaign.workflow_dict": {
            "specific_param": "specific",
            "common_param": "value",
        }
    }
    assert result == expected


def test_get_query_from_file(mock_queryfile):
    """Test get_query_from_file function."""
    expected = "obs_id IN ('1','2','3')"
    result = get_query_from_file(mock_queryfile)
    assert result == expected


def test_read_par_file_formats(tmp_path):
    """One argument per line: key=value, key + value line, flags, enable/disable, comments."""
    par = tmp_path / "sim.par"
    par.write_text(
        "# comment line\n"
        "--bands=LAT_f090,LAT_f150\n"
        "--sample_rate\n"
        "37\n"
        "\n"
        "--sim_noise.enable\n"
        "--sim_atmosphere.disable\n"
        "--start\n"
        "2025-01-01 00:00:00\n"
        "--site-lat\n"
        "-22.958064\n"
        "--verbose\n"
    )
    assert read_par_file(par) == {
        "bands": "LAT_f090,LAT_f150",
        "sample_rate": "37",
        "sim_noise": True,
        "sim_atmosphere": False,
        "start": "2025-01-01 00:00:00",
        "site-lat": "-22.958064",
        "verbose": True,
    }


def test_read_par_file_repeated_option_becomes_list(tmp_path):
    par = tmp_path / "sched.par"
    par.write_text("--patch\nA,1\n--patch=B,2\n--patch\nC,3\n")
    assert read_par_file(par) == {"patch": ["A,1", "B,2", "C,3"]}


def test_read_par_file_nested_include(tmp_path):
    """Nested @includes resolve relative to the including file, in place."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "base.par").write_text("--bands=LAT_f090\n--patch=A\n")
    par = tmp_path / "main.par"
    par.write_text("@sub/base.par\n--patch=B\n")
    assert read_par_file(par) == {"bands": "LAT_f090", "patch": ["A", "B"]}


def test_read_par_file_flag_before_include(tmp_path):
    """A bare flag followed by an @include is a flag, not a key with the include as value."""
    (tmp_path / "other.par").write_text("--bands=LAT_f090\n")
    par = tmp_path / "main.par"
    par.write_text("--verbose\n@other.par\n")
    assert read_par_file(par) == {"verbose": True, "bands": "LAT_f090"}


def test_read_par_file_stray_value_raises(tmp_path):
    par = tmp_path / "bad.par"
    par.write_text("stray_value\n")
    with pytest.raises(ValueError, match="stray_value"):
        read_par_file(par)


def test_read_par_file_trait_flags_resolve_in_token_order(tmp_path):
    """--op.trait and --op.no_trait are one option; the last flag in the file wins."""
    par = tmp_path / "sim.par"
    par.write_text("--mapmaker.write_map\n--mapmaker.no_write_map\n")
    assert read_par_file(par) == {"mapmaker.write_map": False}

    par.write_text("--mapmaker.no_write_map\n--mapmaker.write_map\n")
    assert read_par_file(par) == {"mapmaker.write_map": True}
