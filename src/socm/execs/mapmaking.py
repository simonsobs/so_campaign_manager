from argparse import ArgumentParser, Namespace

import humanfriendly
import toml

from socm.core.models import DAG, Campaign
from socm.utils.misc import get_workflow_entries, parse_comma_separated_fields, parse_memory
from socm.workflows import registered_workflows, subcampaign_map


def get_parser(parser: ArgumentParser) -> ArgumentParser:
    """
    Add mapmaking subcommand arguments to the given parser.

    Parameters
    ----------
    parser : ArgumentParser
        The subparser to configure with mapmaking-specific arguments.

    Returns
    -------
    ArgumentParser
        The configured argument parser.
    """
    parser.add_argument(
        "--toml",
        "-t",
        type=str,
        required=True,
        help="Path to the configuration file for the workflow.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Enable dry run for faster development. This flag does not actually run the campaign.",
    )
    parser.add_argument(
        "--enactor",
        choices=["rp", "slurm"],
        default="rp",
        help="Execution backend: RADICAL-Pilot ('rp') or the native pilot ('slurm').",
    )
    return parser


def _main(args: Namespace) -> None:
    """
    Execute the mapmaking campaign from a TOML configuration.

    Parses the TOML config, creates workflow instances, builds a campaign
    DAG, and runs the campaign through the Bookkeeper.

    Parameters
    ----------
    args : Namespace
        Parsed command-line arguments containing ``toml``, ``dry_run`` and ``enactor``.
    """
    # Import here to avoid loading radical.pilot at CLI startup (not available on macOS)
    from socm.bookkeeper import Bookkeeper

    config = toml.load(args.toml)
    config = parse_comma_separated_fields(config=config, fields_to_parse=["maxiter", "downsample"])
    workflows_configs = get_workflow_entries(config, subcampaign_map=subcampaign_map)
    campaign_dag = DAG()
    last_workflow_id = 1
    for workflow_type, workflow_config in workflows_configs.items():
        if workflow_type in registered_workflows:
            # Workflows can share one resources table; copy it, so it is converted only once.
            workflow_config["resources"] = dict(workflow_config["resources"])
            workflow_config["resources"]["memory"] = parse_memory(workflow_config["resources"]["memory"], workflow_type)
            workflow_config["resources"]["runtime"] = (
                humanfriendly.parse_timespan(workflow_config["resources"]["runtime"])
                / 60
            )  # in minutes
            base_path = workflow_config.pop("base-path", None) or config["campaign"].get("base-path")
            workflow_factory = registered_workflows[workflow_type]
            tmp_workflows = workflow_factory.get_workflows(workflow_config)
            for workflow in tmp_workflows:
                workflow.id = last_workflow_id  # Assign a unique ID to each workflow
                if base_path:
                    workflow.base_path = base_path
                campaign_dag.add_workflow(workflow=workflow)
                last_workflow_id += 1
                # workflows.append(workflow)

    policy = config["campaign"].get("policy", "time")
    target_resource = config["campaign"].get("resource", "tiger3")

    campaign = Campaign(
        id=1,
        workflows=campaign_dag,
        campaign_policy=policy,
        deadline=config["campaign"]["deadline"],
        execution_schema=config["campaign"]["execution_schema"],
        requested_resources=config["campaign"]["requested_resources"],
        target_resource=target_resource,
        base_path=config["campaign"].get("base-path"),
    )

    # This main class to execute the campaign to a resource.
    b = Bookkeeper(
        campaign=campaign,
        policy=policy,
        target_resource=target_resource,
        deadline=humanfriendly.parse_timespan(config["campaign"]["deadline"]) / 60,
        dryrun=args.dry_run,
        enactor=args.enactor,
    )

    b.run()
