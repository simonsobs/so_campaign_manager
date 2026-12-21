"""Tests for socm.pilot.agent."""

import os
import subprocess
import sys
import time
from typing import ClassVar
from unittest import mock

import pytest

from socm.pilot.agent import PilotAgent
from socm.pilot.channel import DONE, EXECUTING, FAILED, PILOT_DONE, PILOT_RUNNING, FileChannel
from socm.pilot.task import TaskDescription


class FakeProc:
    """Stand-in for subprocess.Popen controlled by the test."""

    instances: ClassVar[list] = []

    def __init__(self, cmd, **kwargs):
        self.cmd = cmd
        self.env = kwargs.get("env")
        self.pid = 1000 + len(FakeProc.instances)
        self.returncode = None
        self.terminated = False
        FakeProc.instances.append(self)

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


@pytest.fixture
def fake_popen():
    FakeProc.instances = []
    with mock.patch("socm.pilot.agent.subprocess.Popen", FakeProc):
        yield FakeProc


@pytest.fixture
def no_slurm_env(monkeypatch):
    for var in (
        "SLURM_JOB_NUM_NODES",
        "SLURM_NNODES",
        "SLURM_CPUS_ON_NODE",
        "SLURM_MEM_PER_NODE",
        "SLURM_MEM_PER_CPU",
        "SLURM_JOB_ID",
    ):
        monkeypatch.delenv(var, raising=False)


def _agent(tmp_path, **config):
    config.setdefault("cores", 8)
    channel = FileChannel(str(tmp_path / "pilot"))
    return PilotAgent(channel, config), channel


def _task(uid, cores=1, ranks=1, mem=None):
    return TaskDescription(uid=uid, executable="true", ranks=ranks, cores_per_rank=cores, mem_per_rank=mem)


def _step(agent):
    for task in agent._channel.claim():
        agent._enqueue(task)
    agent._reap()
    agent._schedule()


def test_capacity_from_slurm_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("SLURM_JOB_NUM_NODES", "2")
    monkeypatch.setenv("SLURM_CPUS_ON_NODE", "112")
    monkeypatch.setenv("SLURM_MEM_PER_NODE", "1000")
    agent, _ = _agent(tmp_path, cores=4, memory=10)
    assert (agent._cores, agent._memory) == (224, 2000)


def test_capacity_from_memory_per_cpu(no_slurm_env, monkeypatch, tmp_path):
    """Tiger exports only SLURM_MEM_PER_CPU; it wins over the configured memory."""
    monkeypatch.setenv("SLURM_JOB_NUM_NODES", "2")
    monkeypatch.setenv("SLURM_CPUS_ON_NODE", "112")
    monkeypatch.setenv("SLURM_MEM_PER_CPU", "8000")
    agent, _ = _agent(tmp_path, cores=224, memory=2000000)
    assert (agent._cores, agent._memory) == (224, 2 * 896000)
    # A whole-node task without a memory request must fit on the node.
    assert agent._launcher.profile.default_mem_per_cpu == 8000
    assert agent._task_memory(_task("a", cores=112)) == 896000


def test_capacity_falls_back_to_config(no_slurm_env, tmp_path):
    agent, _ = _agent(tmp_path, cores=16, memory=64)
    assert (agent._cores, agent._memory) == (16, 64)

    with pytest.raises(RuntimeError):
        _agent(tmp_path, cores=0)


def test_backfills_within_core_capacity(no_slurm_env, fake_popen, tmp_path):
    agent, channel = _agent(tmp_path, cores=8)
    for uid, cores in (("a", 4), ("b", 6), ("c", 4)):
        channel.submit(_task(uid, cores=cores))
        time.sleep(0.01)

    _step(agent)
    # "b" does not fit after "a"; "c" is backfilled.
    assert sorted(agent._running) == ["a", "c"]
    assert agent._free_cores == 0
    assert channel.read_state("a")["state"] == EXECUTING
    assert channel.read_state("b") is None

    fake_popen.instances[0].returncode = 0
    _step(agent)
    assert channel.read_state("a")["state"] == DONE
    assert channel.read_state("a")["exit_code"] == 0
    # 4 free cores: "b" still waits.
    assert sorted(agent._running) == ["c"]

    fake_popen.instances[1].returncode = 0
    _step(agent)
    assert sorted(agent._running) == ["b"]
    assert agent._free_cores == 2


def test_memory_is_accounted_when_known(no_slurm_env, fake_popen, tmp_path):
    agent, channel = _agent(tmp_path, cores=8, memory=1000)
    channel.submit(_task("a", mem=600))
    time.sleep(0.01)
    channel.submit(_task("b", mem=600))
    _step(agent)
    assert list(agent._running) == ["a"]
    assert agent._free_memory == 400


def test_rejects_tasks_that_never_fit(no_slurm_env, fake_popen, tmp_path):
    agent, channel = _agent(tmp_path, cores=8, memory=100)
    channel.submit(_task("big", ranks=3, cores=3))
    channel.submit(_task("fat", mem=200))
    channel.submit(TaskDescription(uid="gpu", executable="x", gpus_per_rank=1))
    _step(agent)

    for uid in ("big", "fat", "gpu"):
        assert channel.read_state(uid)["state"] == FAILED
    assert "9 cores" in channel.read_state("big")["error"]
    assert fake_popen.instances == []


def test_failed_exit_code_and_launch_environment(no_slurm_env, fake_popen, tmp_path):
    agent, channel = _agent(tmp_path, cores=8)
    channel.submit(TaskDescription(uid="t", executable="x", cores_per_rank=4, sandbox=str(tmp_path / "sb")))
    _step(agent)

    proc = fake_popen.instances[0]
    assert proc.cmd[0] == "srun"
    assert proc.env["OMP_NUM_THREADS"] == "4"
    assert os.path.isdir(tmp_path / "sb")

    with open(os.path.join(channel.output_dir("t"), "step_id"), "w") as fh:
        fh.write("42.7\n")
    proc.returncode = 2
    _step(agent)
    state = channel.read_state("t")
    assert state["state"] == FAILED
    assert state["exit_code"] == 2
    assert state["step_id"] == "42.7"
    assert agent._free_cores == 8


def test_export_all_with_slurm_export_env_none(no_slurm_env, fake_popen, monkeypatch, tmp_path):
    """Check the command only: the fake ``srun`` does not filter the environment."""
    monkeypatch.setenv("SLURM_EXPORT_ENV", "NONE")
    agent, channel = _agent(tmp_path, cores=8)
    channel.submit(_task("t"))
    _step(agent)

    cmd = fake_popen.instances[0].cmd
    assert "--export=ALL" in cmd[1:cmd.index("bash")]


def test_task_without_a_sandbox_gets_its_own_directory(no_slurm_env, fake_popen, tmp_path):
    agent, channel = _agent(tmp_path, cores=8)
    channel.submit(_task("a"))
    channel.submit(_task("b"))
    _step(agent)

    chdirs = {arg for proc in fake_popen.instances for arg in proc.cmd if arg.startswith("--chdir=")}
    assert chdirs == {f"--chdir={channel.output_dir(uid)}" for uid in ("a", "b")}


def test_launch_error_fails_task(no_slurm_env, tmp_path):
    agent, channel = _agent(tmp_path, cores=8)
    channel.submit(_task("t"))
    with mock.patch("socm.pilot.agent.subprocess.Popen", side_effect=OSError("no srun")):
        _step(agent)
    assert channel.read_state("t")["state"] == FAILED
    assert "no srun" in channel.read_state("t")["error"]
    assert agent._free_cores == 8


def test_stop_request_fails_running_and_queued(no_slurm_env, fake_popen, tmp_path):
    agent, channel = _agent(tmp_path, cores=2, poll_interval=0.01)
    channel.submit(_task("running", cores=2))
    time.sleep(0.01)
    channel.submit(_task("queued", cores=2))
    _step(agent)

    channel.request_stop()
    assert agent.run() == 0

    assert fake_popen.instances[0].terminated
    for uid in ("running", "queued"):
        state = channel.read_state(uid)
        assert state["state"] == FAILED
        assert "stop requested" in state["error"]
    heartbeat = channel.read_heartbeat()
    assert heartbeat["state"] == PILOT_DONE


def test_walltime_stops_agent(no_slurm_env, fake_popen, tmp_path):
    # 0.6 s walltime minus 0.5 s grace.
    agent, channel = _agent(tmp_path, cores=2, walltime=0.01, grace=0.5, poll_interval=0.01)
    start = time.time()
    agent.run()
    assert time.time() - start < 5
    assert "walltime" in channel.read_heartbeat()["reason"]


def test_agent_process_end_to_end(fake_slurm, tmp_path):
    """Run ``python -m socm.pilot.agent`` with the fake srun."""
    channel = FileChannel(str(tmp_path / "pilot"))
    channel.write_config({"profile": {}, "poll_interval": 0.05, "heartbeat_interval": 0.1})
    env = dict(os.environ, SLURM_JOB_ID="77")
    agent = subprocess.Popen([sys.executable, "-m", "socm.pilot.agent", channel.root], env=env)
    try:
        deadline = time.time() + 20
        while (channel.read_heartbeat() or {}).get("state") != PILOT_RUNNING:
            assert time.time() < deadline, "agent did not start"
            time.sleep(0.05)

        channel.submit(TaskDescription(uid="ok", executable="sh", arguments=["-c", "echo $OMP_NUM_THREADS"], cores_per_rank=2))
        channel.submit(TaskDescription(uid="bad", executable="sh", arguments=["-c", "exit 5"]))

        while not all((channel.read_state(u) or {}).get("state") in (DONE, FAILED) for u in ("ok", "bad")):
            assert time.time() < deadline, "tasks did not finish"
            time.sleep(0.05)

        ok = channel.read_state("ok")
        assert ok["state"] == DONE
        assert ok["step_id"].startswith("77.")
        with open(os.path.join(channel.output_dir("ok"), "ok.out")) as fh:
            assert fh.read() == "2\n"
        bad = channel.read_state("bad")
        assert (bad["state"], bad["exit_code"]) == (FAILED, 5)

        with open(os.path.join(fake_slurm, "srun.log")) as fh:
            log = fh.read()
        assert "--job-name=ok --ntasks=1 --cpus-per-task=2 --exact --cpu-bind=cores" in log

        channel.request_stop()
        assert agent.wait(timeout=20) == 0
        assert channel.read_heartbeat()["state"] == PILOT_DONE
    finally:
        if agent.poll() is None:
            agent.kill()


def test_default_memory_share_and_accounting(no_slurm_env, fake_popen, tmp_path):
    agent, channel = _agent(tmp_path, cores=8, memory=800)
    assert agent._launcher.profile.default_mem_per_cpu == 100
    channel.submit(_task("a", cores=2))
    _step(agent)
    assert "--mem-per-cpu=100M" in fake_popen.instances[0].cmd
    assert agent._free_memory == 600

    # An explicit profile value wins; unknown memory leaves the site default.
    agent, _ = _agent(tmp_path, cores=8, memory=800, profile={"default_mem_per_cpu": 50})
    assert agent._launcher.profile.default_mem_per_cpu == 50
    agent, _ = _agent(tmp_path, cores=8)
    assert agent._launcher.profile.default_mem_per_cpu is None


def test_slurm_end_time_bounds_deadline(no_slurm_env, monkeypatch, tmp_path):
    monkeypatch.setenv("SLURM_JOB_END_TIME", str(int(time.time()) + 100))
    agent, _ = _agent(tmp_path, walltime=60, grace=10)
    assert agent._deadline <= time.time() + 90
    agent, _ = _agent(tmp_path, grace=10)
    assert agent._deadline <= time.time() + 90
