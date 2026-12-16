"""Tests for socm.pilot.task."""

from unittest.mock import Mock

import pytest

from socm.core.models import ResourceSpec, Workflow
from socm.pilot.task import TaskDescription


def _workflow(**resources):
    workflow = Mock(spec=Workflow)
    workflow.id = 7
    workflow.name = "ml-mapmaking"
    workflow.executable = "so-site-pipeline"
    workflow.subcommand = "make-ml-map"
    workflow.environment = {"FOO": "bar"}
    workflow.base_path = "/scratch/run"
    workflow.resources = ResourceSpec(**resources)
    workflow.get_arguments = Mock(return_value=["--maxiter", 10])
    return workflow


def test_from_workflow_maps_resources_and_payload():
    task = TaskDescription.from_workflow(_workflow(ranks=4, threads=8, memory=1001))

    assert task.uid == "workflow.7"
    assert task.executable == "so-site-pipeline"
    assert task.arguments == ["make-ml-map", "--maxiter", "10"]
    assert task.environment == {"FOO": "bar"}
    assert task.sandbox == "/scratch/run/ml-mapmaking.7"
    assert task.ranks == 4
    assert task.cores_per_rank == 8
    # Workflow memory is the total in MB: split per rank, rounded up.
    assert task.mem_per_rank == 251
    assert task.gpus_per_rank == 0
    assert task.cores == 32
    assert task.memory == 1004


def test_from_workflow_without_memory_or_sandbox():
    workflow = _workflow(ranks=2, threads=1)
    workflow.base_path = None
    workflow.subcommand = ""
    workflow.environment = None

    task = TaskDescription.from_workflow(workflow, uid="custom")

    assert task.uid == "custom"
    assert task.arguments == ["--maxiter", "10"]
    assert task.mem_per_rank is None
    assert task.memory == 0
    assert task.sandbox is None
    assert task.environment == {}


def test_sandbox_root_is_the_default_for_base_path():
    workflow = _workflow()
    assert TaskDescription.from_workflow(workflow, sandbox_root="/session").sandbox == "/scratch/run/ml-mapmaking.7"
    workflow.base_path = None
    assert TaskDescription.from_workflow(workflow, sandbox_root="/session").sandbox == "/session/ml-mapmaking.7"


def test_relative_base_path_starts_where_socm_was_started(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    workflow = _workflow()
    workflow.base_path = "runs"
    assert TaskDescription.from_workflow(workflow).sandbox == str(tmp_path / "runs" / "ml-mapmaking.7")


def test_output_files_are_in_the_sandbox():
    task = TaskDescription.from_workflow(_workflow())
    assert task.stdout_path == "/scratch/run/ml-mapmaking.7/workflow.7.out"
    assert task.stderr_path == "/scratch/run/ml-mapmaking.7/workflow.7.err"


def test_from_workflow_reads_gpus_from_extra_resources():
    task = TaskDescription.from_workflow(_workflow(ranks=2, threads=4, gpus=1))
    assert task.gpus_per_rank == 1


def test_task_is_json_round_trippable():
    task = TaskDescription(uid="t", executable="x", ranks=2, mem_per_rank=10)
    assert TaskDescription(**task.model_dump()) == task


@pytest.mark.parametrize("field", ["ranks", "cores_per_rank"])
def test_task_rejects_non_positive_counts(field):
    # pydantic's ValidationError is a ValueError.
    with pytest.raises(ValueError):
        TaskDescription(uid="t", executable="x", **{field: 0})
