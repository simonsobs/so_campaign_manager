"""
Pilot agent: runs inside a SLURM allocation and executes tasks as job steps.

Usage::

    python -m socm.pilot.agent <sandbox>

The agent reads its configuration from ``<sandbox>/pilot.json``, picks up
tasks submitted through :class:`~socm.pilot.channel.FileChannel`, launches
each one as a concurrent ``srun`` step, and reports task states and its own
heartbeat back through the same directory. It never needs a network
connection to the campaign manager.
"""

import logging
import os
import signal
import subprocess
import sys
import threading as mt
import time
from typing import Any

from .channel import DONE, EXECUTING, FAILED, PILOT_DONE, PILOT_RUNNING, FileChannel
from .launch import STEP_ID_FILE, LaunchProfile, SrunLauncher
from .task import TaskDescription


class PilotAgent:
    """
    Execute tasks as concurrent ``srun`` steps within the current allocation.

    The agent keeps a FIFO queue with backfilling: any queued task whose cores
    (and memory, when both are known) fit in the free capacity is launched.
    Placement on nodes is left to SLURM.

    Parameters
    ----------
    channel : FileChannel
        The channel shared with the enactor.
    config : dict
        The pilot configuration. Keys: ``profile`` (a :class:`LaunchProfile`
        dump), ``walltime`` (minutes, optional), ``grace`` (seconds before the
        walltime at which the agent stops, default 60), ``cores``/``memory``
        (fallback capacity when SLURM does not report it), ``poll_interval``
        and ``heartbeat_interval`` (seconds).
    """

    def __init__(self, channel: FileChannel, config: dict[str, Any]):
        self._channel = channel
        self._poll_interval = float(config.get("poll_interval", 1.0))
        self._heartbeat_interval = float(config.get("heartbeat_interval", 10.0))
        self._start = time.time()
        walltime = config.get("walltime")
        grace = float(config.get("grace", 60.0))
        self._deadline = self._start + float(walltime) * 60 - grace if walltime else None
        # SLURM >= 23.02 exports the job's end time: it accounts for queue and
        # startup delays that the configured walltime does not.
        end_time = os.environ.get("SLURM_JOB_END_TIME")
        if end_time and end_time.isdigit():
            slurm_deadline = int(end_time) - grace
            self._deadline = min(self._deadline or slurm_deadline, slurm_deadline)

        self._cores, self._memory = self._capacity(config)
        self._launcher = SrunLauncher(self._profile(config, self._cores, self._memory))
        self._free_cores = self._cores
        self._free_memory = self._memory

        self._queue: list[TaskDescription] = []
        self._running: dict[str, tuple[subprocess.Popen, TaskDescription, float]] = {}
        self._stop = mt.Event()
        self._stop_reason = ""
        self._logger = logging.getLogger("socm.pilot.agent")

    @staticmethod
    def _capacity(config: dict[str, Any]) -> tuple[int, int | None]:
        """
        Return the allocation's cores and memory (MB, or ``None`` if unknown).

        SLURM's environment is preferred; the configuration is the fallback.
        """
        nodes = int(
            os.environ.get("SLURM_JOB_NUM_NODES", os.environ.get("SLURM_NNODES", "0"))
        )
        cpus_on_node = int(os.environ.get("SLURM_CPUS_ON_NODE", "0"))
        mem_per_node = int(os.environ.get("SLURM_MEM_PER_NODE", "0"))
        if not mem_per_node:
            # Sites with a default per CPU (e.g. Tiger) only export that value.
            mem_per_node = cpus_on_node * int(os.environ.get("SLURM_MEM_PER_CPU", "0"))

        cores = nodes * cpus_on_node or int(config.get("cores", 0))
        memory = nodes * mem_per_node or config.get("memory")
        if cores <= 0:
            raise RuntimeError("Cannot determine the number of cores of the allocation")
        return cores, int(memory) if memory else None

    @staticmethod
    def _profile(
        config: dict[str, Any], cores: int, memory: int | None
    ) -> LaunchProfile:
        """
        Return the launch profile, defaulting memory to a per-core share.

        A step without a memory request may be given all the job's memory on
        its nodes, which serialises every other step. When the allocation's
        memory is known, tasks without a request get ``memory / cores`` MB per
        CPU instead, unless the profile sets ``default_mem_per_cpu``.
        """
        profile = LaunchProfile(**config.get("profile", {}))
        if profile.default_mem_per_cpu is None and memory:
            profile = profile.model_copy(update={"default_mem_per_cpu": memory // cores})
        return profile

    def _task_memory(self, task: TaskDescription) -> int:
        """Memory (MB) the step of ``task`` will hold."""
        if task.memory:
            return task.memory
        return task.cores * (self._launcher.profile.default_mem_per_cpu or 0)

    def stop(self, reason: str) -> None:
        """Ask the main loop to stop at its next iteration."""
        if not self._stop.is_set():
            self._stop_reason = reason
            self._stop.set()

    # ------------------------------------------------------------------ #
    def run(self) -> int:
        """Run until a stop is requested or the walltime is about to expire."""
        self._logger.info(
            "Agent started: cores=%s memory=%s deadline=%s",
            self._cores,
            self._memory,
            self._deadline,
        )
        last_heartbeat = 0.0
        while not self._stop.is_set():
            if self._channel.stop_requested():
                self.stop("stop requested by the enactor")
                break
            if self._deadline is not None and time.time() >= self._deadline:
                self.stop("pilot walltime expired")
                break

            for task in self._channel.claim():
                self._enqueue(task)
            self._reap()
            self._schedule()

            if time.time() - last_heartbeat >= self._heartbeat_interval:
                self._heartbeat(PILOT_RUNNING)
                last_heartbeat = time.time()
            self._stop.wait(self._poll_interval)

        self._shutdown()
        self._heartbeat(PILOT_DONE, reason=self._stop_reason)
        self._logger.info("Agent stopped: %s", self._stop_reason)
        return 0

    def _heartbeat(self, state: str, **info: Any) -> None:
        self._channel.write_heartbeat(
            state,
            job_id=os.environ.get("SLURM_JOB_ID"),
            cores=self._cores,
            free_cores=self._free_cores,
            memory=self._memory,
            running=len(self._running),
            queued=len(self._queue),
            **info,
        )

    def _enqueue(self, task: TaskDescription) -> None:
        reason = None
        if task.cores > self._cores:
            reason = f"needs {task.cores} cores, the pilot has {self._cores}"
        elif self._memory is not None and self._task_memory(task) > self._memory:
            reason = (
                f"needs {self._task_memory(task)} MB, the pilot has {self._memory} MB"
            )
        else:
            try:
                self._launcher.validate(task)
            except ValueError as ex:
                reason = str(ex)

        if reason:
            self._logger.error("Rejecting task %s: %s", task.uid, reason)
            self._channel.write_state(
                task.uid, FAILED, exit_code=None, step_id=None, error=reason
            )
        else:
            self._logger.debug("Queued task %s", task.uid)
            self._queue.append(task)

    def _fits(self, task: TaskDescription) -> bool:
        if task.cores > self._free_cores:
            return False
        return not (self._free_memory is not None and self._task_memory(task) > self._free_memory)

    def _schedule(self) -> None:
        for task in list(self._queue):
            if self._fits(task):
                self._queue.remove(task)
                self._launch(task)

    def _launch(self, task: TaskDescription) -> None:
        output_dir = self._channel.output_dir(task.uid)
        # Every task runs in a directory of its own, even if the description names none.
        task.sandbox = task.sandbox or output_dir
        try:
            os.makedirs(task.sandbox, exist_ok=True)
            cmd = self._launcher.command(task, output_dir)
            env = os.environ.copy()
            env.update(self._launcher.environment(task))
            with (
                open(task.stdout_path, "w") as out,
                open(task.stderr_path, "w") as err,
            ):
                proc = subprocess.Popen(cmd, stdout=out, stderr=err, env=env)
        except Exception as ex:
            self._logger.exception("Could not launch task %s", task.uid)
            self._channel.write_state(
                task.uid, FAILED, exit_code=None, step_id=None, error=str(ex)
            )
            return

        start = time.time()
        self._running[task.uid] = (proc, task, start)
        self._free_cores -= task.cores
        if self._free_memory is not None:
            self._free_memory -= self._task_memory(task)
        self._logger.info("Launched task %s (pid %s): %s", task.uid, proc.pid, cmd)
        self._channel.write_state(task.uid, EXECUTING, start=start, pid=proc.pid)

    def _release(self, task: TaskDescription) -> None:
        self._free_cores += task.cores
        if self._free_memory is not None:
            self._free_memory += self._task_memory(task)

    def _step_id(self, uid: str) -> str | None:
        path = os.path.join(self._channel.output_dir(uid), STEP_ID_FILE)
        try:
            with open(path) as fh:
                return fh.read().strip() or None
        except OSError:
            return None

    def _reap(self) -> None:
        for uid, (proc, task, start) in list(self._running.items()):
            exit_code = proc.poll()
            if exit_code is None:
                continue
            del self._running[uid]
            self._release(task)
            state = DONE if exit_code == 0 else FAILED
            self._logger.info("Task %s finished with exit code %s", uid, exit_code)
            self._channel.write_state(
                uid,
                state,
                exit_code=exit_code,
                step_id=self._step_id(uid),
                start=start,
                end=time.time(),
            )

    def _shutdown(self, timeout: float = 10.0) -> None:
        """Terminate running steps and fail every unfinished task."""
        for proc, _, _ in self._running.values():
            if proc.poll() is None:
                proc.terminate()
        limit = time.time() + timeout
        for proc, _, _ in self._running.values():
            try:
                proc.wait(timeout=max(0.0, limit - time.time()))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

        error = f"pilot stopped: {self._stop_reason}"
        for uid, (proc, _, start) in self._running.items():
            self._channel.write_state(
                uid,
                FAILED,
                exit_code=proc.returncode,
                step_id=self._step_id(uid),
                start=start,
                end=time.time(),
                error=error,
            )
        self._running.clear()
        for task in self._queue:
            self._channel.write_state(
                task.uid, FAILED, exit_code=None, step_id=None, error=error
            )
        self._queue.clear()


def main(argv: list[str] | None = None) -> int:
    """Entry point of ``python -m socm.pilot.agent <sandbox>``."""
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python -m socm.pilot.agent <sandbox>", file=sys.stderr)
        return 2

    channel = FileChannel(argv[0])
    logging.basicConfig(
        filename=os.path.join(channel.root, "agent.log"),
        level=logging.DEBUG,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    agent = PilotAgent(channel, channel.read_config())

    def _on_signal(signum, _frame):
        agent.stop(f"received signal {signal.Signals(signum).name}")

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    return agent.run()


if __name__ == "__main__":
    sys.exit(main())
