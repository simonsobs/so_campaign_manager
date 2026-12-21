"""Tests for socm.enactor.slurm_enactor (native pilot client)."""

import os
import shlex
import sys
import threading
import time
from pathlib import Path
from unittest import mock
from unittest.mock import Mock

import pytest
from loguru import logger

from socm.core.models import Resource, ResourceSpec, Workflow
from socm.enactor.slurm_enactor import SlurmEnactor
from socm.pilot.launch import LaunchProfile
from socm.resources import TigerResource
from socm.utils.states import States

# The start-up error names the pilot's pilot.out.
_FAILED_TO_START = r"failed to start: .*; see .*/pilot\.0001/pilot\.out$"


# --------------------------------------------------------------------------- #
# Fixtures and helpers
# --------------------------------------------------------------------------- #
@pytest.fixture
def resource():
    """A one-node resource with 8 cores, matching the fake allocation."""
    return Resource(
        name="test",
        nodes=4,
        cores_per_node=8,
        memory_per_node=64000,
        launch=LaunchProfile(account="acct", pre_exec=["echo pre-exec"]),
    )


def _workflow(wid, script, ranks=1, threads=1, **resources):
    workflow = Mock(spec=Workflow)
    workflow.id = wid
    workflow.name = f"wf{wid}"
    workflow.executable = "sh"
    workflow.subcommand = ""
    workflow.environment = None
    workflow.base_path = None
    workflow.resources = ResourceSpec(ranks=ranks, threads=threads, **resources)
    workflow.get_arguments = Mock(return_value=["-c", script])
    return workflow


class Recorder:
    """Collect enactor callbacks the way the bookkeeper does."""

    def __init__(self):
        self.states = {}
        self.step_ids = {}
        self.lock = threading.Lock()

    def state_update_cb(self, workflow_ids, new_state, **kwargs):
        with self.lock:
            for wid in workflow_ids:
                self.states[wid] = new_state

    def workflowid_update_cb(self, workflow_ids, step_ids, **kwargs):
        with self.lock:
            for wid, sid in zip(workflow_ids, step_ids):
                self.step_ids[wid] = sid

    def wait_final(self, wids, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.lock:
                if all(self.states.get(w) in (States.DONE, States.FAILED) for w in wids):
                    return
            time.sleep(0.05)
        raise AssertionError(f"workflows not final: {self.states}")


def _enactor(tmp_path, **kwargs):
    kwargs.setdefault("poll_interval", 0.05)
    kwargs.setdefault("queue_poll_interval", 0.1)
    kwargs.setdefault("stop_timeout", 10)
    enactor = SlurmEnactor(sid="socm.session.test", sandbox_root=str(tmp_path / "sandbox"), **kwargs)
    recorder = Recorder()
    enactor.register_state_cb(recorder.state_update_cb)
    enactor.register_state_cb(recorder.workflowid_update_cb)
    return enactor, recorder


# --------------------------------------------------------------------------- #
# Unit tests
# --------------------------------------------------------------------------- #
def test_batch_script(tmp_path, resource, monkeypatch):
    monkeypatch.setenv("SOCM_SLURM_QOS", "vshort")
    enactor, _ = _enactor(tmp_path)
    profile = enactor._profile(resource)
    from socm.pilot.channel import FileChannel

    channel = FileChannel(str(tmp_path / "p"))
    script = Path(enactor._write_batch_script(channel, profile, nodes=3, walltime=90)).read_text()

    assert script.startswith("#!/bin/bash\n")
    assert "--mem" not in script  # Tiger rejects --mem=0
    for line in (
        "#SBATCH --job-name=socm.socm.session.test",
        "#SBATCH --nodes=3",
        "#SBATCH --time=90",
        f"#SBATCH --output={channel.root}/pilot.out",
        "#SBATCH --account=acct",
        "#SBATCH --qos=vshort",
        "#SBATCH --exclusive",
        "echo pre-exec",
        f"-m socm.pilot.agent {channel.root}",
    ):
        assert line in script
    assert "--partition" not in script
    assert script.index("echo pre-exec") < script.index("exec ")


def test_profile_environment_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("SOCM_SLURM_ACCOUNT", "other")
    monkeypatch.setenv("SOCM_SLURM_PARTITION", "cpu")
    enactor, _ = _enactor(tmp_path)
    profile = enactor._profile(TigerResource())
    assert (profile.account, profile.partition, profile.cpu_bind) == ("other", "cpu", "none")
    # The resource's own profile is untouched.
    assert TigerResource().launch.account == "simonsobs"


@pytest.mark.parametrize(
    ("env", "request_qos", "planned", "fallback", "expected"),
    [
        ("override", True, "planned", "fallback", "override"),
        ("override", False, None, None, "override"),
        (None, True, "planned", "fallback", "planned"),
        (None, True, None, "fallback", "fallback"),
        (None, True, None, None, None),
        (None, False, "planned", "fallback", "fallback"),
        (None, False, "planned", None, None),
        ("", True, "planned", "fallback", "planned"),
        ("", False, "planned", "fallback", "fallback"),
    ],
)
def test_profile_qos_precedence(
    tmp_path, resource, monkeypatch, env, request_qos, planned, fallback, expected
):
    if env is None:
        monkeypatch.delenv("SOCM_SLURM_QOS", raising=False)
    else:
        monkeypatch.setenv("SOCM_SLURM_QOS", env)
    enactor, _ = _enactor(tmp_path)
    resource = _with_profile(resource, request_qos=request_qos, qos=fallback)

    assert enactor._profile(resource, planned).qos == expected
    # The resource's own profile is untouched.
    assert resource.launch.qos == fallback


@mock.patch("socm.enactor.slurm_enactor.subprocess.run")
def test_submit_parses_job_id(mocked_run, tmp_path):
    enactor, _ = _enactor(tmp_path)
    mocked_run.return_value = Mock(returncode=0, stdout="123456;tiger\n", stderr="")
    assert enactor._submit("script") == "123456"
    assert mocked_run.call_args[0][0] == ["sbatch", "--parsable", "script"]

    mocked_run.return_value = Mock(returncode=1, stdout="", stderr="invalid account")
    with pytest.raises(RuntimeError, match="invalid account"):
        enactor._submit("script")

    mocked_run.return_value = Mock(returncode=0, stdout="garbage", stderr="")
    with pytest.raises(RuntimeError, match="job ID"):
        enactor._submit("script")


def test_sandbox_variable_keeps_sessions_apart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # the enactor writes its log below the current directory
    monkeypatch.setenv("SOCM_PILOT_SANDBOX", str(tmp_path))
    roots = [SlurmEnactor(sid=sid)._sandbox_root for sid in ("one", "two")]
    assert roots == [str(tmp_path / "one"), str(tmp_path / "two")]


def test_enact_without_pilot_fails_workflow(tmp_path):
    enactor, recorder = _enactor(tmp_path)
    enactor.enact([_workflow(1, "true")])
    assert recorder.states == {1: States.FAILED}
    assert enactor.get_status(1) == {1: States.FAILED}
    assert enactor._to_monitor == []


# --------------------------------------------------------------------------- #
# End-to-end tests with fake SLURM commands
# --------------------------------------------------------------------------- #
def test_batch_pilot_end_to_end(fake_slurm, tmp_path, resource):
    enactor, recorder = _enactor(tmp_path)
    try:
        enactor.setup(resource=resource, walltime=10, cores=8, execution_schema="batch")
        pilot = enactor._pilot
        assert pilot.job_id == "4242"
        assert pilot.owns_job

        workflows = [
            _workflow(1, "echo one", ranks=2, threads=2, memory=1000),
            _workflow(2, "exit 4", threads=4),
        ]
        enactor.enact(workflows)
        assert recorder.states == {1: States.EXECUTING, 2: States.EXECUTING}
        recorder.wait_final([1, 2])

        # More work arrives while the pilot is alive.
        enactor.enact([_workflow(3, "echo three"), workflows[0]])
        recorder.wait_final([3])

        assert recorder.states == {1: States.DONE, 2: States.FAILED, 3: States.DONE}
        assert recorder.step_ids[1].startswith("4242.")
        assert recorder.step_ids[2].startswith("4242.")
        assert enactor._execution_status[2]["info"]["exit_code"] == 4

        srun_log = Path(os.path.join(fake_slurm, "srun.log")).read_text()
        assert "--job-name=workflow.1 --ntasks=2 --cpus-per-task=2 --exact --cpu-bind=cores --mem-per-cpu=250M" in srun_log
        assert srun_log.count("--job-name=workflow.1") == 1

        enactor.teardown()
        assert enactor._pilot is None
        assert Path(os.path.join(fake_slurm, "scancel.log")).read_text().strip() == "4242"
        assert pilot.channel.read_heartbeat()["state"] == "DONE"
    finally:
        enactor.terminate()


def test_setup_requests_planned_qos(fake_slurm, tmp_path, resource):
    enactor, _ = _enactor(tmp_path)
    try:
        enactor.setup(
            resource=_with_profile(resource, request_qos=True), walltime=10, cores=8, qos="vshort"
        )
    finally:
        enactor.terminate()

    assert "#SBATCH --qos=vshort\n" in (fake_slurm / "last.sbatch").read_text()


def test_every_workflow_has_its_own_directory(fake_slurm, tmp_path, resource):
    enactor, recorder = _enactor(tmp_path)
    try:
        enactor.setup(resource=resource, walltime=10, cores=8)
        based = _workflow(3, "echo 3 | tee map.txt")
        based.base_path = str(tmp_path / "base")
        enactor.enact([_workflow(1, "echo 1 | tee map.txt"), _workflow(2, "echo 2 | tee map.txt"), based])
        recorder.wait_final([1, 2, 3])
    finally:
        enactor.terminate()

    for wid, root in ((1, "sandbox"), (2, "sandbox"), (3, "base")):
        sandbox = tmp_path / root / f"wf{wid}.{wid}"
        assert (sandbox / "map.txt").read_text() == f"{wid}\n"
        assert (sandbox / f"workflow.{wid}.out").read_text() == f"{wid}\n"


def test_failure_is_logged_with_the_stderr_path(fake_slurm, tmp_path, resource):
    enactor, recorder = _enactor(tmp_path)
    errors = []
    sink = logger.add(lambda message: errors.append(message.record["message"]), level="ERROR")
    try:
        enactor.setup(resource=resource, walltime=10, cores=8)
        # The second one needs more cores than the pilot has, so it never starts.
        enactor.enact([_workflow(1, "echo broken >&2; exit 4"), _workflow(2, "true", ranks=9)])
        recorder.wait_final([1, 2])
    finally:
        enactor.terminate()
        logger.remove(sink)

    stderr = tmp_path / "sandbox" / "wf1.1" / "workflow.1.err"
    assert stderr.read_text() == "broken\n"
    assert sorted(errors) == [
        f"Workflow 1 failed: exit code 4, see {stderr}",
        "Workflow 2 failed: needs 9 cores, the pilot has 8",
    ]


def test_inherited_allocation_runs_local_agent(fake_slurm, tmp_path, resource, monkeypatch):
    monkeypatch.setenv("SLURM_JOB_ID", "999")
    enactor, recorder = _enactor(tmp_path)
    try:
        enactor.setup(resource=resource, walltime=10, cores=8, execution_schema="remote")
        pilot = enactor._pilot
        assert (pilot.job_id, pilot.owns_job) == ("999", False)
        assert pilot.proc is not None
        assert pilot.channel.read_config()["walltime"] is None

        enactor.enact([_workflow(1, "true")])
        recorder.wait_final([1])
        assert recorder.states[1] == States.DONE
        assert recorder.step_ids[1].startswith("999.")

        enactor.teardown()
        assert pilot.proc.poll() == 0
        assert not os.path.exists(os.path.join(fake_slurm, "scancel.log"))
    finally:
        enactor.terminate()


def test_lost_pilot_fails_running_workflows(fake_slurm, tmp_path, resource):
    enactor, recorder = _enactor(tmp_path)
    try:
        enactor.setup(resource=resource, walltime=10, cores=8)
        enactor.enact([_workflow(1, "sleep 3")])
        # Kill the job without letting the agent report anything.
        os.kill(int(Path(os.path.join(fake_slurm, "job.pid")).read_text()), 9)
        recorder.wait_final([1], timeout=10)
        assert recorder.states[1] == States.FAILED
        assert "no longer in the queue" in enactor._execution_status[1]["info"]["error"]
    finally:
        enactor.terminate()


def test_gpu_workflow_on_cpu_resource_fails(fake_slurm, tmp_path, resource):
    enactor, recorder = _enactor(tmp_path)
    try:
        enactor.setup(resource=resource, walltime=10, cores=8)
        enactor.enact([_workflow(1, "true", gpus=1)])
        assert recorder.states[1] == States.FAILED
    finally:
        enactor.terminate()


def test_setup_fails_when_job_dies_before_running(fake_slurm, tmp_path, resource, monkeypatch):
    monkeypatch.setenv("SOCM_PILOT_PYTHON", "false")
    enactor, _ = _enactor(tmp_path)
    with pytest.raises(RuntimeError, match=_FAILED_TO_START):
        enactor.setup(resource=resource, walltime=10, cores=8)
    enactor.terminate()


# --------------------------------------------------------------------------- #
# Modules and pre_exec before the agent starts
# --------------------------------------------------------------------------- #
def _with_profile(resource, **update):
    return resource.model_copy(update={"launch": resource.launch.model_copy(update=update)})


def _pilot_out(tmp_path):
    return (tmp_path / "sandbox" / "pilot.0001" / "pilot.out").read_text()


def _setup_fails(tmp_path, resource):
    """Run ``setup``, expect it to fail and return the pilot's ``pilot.out``."""
    enactor, _ = _enactor(tmp_path)
    try:
        with pytest.raises(RuntimeError, match=_FAILED_TO_START):
            enactor.setup(resource=resource, walltime=10, cores=8)
    finally:
        enactor.terminate()
    return _pilot_out(tmp_path)


def _failing_python(tmp_path):
    """Write an interpreter that always fails, as one without socm would."""
    stub = tmp_path / "python"
    stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o755)
    return stub


def _write_script(tmp_path, resource):
    from socm.pilot.channel import FileChannel

    enactor, _ = _enactor(tmp_path)
    channel = FileChannel(str(tmp_path / "p"))
    path = enactor._write_batch_script(channel, resource.launch, nodes=1, walltime=10)
    return channel, Path(path).read_text()


def test_batch_script_loads_modules_before_pre_exec(tmp_path, resource):
    _, script = _write_script(tmp_path, _with_profile(resource, modules=["gcc/12", "python/3.11"]))

    positions = [
        script.index(text)
        for text in (
            "command -v module",
            "module load gcc/12\n",
            "module load python/3.11\n",
            "echo pre-exec\n",
            "python=$(command -v python3) || python=",
            'exec "$python"',
        )
    ]
    assert positions == sorted(positions)
    assert "module purge" not in script
    assert "socm_fail 'module load gcc/12 failed'" in script
    assert "socm_fail 'pre_exec line failed: echo pre-exec'" in script


def test_batch_script_without_modules_is_unchanged(tmp_path, resource, monkeypatch):
    monkeypatch.delenv("SOCM_PILOT_PYTHON", raising=False)
    channel, script = _write_script(tmp_path, resource)

    assert "module" not in script
    assert f"\npython={shlex.quote(sys.executable)}\n" in script
    assert f'exec "$python" -m socm.pilot.agent {channel.root}' in script


def _run_one_workflow(tmp_path, resource, workflow=None):
    enactor, recorder = _enactor(tmp_path)
    try:
        enactor.setup(resource=resource, walltime=10, cores=8)
        pilot = enactor._pilot
        enactor.enact([workflow or _workflow(1, "true")])
        recorder.wait_final([1])
        assert recorder.states[1] == States.DONE
        enactor.teardown()
    finally:
        enactor.terminate()
    return pilot


def test_batch_pilot_loads_modules(fake_module, tmp_path, resource, monkeypatch):
    # The modules' python3 wins over SOCM_PILOT_PYTHON, which would fail.
    monkeypatch.setenv("SOCM_PILOT_PYTHON", str(_failing_python(tmp_path)))
    _run_one_workflow(tmp_path, _with_profile(resource, modules=["a", "b"]))

    assert (fake_module / "module.log").read_text() == "load a\nload b\n"
    assert (fake_module / "python3.log").read_text()


def test_inherited_allocation_loads_modules(fake_module, tmp_path, resource, monkeypatch):
    monkeypatch.setenv("SLURM_JOB_ID", "999")
    monkeypatch.setenv("SOCM_PILOT_PYTHON", str(_failing_python(tmp_path)))
    pilot = _run_one_workflow(tmp_path, _with_profile(resource, modules=["a", "b"]))

    assert (fake_module / "module.log").read_text() == "load a\nload b\n"
    assert (fake_module / "python3.log").read_text()
    assert (Path(pilot.channel.root) / "pilot.sh").exists()
    assert pilot.proc.poll() == 0


def _task_environment(tmp_path, resource, monkeypatch, environment=None):
    """Run a task that prints variables set by a module, the manager and the launcher."""
    # An exported shell function, as Lmod's: the fake executable cannot change the pilot's shell.
    monkeypatch.setenv("BASH_FUNC_module%%", "() { export FROM_MODULE=module; }")
    monkeypatch.setenv("FROM_MANAGER", "manager")
    monkeypatch.setenv("OMP_NUM_THREADS", "99")
    workflow = _workflow(1, 'echo "$FROM_MODULE $FROM_MANAGER $OMP_NUM_THREADS"', threads=2)
    workflow.environment = environment
    _run_one_workflow(tmp_path, _with_profile(resource, modules=["a"]), workflow)
    return (tmp_path / "sandbox" / "wf1.1" / "workflow.1.out").read_text().split()


def test_module_and_manager_environment_reach_task(fake_module, tmp_path, resource, monkeypatch):
    # The launcher's thread count wins over the manager's.
    assert _task_environment(tmp_path, resource, monkeypatch) == ["module", "manager", "2"]


def test_workflow_environment_wins(fake_module, tmp_path, resource, monkeypatch):
    environment = {"FROM_MODULE": "wf-a", "FROM_MANAGER": "wf-b", "OMP_NUM_THREADS": "7"}
    assert _task_environment(tmp_path, resource, monkeypatch, environment) == ["wf-a", "wf-b", "7"]


def test_failed_module_stops_pilot(fake_module, tmp_path, resource):
    out = _setup_fails(tmp_path, _with_profile(resource, modules=["ok", "broken/1"]))

    assert "socm pilot: module load broken/1 failed" in out
    assert (fake_module / "module.log").read_text() == "load ok\nload broken/1\n"
    assert not (fake_module / "python3.log").exists()


@pytest.mark.parametrize("inherited", [False, True])
def test_failed_pre_exec_stops_pilot(fake_slurm, tmp_path, resource, monkeypatch, inherited):
    if inherited:
        monkeypatch.setenv("SLURM_JOB_ID", "999")
    out = _setup_fails(tmp_path, _with_profile(resource, pre_exec=["true; false"]))

    assert "socm pilot: pre_exec line failed: true; false" in out


def test_missing_module_command_stops_pilot(fake_slurm, tmp_path, resource):
    out = _setup_fails(tmp_path, _with_profile(resource, modules=["a"]))

    assert "socm pilot: the 'module' command is not available" in out


def test_python_without_agent_gives_clear_message(fake_slurm, tmp_path, resource, monkeypatch):
    stub = _failing_python(tmp_path)
    monkeypatch.setenv("SOCM_PILOT_PYTHON", str(stub))
    out = _setup_fails(tmp_path, resource)

    assert f"socm pilot: {stub} cannot import socm.pilot.agent" in out


def test_setup_raises_when_sbatch_fails(fake_slurm, tmp_path, resource, monkeypatch):
    monkeypatch.setenv("FAKE_SBATCH_FAIL", "invalid account")
    enactor, _ = _enactor(tmp_path)
    with pytest.raises(RuntimeError, match="invalid account"):
        enactor.setup(resource=resource, walltime=10, cores=8)
    enactor.terminate()


def test_terminate_stops_active_pilot(fake_slurm, tmp_path, resource):
    enactor, recorder = _enactor(tmp_path)
    enactor.setup(resource=resource, walltime=10, cores=8)
    enactor.enact([_workflow(1, "sleep 30")])
    start = time.time()
    enactor.terminate()
    assert time.time() - start < 20
    assert recorder.states[1] == States.FAILED
    assert enactor._pilot is None
