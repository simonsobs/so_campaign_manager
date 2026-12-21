"""Tests for socm.pilot.launch."""

import subprocess

import pytest

from socm.pilot.launch import (
    STEP_ID_FILE,
    LaunchProfile,
    ResourceHandler,
    SrunLauncher,
    register_handler,
    registered_handlers,
)
from socm.pilot.task import TaskDescription
from socm.resources import PerlmutterResource, TigerResource


def _options(cmd):
    """Return the srun options (everything before the payload)."""
    return cmd[1:cmd.index("bash")]


def test_cpu_and_memory_arguments():
    task = TaskDescription(uid="t", executable="x", ranks=4, cores_per_rank=3, mem_per_rank=1000)
    cmd = SrunLauncher(LaunchProfile()).command(task, "/out")

    assert cmd[0] == "srun"
    assert _options(cmd) == [
        "--job-name=t",
        "--ntasks=4",
        "--cpus-per-task=3",
        "--exact",
        "--cpu-bind=cores",
        "--mem-per-cpu=334M",
        "--export=ALL",
    ]


def test_memory_defaults():
    task = TaskDescription(uid="t", executable="x")
    assert not any(o.startswith("--mem") for o in _options(SrunLauncher(LaunchProfile()).command(task, "/o")))

    profile = LaunchProfile(default_mem_per_cpu=2000)
    assert "--mem-per-cpu=2000M" in _options(SrunLauncher(profile).command(task, "/o"))


def test_cpu_bind_can_be_disabled_or_changed():
    task = TaskDescription(uid="t", executable="x")
    assert not any(o.startswith("--cpu-bind") for o in _options(SrunLauncher(LaunchProfile(cpu_bind=None)).command(task, "/o")))
    assert "--cpu-bind=none" in _options(SrunLauncher(TigerResource().launch).command(task, "/o"))


def test_sandbox_and_extra_srun_args():
    task = TaskDescription(uid="t", executable="x", sandbox="/work/t")
    cmd = SrunLauncher(LaunchProfile(srun_args=["--network=foo"])).command(task, "/o")
    assert _options(cmd)[-2:] == ["--chdir=/work/t", "--network=foo"]


def test_srun_args_can_override_export():
    """``srun`` uses the last value of a repeated option."""
    task = TaskDescription(uid="t", executable="x")
    options = _options(SrunLauncher(LaunchProfile(srun_args=["--export=NONE"])).command(task, "/o"))
    assert [o for o in options if o.startswith("--export")] == ["--export=ALL", "--export=NONE"]


def test_openmp_environment_and_task_overrides():
    launcher = SrunLauncher(LaunchProfile())
    task = TaskDescription(uid="t", executable="x", cores_per_rank=6, environment={"OMP_PROC_BIND": "spread", "A": "1"})
    assert launcher.environment(task) == {
        "OMP_NUM_THREADS": "6",
        "OMP_PLACES": "cores",
        "OMP_PROC_BIND": "spread",
        "A": "1",
    }

    task = TaskDescription(uid="t", executable="x", cores_per_rank=6, threading="none")
    assert launcher.environment(task) == {}


def test_gpu_requires_gpu_handler():
    task = TaskDescription(uid="t", executable="x", gpus_per_rank=2)
    with pytest.raises(ValueError, match="GPUs"):
        SrunLauncher(TigerResource().launch).validate(task)

    cmd = SrunLauncher(PerlmutterResource().launch).command(task, "/o")
    assert "--gpus-per-task=2" in cmd
    assert "--gpu-bind=closest" in cmd


def test_unknown_handler_raises():
    with pytest.raises(KeyError):
        SrunLauncher(LaunchProfile(handlers=["cpu", "quantum"]))


def test_custom_handler_registration():
    @register_handler
    class NetworkHandler(ResourceHandler):
        name = "test-network"

        def validate(self, task, profile):
            if task.ranks > 8:
                raise ValueError("too many ranks")

        def srun_args(self, task, profile):
            return ["--network=single_node_vni"]

        def environment(self, task, profile):
            return {"FI_PROVIDER": "cxi"}

    try:
        launcher = SrunLauncher(LaunchProfile(handlers=["cpu", "test-network"]))
        task = TaskDescription(uid="t", executable="x")
        assert "--network=single_node_vni" in launcher.command(task, "/o")
        assert launcher.environment(task)["FI_PROVIDER"] == "cxi"
        with pytest.raises(ValueError, match="too many ranks"):
            launcher.validate(TaskDescription(uid="t", executable="x", ranks=9))
    finally:
        registered_handlers.pop("test-network")


def _run_payload(cmd, tmp_path):
    payload = cmd[cmd.index("bash"):]
    env = {"PATH": "/usr/bin:/bin", "SLURM_JOB_ID": "11", "SLURM_STEP_ID": "3", "SLURM_PROCID": "0"}
    return subprocess.run(payload, check=False, env=env, cwd=tmp_path, capture_output=True, text=True)


def test_profile_modules_default_empty():
    assert LaunchProfile().modules == []


def test_payload_records_step_id_and_keeps_exit_code(tmp_path):
    task = TaskDescription(uid="t", executable="sh", arguments=["-c", "echo 'a b'; exit 3"])
    result = _run_payload(SrunLauncher(LaunchProfile()).command(task, str(tmp_path)), tmp_path)

    assert result.returncode == 3
    assert result.stdout == "a b\n"
    assert (tmp_path / STEP_ID_FILE).read_text().strip() == "11.3"


def test_payload_pre_exec_failure_stops_task(tmp_path):
    task = TaskDescription(uid="t", executable="touch", arguments=["ran"], pre_exec=["echo pre", "false"])
    result = _run_payload(SrunLauncher(LaunchProfile()).command(task, str(tmp_path)), tmp_path)

    assert result.returncode != 0
    assert result.stdout == "pre\n"
    assert not (tmp_path / "ran").exists()


def test_payload_splits_the_executable_but_not_the_arguments(tmp_path):
    """Workflows may set options in ``executable``, e.g. ``"python -u"`` in SpectraWorkflow."""
    task = TaskDescription(uid="t", executable="sh -u", arguments=["-c", 'echo "$1"', "sh", "a b"])
    result = _run_payload(SrunLauncher(LaunchProfile()).command(task, str(tmp_path)), tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "a b\n"
