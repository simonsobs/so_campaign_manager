# Imports from general packages
import os
import shlex
import subprocess
import sys
import threading as mt
import time
from dataclasses import dataclass, field
from datetime import datetime
from math import ceil
from typing import Any

# Imports from dependent packages
import radical.utils as ru

from socm.core import Resource, Workflow
from socm.enactor.base import Enactor
from socm.pilot.channel import FINAL_STATES, PILOT_DONE, PILOT_RUNNING, FileChannel
from socm.pilot.launch import LaunchProfile, SrunLauncher
from socm.pilot.task import TaskDescription
from socm.utils.states import States

# SLURM job states after which the pilot job can no longer run tasks.
SLURM_FINAL_STATES = {
    "BOOT_FAIL",
    "CANCELLED",
    "COMPLETED",
    "DEADLINE",
    "FAILED",
    "NODE_FAIL",
    "OUT_OF_MEMORY",
    "PREEMPTED",
    "TIMEOUT",
}

# Number of consecutive empty ``squeue`` answers after which a job is
# considered gone. Guards against transient controller hiccups.
_MISSING_JOB_LIMIT = 3


@dataclass
class _Pilot:
    """Client-side record of a running pilot agent."""

    channel: FileChannel
    launcher: SrunLauncher
    job_id: str
    owns_job: bool
    proc: subprocess.Popen | None = None
    heartbeat: dict[str, Any] | None = None
    heartbeat_seen: float = field(default_factory=time.monotonic)
    last_queue_check: float = 0.0
    missing_job_count: int = 0
    dead_reason: str | None = None
    stopping: bool = False


class SlurmEnactor(Enactor):
    """
    Native SLURM enactor based on a pilot agent and a shared filesystem.

    For every plan batch, :meth:`setup` starts a pilot: a SLURM job running
    ``python -m socm.pilot.agent`` sized as the plan requests (nodes and
    walltime). :meth:`enact` writes one :class:`~socm.pilot.task.TaskDescription`
    per workflow into the pilot sandbox; the agent launches them as concurrent
    ``srun`` steps and writes their states back, which the monitor thread turns
    into bookkeeper callbacks. Workflows can be submitted at any time while the
    pilot is alive.

    The campaign manager only needs ``sbatch``/``squeue``/``scancel`` and a
    directory visible from the compute nodes: there is no ssh and no network
    connection between the campaign manager and the allocation.

    When the campaign manager already runs inside a SLURM allocation
    (``$SLURM_JOB_ID`` is set), the agent is started as a local subprocess in
    that allocation instead of submitting a new job, and the allocation is
    never cancelled.

    Before the agent starts, the pilot loads the profile's ``modules``, runs
    its ``pre_exec`` lines and checks that the chosen Python can import
    ``socm.pilot.agent``. Any failure stops the pilot and is written to
    ``pilot.out`` in the pilot sandbox.

    Environment variables
    ---------------------
    SOCM_PILOT_SANDBOX
        Directory in which the session directory, ``<sid>``, is created. It
        holds the pilot sandboxes and the sandboxes of workflows without a
        ``base_path``, so it must be on a filesystem shared with the compute
        nodes. Defaults to ``$PWD``.
    SOCM_PILOT_PYTHON
        Python interpreter used to run the agent on the compute nodes when
        the launch profile has no ``modules`` or they provide no ``python3``.
        Defaults to the interpreter running the campaign manager.
    SOCM_SLURM_ACCOUNT, SOCM_SLURM_PARTITION, SOCM_SLURM_QOS
        Override the resource's :class:`~socm.pilot.launch.LaunchProfile`.
        ``SOCM_SLURM_QOS`` also overrides the planned QoS. Empty values are
        ignored.

    Parameters
    ----------
    sid : str
        Session ID used to namespace logs, sandboxes and job names.
    sandbox_root : str, optional
        The session directory itself, instead of ``$SOCM_PILOT_SANDBOX/<sid>``.
    poll_interval : float, optional
        Seconds between state polls. Defaults to ``1.0``.
    heartbeat_timeout : float, optional
        Seconds without a heartbeat change after which a running pilot is
        considered dead. Defaults to ``300``.
    queue_poll_interval : float, optional
        Seconds between ``squeue`` checks of the pilot job. Defaults to ``30``.
    stop_timeout : float, optional
        Seconds :meth:`teardown` waits for the agent to stop before cancelling
        the job. Defaults to ``60``.
    """

    def __init__(
        self,
        sid: str,
        sandbox_root: str | None = None,
        poll_interval: float = 1.0,
        heartbeat_timeout: float = 300.0,
        queue_poll_interval: float = 30.0,
        stop_timeout: float = 60.0,
    ):
        super().__init__(sid=sid)
        self._sid = sid
        self._sandbox_root = os.path.abspath(
            sandbox_root
            or os.path.join(os.environ.get("SOCM_PILOT_SANDBOX") or os.getcwd(), sid)
        )
        self._python = os.environ.get("SOCM_PILOT_PYTHON", sys.executable)
        self._poll_interval = poll_interval
        self._heartbeat_timeout = heartbeat_timeout
        self._queue_poll_interval = queue_poll_interval
        self._stop_timeout = stop_timeout

        self._prof.prof("enactor_setup", uid=self._uid)
        # Lock to provide atomicity in the monitoring data structure.
        self._monitoring_lock = ru.RLock("cm.monitor_lock")
        self._cb_lock = ru.RLock("enactor.cb_lock")
        self._pilot_lock = mt.RLock()
        self._callbacks = {}

        # Workflow IDs that have been submitted and await a final state.
        self._to_monitor: list[int] = []
        self._monitoring_thread: mt.Thread | None = None
        self._terminate_monitor = mt.Event()

        self._resource: Resource | None = None
        self._pilot: _Pilot | None = None
        self._pilot_count = 0

        self._prof.prof("enactor_started", uid=self._uid)
        self._logger.info("Slurm enactor is ready")

    # ------------------------------------------------------------------ #
    # Pilot management
    # ------------------------------------------------------------------ #
    def setup(
        self,
        resource: Resource,
        walltime: int,
        cores: int,
        execution_schema: str | None = None,
        qos: str | None = None,
    ) -> None:
        """
        Start a pilot sized for the current batch and wait until it runs.

        Parameters
        ----------
        resource : Resource
            The HPC resource. Its ``cores_per_node`` sizes the job and its
            ``launch`` profile configures ``sbatch`` and ``srun``.
        walltime : int
            Pilot walltime in minutes.
        cores : int
            Cores the plan needs; rounded up to whole nodes.
        execution_schema : str or None, optional
            Accepted for interface compatibility. A job is submitted unless
            the process already runs inside an allocation.
        qos : str or None, optional
            Name of the planned QoS. Requested only if the resource's launch
            profile has ``request_qos`` on.

        Raises
        ------
        RuntimeError
            If the job cannot be submitted or the pilot ends before running.
        """
        with self._pilot_lock:
            if self._pilot is not None:
                self._logger.warning("A pilot is already active, tearing it down first")
                self.teardown()

            self._resource = resource
            self._pilot_count += 1
            nodes = max(1, ceil(cores / resource.cores_per_node))
            profile = self._profile(resource, qos)
            channel = FileChannel(
                os.path.join(self._sandbox_root, f"pilot.{self._pilot_count:04d}")
            )
            inherited = "SLURM_JOB_ID" in os.environ

            channel.write_config(
                {
                    "sid": self._sid,
                    "profile": profile.model_dump(),
                    # An inherited allocation ends on its own schedule.
                    "walltime": None if inherited else walltime,
                    "cores": nodes * resource.cores_per_node,
                    "memory": nodes * resource.memory_per_node,
                }
            )

            if inherited:
                job_id = os.environ["SLURM_JOB_ID"]
                proc = self._start_local_agent(channel, profile)
                pilot = _Pilot(
                    channel, SrunLauncher(profile), job_id, owns_job=False, proc=proc
                )
                self._logger.info("Started agent in inherited allocation {}", job_id)
            else:
                script = self._write_batch_script(channel, profile, nodes, walltime)
                job_id = self._submit(script)
                pilot = _Pilot(channel, SrunLauncher(profile), job_id, owns_job=True)
                self._logger.info(
                    "Submitted pilot job {} ({} nodes, {} min) in {}",
                    job_id,
                    nodes,
                    walltime,
                    channel.root,
                )

            self._pilot = pilot
            self._prof.prof("pilot_submitted", uid=self._uid)

        self._wait_for_pilot(pilot)
        self._prof.prof("pilot_active", uid=self._uid)
        self._logger.info("Pilot {} is running", pilot.job_id)

    def _profile(self, resource: Resource, qos: str | None = None) -> LaunchProfile:
        """
        Return the resource's launch profile with the QoS and overrides applied.

        The QoS is ``$SOCM_SLURM_QOS``, else the planned ``qos`` if the profile
        has ``request_qos`` on, else the profile's own ``qos``.
        """
        profile = getattr(resource, "launch", None) or LaunchProfile()
        selected_qos = profile.qos
        if profile.request_qos and qos:
            selected_qos = qos
        env_qos = os.environ.get("SOCM_SLURM_QOS")
        if env_qos:
            selected_qos = env_qos

        overrides = {
            "account": os.environ.get("SOCM_SLURM_ACCOUNT"),
            "partition": os.environ.get("SOCM_SLURM_PARTITION"),
            "qos": selected_qos,
        }
        return profile.model_copy(update={k: v for k, v in overrides.items() if v})

    def _agent_script_lines(
        self, channel: FileChannel, profile: LaunchProfile
    ) -> list[str]:
        """
        Return the shell lines that prepare the environment and start the agent.

        The same lines are used for a submitted job and inside an existing
        allocation. They load ``profile.modules`` in order, run
        ``profile.pre_exec``, choose the agent's Python, check that it can
        import the agent and replace the shell with the agent. Any failure
        prints a ``socm pilot:`` message to stderr and exits before the
        agent starts. Nothing is purged from the environment.

        The agent's Python is ``python3`` from ``PATH`` after the modules are
        loaded, if the profile has modules, and otherwise (or if there is no
        ``python3``) ``$SOCM_PILOT_PYTHON`` or the campaign manager's own
        interpreter.

        Each ``pre_exec`` entry must be a complete command; it stops the
        pilot if its final exit status is non-zero.

        Parameters
        ----------
        channel : FileChannel
            The pilot's channel; its root is passed to the agent.
        profile : LaunchProfile
            Provides ``modules`` and ``pre_exec``.

        Returns
        -------
        list of str
            The script lines, without a shebang.
        """
        lines = ['socm_fail() { echo "socm pilot: $*" >&2; exit 1; }']
        if profile.modules:
            lines.append(
                "command -v module > /dev/null"
                " || socm_fail \"the 'module' command is not available\""
            )
        for name in profile.modules:
            message = shlex.quote(f"module load {name} failed")
            lines += [
                "{",
                f"module load {shlex.quote(name)}",
                f"}} || socm_fail {message}",
            ]
        for entry in profile.pre_exec:
            # The braces make the entry's final exit status decide failure.
            message = shlex.quote(f"pre_exec line failed: {entry}")
            lines += ["{", entry, f"}} || socm_fail {message}"]

        fallback = shlex.quote(self._python)
        if profile.modules:
            lines.append(f"python=$(command -v python3) || python={fallback}")
        else:
            lines.append(f"python={fallback}")
        lines.append(
            "\"$python\" -c 'import socm.pilot.agent' || socm_fail "
            '"$python cannot import socm.pilot.agent; install socm in that environment"'
        )
        lines.append(f'exec "$python" -m socm.pilot.agent {shlex.quote(channel.root)}')
        return lines

    def _start_local_agent(
        self, channel: FileChannel, profile: LaunchProfile
    ) -> subprocess.Popen:
        """
        Start the agent inside the current allocation.

        The start-up lines are written to ``pilot.sh`` in the pilot sandbox
        and run with ``bash``; output goes to ``pilot.out``. The script ends
        with ``exec``, so once started the returned process is the agent
        itself.
        """
        script = os.path.join(channel.root, "pilot.sh")
        lines = ["#!/bin/bash", *self._agent_script_lines(channel, profile)]
        with open(script, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        with open(os.path.join(channel.root, "pilot.out"), "w") as out:
            return subprocess.Popen(
                ["bash", script], stdout=out, stderr=subprocess.STDOUT
            )

    def _write_batch_script(
        self, channel: FileChannel, profile: LaunchProfile, nodes: int, walltime: int
    ) -> str:
        """
        Write the pilot's ``sbatch`` script into its sandbox.

        Returns
        -------
        str
            Path to the script.
        """
        directives = [
            f"--job-name=socm.{self._sid}",
            f"--nodes={nodes}",
            f"--time={ceil(walltime)}",
            f"--output={channel.root}/pilot.out",
            f"--chdir={channel.root}",
        ]
        for option in ("account", "partition", "qos", "constraint"):
            value = getattr(profile, option)
            if value:
                directives.append(f"--{option}={value}")
        directives += profile.sbatch_args

        lines = ["#!/bin/bash"]
        lines += [f"#SBATCH {directive}" for directive in directives]
        lines += self._agent_script_lines(channel, profile)

        path = os.path.join(channel.root, "pilot.sbatch")
        with open(path, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        return path

    def _submit(self, script: str) -> str:
        """
        Submit ``script`` with ``sbatch --parsable`` and return the job ID.

        Raises
        ------
        RuntimeError
            If ``sbatch`` fails or prints no job ID.
        """
        cmd = ["sbatch", "--parsable", script]
        self._logger.debug("Submitting pilot: {}", shlex.join(cmd))
        result = subprocess.run(cmd, check=False, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"sbatch failed (rc={result.returncode}): {result.stderr.strip()}"
            )
        # --parsable prints "<job_id>" or "<job_id>;<cluster>".
        job_id = result.stdout.strip().split(";")[0]
        if not job_id.isdigit():
            raise RuntimeError(
                f"Could not parse a job ID from sbatch output: {result.stdout!r}"
            )
        return job_id

    @staticmethod
    def _query_job_state(job_id: str) -> str | None:
        """Return the job's state from ``squeue``, or ``None`` if it is not listed."""
        result = subprocess.run(
            ["squeue", "-h", "-j", str(job_id), "-o", "%T"],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None
        state = result.stdout.strip()
        return state or None

    def _wait_for_pilot(self, pilot: _Pilot) -> None:
        """
        Block until the agent reports ``RUNNING``.

        Raises
        ------
        RuntimeError
            If the pilot ends before running or the enactor is terminated.
        """
        while not self._terminate_monitor.is_set():
            heartbeat = pilot.channel.read_heartbeat()
            if heartbeat and heartbeat.get("state") == PILOT_RUNNING:
                pilot.heartbeat = heartbeat
                pilot.heartbeat_seen = time.monotonic()
                return
            if not self._pilot_alive(pilot, waiting=True):
                raise RuntimeError(
                    f"Pilot {pilot.job_id} failed to start: {pilot.dead_reason}; "
                    f"see {pilot.channel.root}/pilot.out"
                )
            self._terminate_monitor.wait(self._poll_interval)
        raise RuntimeError("Enactor terminated while waiting for the pilot")

    def _pilot_alive(self, pilot: _Pilot, waiting: bool = False) -> bool:
        """
        Check whether ``pilot`` can still run tasks.

        Looks at the agent process (inherited allocations), the heartbeat and,
        every ``queue_poll_interval`` seconds, the job state in ``squeue``.
        Sets ``pilot.dead_reason`` when it returns ``False``.

        Parameters
        ----------
        pilot : _Pilot
            The pilot to check.
        waiting : bool, optional
            ``True`` while the job may still be queued; the heartbeat timeout
            is not applied then.
        """
        if pilot.dead_reason:
            return False

        if pilot.proc is not None and pilot.proc.poll() is not None:
            pilot.dead_reason = f"agent exited with code {pilot.proc.returncode}"
            return False

        heartbeat = pilot.channel.read_heartbeat()
        now = time.monotonic()
        if heartbeat != pilot.heartbeat:
            # Use the local clock to time changes: robust to clock skew.
            pilot.heartbeat = heartbeat
            pilot.heartbeat_seen = now
        if heartbeat and heartbeat.get("state") == PILOT_DONE:
            pilot.dead_reason = f"agent stopped: {heartbeat.get('reason')}"
            return False
        if not waiting and now - pilot.heartbeat_seen > self._heartbeat_timeout:
            pilot.dead_reason = f"no heartbeat for {self._heartbeat_timeout} s"
            return False

        if pilot.owns_job and now - pilot.last_queue_check >= self._queue_poll_interval:
            pilot.last_queue_check = now
            state = self._query_job_state(pilot.job_id)
            if state is None:
                pilot.missing_job_count += 1
                if pilot.missing_job_count >= _MISSING_JOB_LIMIT:
                    pilot.dead_reason = f"job {pilot.job_id} is no longer in the queue"
                    return False
            else:
                pilot.missing_job_count = 0
                if state.split()[0] in SLURM_FINAL_STATES:
                    pilot.dead_reason = f"job {pilot.job_id} is {state}"
                    return False
        return True

    # ------------------------------------------------------------------ #
    # Workflow submission
    # ------------------------------------------------------------------ #
    def enact(self, workflows: list[Workflow]) -> None:
        """
        Submit workflows to the active pilot.

        Each workflow becomes a :class:`TaskDescription` written to the pilot
        sandbox and is reported ``EXECUTING``. Workflows that cannot run on the
        resource (e.g. GPUs requested on a CPU-only profile) or cannot be
        submitted are reported ``FAILED`` immediately. Already-submitted
        workflows are skipped.

        Parameters
        ----------
        workflows : list of Workflow
            Workflows to submit.
        """
        self._prof.prof("enacting_start", uid=self._uid)
        pilot = self._pilot
        for workflow in workflows:
            if workflow.id in self._execution_status:
                self._logger.info(
                    "Workflow {} is in state {}",
                    workflow,
                    self._get_workflow_state(workflow.id).name,
                )
                continue

            task = None
            try:
                if pilot is None:
                    raise RuntimeError("no active pilot, call setup() first")
                task = TaskDescription.from_workflow(workflow, sandbox_root=self._sandbox_root)
                pilot.launcher.validate(task)
                pilot.channel.submit(task)
            except Exception:
                self._logger.exception(
                    "Workflow {} could not be submitted",
                    workflow.id,
                )
                with self._monitoring_lock:
                    self._execution_status[workflow.id] = {
                        "state": States.FAILED,
                        "endpoint": task,
                        "pilot": pilot,
                        "start_time": datetime.now(),
                        "end_time": datetime.now(),
                    }
                self._notify([workflow.id], States.FAILED, [None])
                continue

            self._logger.info("Enacted workflow {} as task {}", workflow.id, task.uid)
            with self._monitoring_lock:
                self._to_monitor.append(workflow.id)
                self._execution_status[workflow.id] = {
                    "state": States.EXECUTING,
                    "endpoint": task,
                    "pilot": pilot,
                    "start_time": datetime.now(),
                    "end_time": None,
                }
            self._notify([workflow.id], States.EXECUTING, [None])

        self._prof.prof("enacting_stop", uid=self._uid)

        if self._monitoring_thread is None and self._to_monitor:
            self._logger.info("Starting monitor thread")
            self._monitoring_thread = mt.Thread(
                target=self._monitor, name="monitor-thread", daemon=True
            )
            self._monitoring_thread.start()

    def _notify(
        self, workflow_ids: list[int], new_state: States, step_ids: list[str | None]
    ) -> None:
        with self._cb_lock:
            callbacks = list(self._callbacks.values())
        for cb in callbacks:
            cb(workflow_ids=workflow_ids, new_state=new_state, step_ids=step_ids)

    # ------------------------------------------------------------------ #
    # Monitoring
    # ------------------------------------------------------------------ #
    def _monitor(self):
        """
        Turn the agent's task states into callbacks, in a background thread.

        Every ``poll_interval`` seconds it reads the state file of each
        monitored workflow. Workflows whose pilot died without reporting a
        final state are failed.
        """
        self._prof.prof("workflow_monitor_start", uid=self._uid)
        while not self._terminate_monitor.is_set():
            self._poll_states()
            self._terminate_monitor.wait(self._poll_interval)
        self._prof.prof("workflow_monitor_end", uid=self._uid)

    def _poll_states(self) -> None:
        """Report finished workflows and fail those of dead pilots."""
        with self._monitoring_lock:
            monitored = [(wid, self._execution_status[wid]) for wid in self._to_monitor]

        results = []
        orphans: dict[int, list[int]] = {}
        pilots: dict[int, _Pilot] = {}
        for wid, entry in monitored:
            pilot = entry["pilot"]
            state = pilot.channel.read_state(entry["endpoint"].uid)
            if state and state.get("state") in FINAL_STATES:
                results.append((wid, States[state["state"]], state.get("step_id"), state))
            else:
                orphans.setdefault(id(pilot), []).append(wid)
                pilots[id(pilot)] = pilot

        for key, wids in orphans.items():
            pilot = pilots[key]
            if pilot is not self._pilot or not self._pilot_alive(pilot):
                reason = pilot.dead_reason or "pilot was torn down"
                results += self._fail_orphans(pilot, wids, reason)

        self._finish(results)

    def _fail_orphans(self, pilot: _Pilot, wids: list[int], reason: str) -> list[tuple]:
        """Return failure results for ``wids``; re-reads states to avoid races."""
        results = []
        for wid in wids:
            state = pilot.channel.read_state(self._execution_status[wid]["endpoint"].uid)
            if state and state.get("state") in FINAL_STATES:
                results.append((wid, States[state["state"]], state.get("step_id"), state))
            else:
                results.append((wid, States.FAILED, None, {"error": reason}))
        return results

    def _finish(self, results: list[tuple]) -> None:
        """Record final states and invoke callbacks, grouped by state."""
        grouped: dict[States, tuple] = {States.DONE: ([], []), States.FAILED: ([], [])}
        with self._monitoring_lock:
            for wid, state, step_id, info in results:
                if wid not in self._to_monitor:
                    continue  # already reported
                self._to_monitor.remove(wid)
                self._execution_status[wid]["state"] = state
                self._execution_status[wid]["end_time"] = datetime.now()
                self._execution_status[wid]["info"] = info
                grouped[state][0].append(wid)
                grouped[state][1].append(step_id)
                self._logger.debug(
                    "Workflow {} is {} (step {}): {}", wid, state.name, step_id, info
                )
                if state is States.FAILED:
                    self._log_failure(wid, info)
                self._prof.prof(
                    "workflow_success" if state is States.DONE else "workflow_failure",
                    uid=self._uid,
                )

        for state, (wids, step_ids) in grouped.items():
            if wids:
                self._notify(wids, state, step_ids)

    def _log_failure(self, wid: int, info: dict[str, Any]) -> None:
        """Log why workflow ``wid`` failed and where its stderr is."""
        reason = info.get("error") or f"exit code {info.get('exit_code')}"
        stderr_path = self._execution_status[wid]["endpoint"].stderr_path
        if os.path.exists(stderr_path):  # missing when the task never started
            reason += f", see {stderr_path}"
        self._logger.error("Workflow {} failed: {}", wid, reason)

    # ------------------------------------------------------------------ #
    # Status / callbacks
    # ------------------------------------------------------------------ #
    def update_status(self, workflow, new_state):
        """
        Update the execution state of a tracked workflow.

        Parameters
        ----------
        workflow : int
            The workflow ID to update.
        new_state : States
            The new state to assign.
        """
        if workflow not in self._execution_status:
            self._logger.warning("Has not enacted on workflow {} yet.", workflow)
        else:
            self._execution_status[workflow]["state"] = new_state

    def register_state_cb(self, cb):
        """
        Register a callback for workflow state updates.

        Parameters
        ----------
        cb : callable
            Invoked with ``workflow_ids``, ``new_state``, and ``step_ids`` when
            workflows change state. Stored keyed by function name.
        """
        with self._cb_lock:
            self._callbacks[cb.__name__] = cb

    # ------------------------------------------------------------------ #
    # Teardown
    # ------------------------------------------------------------------ #
    def teardown(self, timeout: float | None = None):
        """
        Stop the active pilot and release its allocation.

        Asks the agent to stop, waits up to ``timeout`` seconds for it to fail
        its unfinished tasks and exit, then cancels the job if this enactor
        submitted it. Inherited allocations are never cancelled. Workflows of
        the pilot that are still unfinished afterwards are failed.

        Parameters
        ----------
        timeout : float, optional
            Seconds to wait for the agent. Defaults to ``stop_timeout``.
        """
        with self._pilot_lock:
            pilot = self._pilot
            if pilot is None or pilot.stopping:
                # The bookkeeper's work thread and terminate() may race here.
                self._logger.warning("No pilot to tear down.")
                return
            pilot.stopping = True

        self._logger.info("Tearing down pilot {}", pilot.job_id)
        timeout = self._stop_timeout if timeout is None else timeout
        pilot.channel.request_stop()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pilot.proc is not None:
                # A local agent reports DONE just before it exits: wait for the exit.
                if pilot.proc.poll() is not None:
                    break
            else:
                heartbeat = pilot.channel.read_heartbeat()
                if heartbeat and heartbeat.get("state") == PILOT_DONE:
                    break
            if pilot.owns_job and self._query_job_state(pilot.job_id) is None:
                break
            time.sleep(min(self._poll_interval, 1.0))

        if pilot.owns_job:
            self._cancel_job(pilot.job_id)
        if pilot.proc is not None and pilot.proc.poll() is None:
            pilot.proc.terminate()
            try:
                pilot.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pilot.proc.kill()

        with self._pilot_lock:
            if self._pilot is pilot:
                self._pilot = None
        # Workflows of this pilot still without a final state are failed now.
        self._poll_states()
        self._prof.prof("pilot_stopped", uid=self._uid)

    def _cancel_job(self, job_id: str) -> None:
        """Cancel the pilot job with ``scancel``."""
        self._logger.debug("Cancelling job {}", job_id)
        subprocess.run(["scancel", str(job_id)], check=False, capture_output=True, text=True)

    def terminate(self):
        """Stop the monitor thread and tear down the active pilot, if any."""
        self._logger.info("Start terminating procedure")
        self._prof.prof("str_terminating", uid=self._uid)
        if self._pilot is not None:
            self.teardown(timeout=min(self._stop_timeout, 15.0))
        self._terminate_monitor.set()
        if self._monitoring_thread:
            self._prof.prof("monitor_terminate", uid=self._uid)
            self._monitoring_thread.join()
            self._prof.prof("monitor_terminated", uid=self._uid)
        self._logger.debug("Enactor terminated")
