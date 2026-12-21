import os
import threading as mt
from math import ceil, floor
from pathlib import Path
from time import sleep

import radical.utils as ru
import toml
from slurmise.api import Slurmise
from slurmise.job_data import JobData
from slurmise.job_parse.file_parsers import FileMD5
from slurmise.slurm import parse_slurm_job_metadata

from ..core import Campaign, PlanEntry, Workflow
from ..enactor import DryrunEnactor, registered_enactors
from ..planner import HeftPlanner
from ..resources import registered_resources
from ..utils.log import get_logger
from ..utils.states import CFINAL, States

# Environment variable pointing to a persistent Slurmise directory, so that job
# history accumulates across campaigns.
SLURMISE_DIR_ENV = "SOCM_SLURMISE_DIR"


def resolve_slurmise_dir(base_path: str | None = None) -> str:
    """
    Return the directory Slurmise should use for its database and models.

    Precedence: ``$SOCM_SLURMISE_DIR``, then ``<base_path>/slurmise_dir``,
    then ``<cwd>/slurmise_dir``.

    Parameters
    ----------
    base_path : str, optional
        The campaign base path.

    Returns
    -------
    str
        The absolute path of the Slurmise directory.
    """
    env_dir = os.environ.get(SLURMISE_DIR_ENV)
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    return os.path.abspath(os.path.join(base_path or os.getcwd(), "slurmise_dir"))


def write_slurmise_toml(slurmise_dir: str, dest: Path) -> Path:
    """
    Write a minimal Slurmise config pointing at ``slurmise_dir``.

    Slurmise only accepts a TOML path, so the config is written to disk. Job
    specs are not needed: the Bookkeeper builds ``JobData`` from the workflow
    fields and records it with ``raw_record``.

    Parameters
    ----------
    slurmise_dir : str
        Value for ``[slurmise] base_dir``.
    dest : Path
        Where to write the generated TOML file.

    Returns
    -------
    Path
        ``dest``, for passing to ``Slurmise(toml_path=...)``.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(toml.dumps({"slurmise": {"base_dir": slurmise_dir}}))
    return dest


class Bookkeeper:
    """
    Main orchestrator for campaign execution on HPC systems.

    Coordinates the full lifecycle of a campaign: planning workflow
    schedules via the HEFT planner, submitting workflows to SLURM
    through an enactor (RADICAL-Pilot or dryrun), and monitoring
    their execution state. Uses Slurmise for job prediction and
    recording execution metadata.

    Parameters
    ----------
    campaign : Campaign
        The campaign containing workflows to execute.
    policy : str
        Scheduling policy passed to the HEFT planner.
    target_resource : str
        Name of the HPC resource (must be in ``registered_resources``).
    deadline : float
        Maximum walltime (in minutes) for the entire campaign.
    dryrun : bool, optional
        If True, use a dry-run enactor, overriding ``enactor``.
        Defaults to False.
    enactor : str, optional
        Name of the execution backend to use when ``dryrun`` is False. One of
        the keys in ``socm.enactor.registered_enactors`` (``"rp"`` for
        RADICAL-Pilot, ``"slurm"`` for the native SLURM enactor). Defaults to
        ``"rp"``.
    """

    def __init__(
        self,
        campaign: Campaign,
        policy: str,
        target_resource: str,
        deadline: float,
        dryrun: bool = False,
        enactor: str = "rp",
    ):
        self._campaign = {"campaign": campaign, "state": States.NEW}
        self._session_id = ru.generate_id("socm.session", mode=ru.ID_PRIVATE)
        self._uid = ru.generate_id(
            "bookkeeper.%(counter)04d", mode=ru.ID_CUSTOM, ns=self._session_id
        )

        self._resource = registered_resources[target_resource]()
        self._checkpoints = None
        self._plan_result = None
        self._unavail_resources = []
        self._workflows_state = {}
        self._workflows_execids = {}
        self._objective = deadline
        self._exec_state_lock = ru.RLock("workflows_state_lock")
        self._monitor_lock = ru.RLock("monitor_list_lock")
        # The time in the campaign's world. The first element is the actual time
        # of the campaign world. The second element is the
        # self._time = {"time": 0, "step": []}io

        path = os.getcwd() + "/" + self._session_id
        slurmise_toml = write_slurmise_toml(
            resolve_slurmise_dir(campaign.base_path), Path(path) / "slurmise.toml"
        )
        self._slurmise = Slurmise(toml_path=slurmise_toml)

        self._logger = get_logger(self._uid, path)
        self._prof = ru.Profiler(name=self._uid, path=path)
        self._logger.debug(f"Deadline {deadline}")
        self._planner = HeftPlanner(
            sid=self._session_id,
            policy=policy,
            resources=self._resource,
            objective=deadline
        )

        self._workflows_to_monitor = []
        self._est_end_times = {}
        if dryrun:
            self._enactor = DryrunEnactor(sid=self._session_id)
        else:
            self._enactor = registered_enactors[enactor](sid=self._session_id)
        self._dryrun = dryrun
        self._enactor.register_state_cb(self.state_update_cb)
        self._enactor.register_state_cb(self.workflowid_update_cb)

        # Creating a thread to execute the monitoring and work methods.
        # One flag for both threads may be enough  to monitor and check.
        self._terminate_event = mt.Event()  # Thread event to terminate.
        self._batch_finished = mt.Event()  # Thread event to indicate batch completion.
        self._planning_done = mt.Event()  # Thread event to indicate planning is complete.
        self._current_batch_wf_ids = set()
        self._work_thread = None  # Private attribute that will hold the thread
        self._monitoring_thread = None  # Private attribute that will hold the thread

    def _run_thread(self, target):
        """Run a thread's target; an unexpected error fails the campaign."""
        try:
            target()
        except Exception:
            self._logger.exception("Unexpected error, failing the campaign")
            with self._exec_state_lock:
                self._campaign["state"] = States.FAILED
            self._planning_done.set()

    def _get_campaign_requirements(self) -> dict[int, dict[str, float]]:
        """
        Compute resource requirements for each workflow in the campaign.

        Attempts to predict resource needs via Slurmise. Falls back to
        user-specified workflow resources (with a 10% runtime buffer)
        when predictions are unavailable or produce warnings.

        Returns
        -------
        dict[int, dict[str, float]]
            Mapping of workflow ID to resource requirements containing
            ``req_cpus``, ``req_memory``, and ``req_walltime``.
        """
        workflow_requirements = {}
        total_cores = 1  # self._resource.nodes * self._resource.cores_per_node
        # total_memory = self._resource.nodes * self._resource.memory_per_node
        for workflow in self._campaign["campaign"].workflows:
            # tmp_runtime = np.inf
            cores = 1
            while cores <= total_cores:
                self._logger.debug(
                    f"Workflow command: {workflow.get_command()} and subcommand: {workflow.subcommand}"
                )
                slurm_job, warns = (
                    None,
                    [1, 2],
                )
                # slurm_job, warns = self._slurmise.predict(cmd=workflow.get_command(), job_name=workflow.subcommand)
                # self._logger.debug(
                #     f"Slurm job prediction for {workflow.id}: {slurm_job}, "
                #     f"runtime: {slurm_job.runtime}, memory: {slurm_job.memory}"
                # )
                cores *= 2
                # if tmp_runtime / slurm_job.runtime > 1.5 and slurm_job.memory < total_memory:
                #     tmp_runtime = slurm_job.runtime
                #     cores *= 2
                # else:
                #     break

            if cores > total_cores or len(warns) > 0:
                workflow_requirements[workflow.id] = {
                    "req_cpus": workflow.resources.ranks
                    * workflow.resources.threads,
                    "req_memory": workflow.resources.memory,
                    "req_walltime": workflow.resources.runtime
                    * 1.1,  # Adding 10% to the runtime
                }
            else:
                workflow.resources["ranks"] = cores // 2
                workflow.resources["threads"] = 1
                workflow.resources["memory"] = slurm_job.memory
                workflow_requirements[workflow.id] = {
                    "req_cpus": cores // 2,
                    "req_memory": slurm_job.memory,
                    "req_walltime": slurm_job.runtime
                    * 1.1,  # Adding 10% to the runtime
                }
        return workflow_requirements

    def _update_checkpoints(self, plan_batch: list[PlanEntry]) -> None:
        """
        Create a list of timestamps when workflows may start executing or end.
        """

        self._checkpoints: list[float] = [0]
        self._batch_start: float = float("inf")

        for plan_entry in plan_batch:
            if plan_entry.end_time not in self._checkpoints:
                self._checkpoints.append(plan_entry.end_time)
            if plan_entry.start_time not in self._checkpoints:
                self._checkpoints.append(plan_entry.start_time)
            self._batch_start = min(self._batch_start, plan_entry.start_time)

        self._checkpoints.sort()

    def _verify_objective(self):
        """
        This private method verifies that the plan has not deviated from the
        maximum walltime. It checks the estimated makespan of the campaign and
        compares it with the maximum walltime.
        """

        self._update_checkpoints(self._plan_result.batches[-1].plan)

        return self._checkpoints[-1] <= self._objective

    def _record(self, workflow: Workflow) -> None:
        """
        Record workflow execution data to Slurmise for future predictions.

        Parses SLURM job metadata (runtime, memory) and combines it with
        workflow-specific numerical and categorical fields to build a
        ``JobData`` record. Skipped during dry-run mode.

        Parameters
        ----------
        workflow : Workflow
            The completed workflow whose execution data should be recorded.
        """
        if self._dryrun:
            return

        # Failed runs are not representative of the workflow's needs, and a
        # workflow that never started has no SLURM step to look up.
        execid = self._workflows_execids.get(workflow.id)
        if self._workflows_state.get(workflow.id) is not States.DONE or not execid:
            self._logger.warning(
                f"Not recording workflow {workflow.id}: state "
                f"{self._workflows_state.get(workflow.id)}, execid {execid}"
            )
            return

        self._logger.debug(f"Recording workflow {workflow.id} with execid {execid}")
        slurm_id, step_id = execid.split(".")
        workflow_metadata = parse_slurm_job_metadata(
            slurm_id=slurm_id,
            step_id=step_id,
        )

        numerical_fields = {
            "ranks": workflow.resources["ranks"],
            "threads": workflow.resources["threads"],
        }
        for field in workflow.get_numeric_fields(avoid_attributes=["id"]):
            numerical_fields[field] = getattr(workflow, field)

        categorical_fields = {}
        for field in workflow.get_categorical_fields(
            avoid_attributes=["executable", "name", "context", "output_dir", "query", "depends", "base_path"]
        ):
            val = getattr(workflow, field)
            self._logger.debug(f"Processing categorical field {field} with value {val}")
            if isinstance(val, list):
                for i, item in enumerate(val):
                    field_val = (
                        FileMD5().parse_file(Path(item.split("file://")[-1]).absolute())
                        if item.startswith("file://")
                        else item
                    )
                    categorical_fields[f"{field}_{i}"] = field_val
            else:
                field_val = (
                    FileMD5().parse_file(Path(val.split("file://")[-1]).absolute())
                    if val.startswith("file://")
                    else val
                )
                categorical_fields[field] = field_val

        workflow_jobdata = JobData(
            job_name=workflow.name,
            slurm_id=f"{slurm_id}.{step_id}",
            categorical=categorical_fields,
            numerical=numerical_fields,
            memory=workflow_metadata["max_rss"],
            runtime=workflow_metadata["elapsed_seconds"] / 60,
            cmd=workflow.get_command(),
        )
        self._logger.debug(
            "Workflow {} finished with metadata: {} and jobdata: {}",
            workflow.id,
            workflow_metadata,
            workflow_jobdata,
        )
        self._slurmise.raw_record(job_data=workflow_jobdata)

    def state_update_cb(self, workflow_ids, new_state, **kargs):
        """
        Callback invoked by the enactor when workflow states change.

        Parameters
        ----------
        workflow_ids : list[str]
            IDs of the workflows whose state changed.
        new_state : States
            The new execution state for the workflows.
        """
        self._logger.debug("Workflow {} to state {}", workflow_ids, new_state.name)
        with self._exec_state_lock:
            for workflow_id in workflow_ids:
                self._workflows_state[workflow_id] = new_state
            if self._current_batch_wf_ids and all(
                self._workflows_state.get(wf_id) in CFINAL
                for wf_id in self._current_batch_wf_ids
            ):
                self._batch_finished.set()

    def workflowid_update_cb(self, workflow_ids, step_ids, **kargs):
        """
        Callback invoked by the enactor to map workflow IDs to SLURM step IDs.

        Parameters
        ----------
        workflow_ids : list[str]
            IDs of the workflows.
        step_ids : list[str]
            Corresponding SLURM job/step IDs (format: ``slurm_id.step_id``).
        """
        self._logger.debug("Workflow {} with slurmid {}", workflow_ids, step_ids)
        with self._exec_state_lock:
            for workflow_id, step_id in zip(workflow_ids, step_ids):
                self._workflows_execids[workflow_id] = step_id

    def work(self):
        """
        Execute the campaign by planning and submitting workflows.

        Runs in a dedicated thread. Computes the execution plan via the
        HEFT planner, verifies the campaign can meet its deadline, sets up
        the enactor with the required resources, and continuously submits
        workflows whose dependencies have been satisfied. Respects the
        DAG dependency order from the plan graph.
        """

        # There is no need to check since I know there is no plan.
        self._logger.debug("Campaign state to PLANNING")
        self._prof.prof("planning_start", uid=self._uid)
        try:
            if self._plan_result is None:
                self._logger.debug("Calculating campaign plan")
                with self._exec_state_lock:
                    self._campaign["state"] = States.PLANNING

                workflow_requirements = self._get_campaign_requirements()

                self._plan_result = self._planner.plan(
                    campaign=self._campaign["campaign"].workflows,
                    execution_schema=self._campaign["campaign"].execution_schema,
                    resource_requirements=workflow_requirements,
                    requested_resources=self._campaign["campaign"].requested_resources
                )
        except Exception:
            self._logger.exception("Exception during planning")
            with self._exec_state_lock:
                self._campaign["state"] = States.FAILED
                return
        finally:
            self._planning_done.set()
            self._prof.prof("planning_ended", uid=self._uid)

        self._logger.debug(
            f"Calculated campaign plan batches with {self._plan_result.qos} QOS "
            f"and requesting {self._plan_result.ncores} cores"
        )
        objective_met = self._verify_objective()

        if not objective_met:
            self._logger.error("Objective cannot be satisfied. Ending execution")
            with self._exec_state_lock:
                self._campaign["state"] = States.FAILED
        else:
            for plan_batch in self._plan_result.batches:
                # Checked under the lock run() sets final states with, so a
                # campaign that just failed never starts another batch.
                with self._exec_state_lock:
                    if self._terminate_event.is_set() or self._campaign["state"] in CFINAL:
                        break
                    if self._campaign["state"] != States.EXECUTING:
                        self._campaign["state"] = States.EXECUTING
                        self._logger.debug("Campaign state to EXECUTING")

                wf_id_lookup = {plan_entry.workflow.id: plan_entry for plan_entry in plan_batch.plan}
                self._update_checkpoints(plan_batch.plan)

                if self._plan_result.qos is not None and self._plan_result.qos.max_walltime is not None:
                    max_walltime = self._plan_result.qos.max_walltime
                else:
                    max_walltime = float('inf')

                batch_duration = self._checkpoints[-1] - self._batch_start
                batch_walltime = ceil(min(batch_duration * 1.25, max_walltime))
                self._logger.debug(f"Resource max walltime for batch {batch_walltime}")

                planned_qos = self._plan_result.qos
                self._enactor.setup(
                    resource=self._resource,
                    walltime=batch_walltime,
                    cores=self._plan_result.ncores,
                    execution_schema=self._campaign["campaign"].execution_schema,
                    qos=planned_qos.name if planned_qos is not None else None,
                )

                self._current_batch_wf_ids = set(plan_batch.graph.nodes())
                self._batch_finished.clear()

                self._prof.prof("work_start", uid=self._uid)
                while not self._terminate_event.is_set() and not self._batch_finished.is_set():
                    self._prof.prof("work_submit", uid=self._uid)
                    workflows = []  # Workflows to enact
                    cores = []  # The selected cores
                    memory = []  # The memory per workflow

                    for wf_id in plan_batch.graph.nodes():

                        predecessors_states = set()
                        for predecessor in plan_batch.graph.predecessors(wf_id):
                            predecessors_states.add(self._workflows_state[predecessor])
                        # Do not enact to workflows that sould have been executed
                        # already.
                        if (
                            predecessors_states == set()
                            or predecessors_states == {States.DONE}
                        ) and self._workflows_state[wf_id] == States.NEW:
                            node_slice = (
                                wf_id_lookup[wf_id].memory / self._resource.memory_per_node
                            )
                            threads_per_core = floor(
                                self._resource.cores_per_node
                                * node_slice
                                / len(wf_id_lookup[wf_id].cores)
                            )
                            # print(node_slice, threads_per_core, self._plan[wf_id - 1])
                            workflows.append(wf_id_lookup[wf_id].workflow)
                            cores.append((wf_id_lookup[wf_id].cores, threads_per_core))
                            memory.append(wf_id_lookup[wf_id].memory)

                            self._logger.debug(
                                f"To submit workflows {[x for x in workflows]}"
                                + f" to resources {cores}"
                            )

                            for rc_id in wf_id_lookup[wf_id].cores:
                                self._est_end_times[rc_id] = wf_id_lookup[wf_id].end_time
                    if workflows:
                        self._logger.debug(
                            f"Submitting workflows {[x.id for x in workflows]}"
                            + f" to resources {cores}"
                        )

                    # There is no need to call the enactor when no new things
                    # should happen.
                    # self._logger.debug('Adding items: %s, %s', workflows, resources)
                    if workflows and cores and memory:
                        self._prof.prof("enactor_submit", uid=self._uid)
                        self._enactor.enact(workflows=workflows)
                        self._prof.prof("enactor_submitted", uid=self._uid)

                        with self._monitor_lock:
                            self._workflows_to_monitor += workflows
                            self._unavail_resources += cores
                            self._logger.info(
                                f"Total number of workflows to monitor {len(workflows)}"
                            )
                        self._logger.debug(
                            "Things monitored: {}, {}, {}",
                            self._workflows_to_monitor,
                            self._unavail_resources,
                            self._est_end_times,
                        )

                    self._prof.prof("work_submitted", uid=self._uid)
                    sleep(1)

                if not self._terminate_event.is_set():
                    self._enactor.teardown()

    def monitor(self):
        """
        Monitor running workflows and release resources upon completion.

        Runs in a dedicated thread. Continuously checks workflow states
        and, for any that have reached a final state, records their
        execution data via Slurmise and removes them from the active
        monitoring list along with their allocated resources.
        """
        self._logger.info("Monitor thread started")
        while not self._terminate_event.is_set():
            self._prof.prof("workflow_monitor", uid=self._uid)
            if not self._release_finished():
                sleep(1)  # Sleep for a while if nothing happened.
        # Workflows that finished while shutdown started are still recorded;
        # ones that are still executing are not waited for.
        self._release_finished()
        self._logger.debug("Monitor thread Stopped")

    def _release_finished(self) -> bool:
        """
        Record and stop monitoring every workflow that reached a final state.

        Only DONE workflows are recorded in Slurmise. Their resources are
        released along with them.

        Returns
        -------
        bool
            Whether any workflow was released.
        """
        with self._monitor_lock:
            workflows_snapshot = list(self._workflows_to_monitor)
            resources_snapshot = list(self._unavail_resources)
        finished = []
        for workflow, resource in zip(workflows_snapshot, resources_snapshot, strict=True):
            state = self._workflows_state[workflow.id]
            if state in CFINAL:
                finished.append((workflow, resource))
                if state == States.DONE:
                    try:
                        self._record(workflow)
                    except Exception:
                        self._logger.exception("Workflow {} not recorded", workflow.id)
                self._logger.info("Workflow {} finished", workflow.id)

        if finished:
            with self._monitor_lock:
                for workflow, resource in finished:
                    self._workflows_to_monitor.remove(workflow)
                    self._unavail_resources.remove(resource)
            self._prof.prof("workflow_finished", uid=self._uid)
        return bool(finished)

    def get_makespan(self):
        """
        Return the estimated makespan of the campaign.

        Returns
        -------
        float
            The latest checkpoint time, representing the expected
            completion time of the entire campaign (in minutes).
        """

        if self._checkpoints is None:
            return 0
        return self._checkpoints[-1]

    def terminate(self):
        """
        Gracefully shut down the bookkeeper and all managed threads.

        Terminates the enactor, signals the work and monitor threads
        to stop, and waits for them to join.
        """
        self._logger.info("Start terminating procedure")
        self._prof.prof("str_bookkeper_terminating", uid=self._uid)

        # Stop the threads first, so work() cannot start another batch while
        # the enactor shuts down.
        self._terminate_event.set()

        self._enactor.terminate()
        self._logger.debug("Enactor terminated, terminating threads")

        self._prof.prof("monitor_bookkeper_terminate", uid=self._uid)
        if self._monitoring_thread:
            self._monitoring_thread.join()
        self._prof.prof("monitor_bookkeper_terminated", uid=self._uid)
        self._logger.debug("Monitor thread terminated")

        self._prof.prof("work_bookkeper_terminate", uid=self._uid)
        if self._work_thread:
            self._work_thread.join()  # Private attribute that will hold the thread
        self._prof.prof("work_bookkeper_terminated", uid=self._uid)
        self._logger.debug("Working thread terminated")

        # Callbacks the enactor delivered while it shut down arrived after the
        # monitor's last pass; every thread has stopped, so release them here.
        try:
            self._release_finished()
        except Exception:
            self._logger.exception("Could not release the finished workflows")


    def run(self):
        """
        Run the campaign to completion.

        Initializes workflow states, spawns the work and monitor threads,
        then blocks until all workflows reach a final state (DONE or
        FAILED). Calls ``terminate()`` on exit regardless of outcome.
        """
        try:
            # Populate the execution status dictionary with workflows
            with self._exec_state_lock:
                for workflow in self._campaign["campaign"].workflows:
                    self._workflows_state[workflow.id] = States.NEW
            self._prof.prof("bookkeper_start", uid=self._uid)

            self._logger.info("Starting work thread")
            self._work_thread = mt.Thread(target=self._run_thread, args=(self.work,),
            name=f"bookkeeper-{self._uid}-work")
            self._work_thread.start()

            self._logger.info("Starting monitor thread")
            self._monitoring_thread = mt.Thread(target=self._run_thread, args=(self.monitor,),
            name=f"bookkeeper-{self._uid}-monitor")
            self._monitoring_thread.start()
            self._prof.prof("bookkeper_started", uid=self._uid)

            # This waits regardless if workflows are failing or not. This loop can
            # do meaningful work such as checking the state of the campaign. It can
            # be a while true, until something happens.
            # self._logger.debug(
            #     "Time now: %s, checkpoints: %s", self._time, self._checkpoints
            # )
            self._planning_done.wait()

            self._prof.prof("bookkeper_wait", uid=self._uid)
            while self._campaign["state"] not in CFINAL:
                # Check if all workflows are in a final state. The lock keeps
                # work() from starting another batch while the state changes.
                with self._exec_state_lock:
                    cont = False

                    for workflow in self._campaign["campaign"].workflows:
                        if self._workflows_state[workflow.id] is States.FAILED:
                            self._campaign["state"] = States.FAILED
                            break
                        elif self._workflows_state[workflow.id] not in CFINAL:
                            cont = True

                    if (
                        self._campaign["state"] is not States.FAILED
                        and not cont
                        and not self._workflows_to_monitor
                    ):
                        self._campaign["state"] = States.DONE
                if self._campaign["state"] not in CFINAL:
                    sleep(0.1)  # Outside the lock, so callbacks can update states.

            with self._exec_state_lock:
                if self._campaign["state"] not in CFINAL:
                    self._campaign["state"] = States.DONE
            self._prof.prof("bookkeper_stopping", uid=self._uid)
        except Exception:
            # Top level of the bookkeeper thread: log any failure and always terminate.
            self._logger.exception("Exception occurred")
        finally:
            self.terminate()

    def get_campaign_state(self):
        """Return the current state of the campaign."""
        return self._campaign["state"]

    def get_workflows_state(self):
        """
        Return the current state of every workflow in the campaign.

        Returns
        -------
        dict[str, States]
            Mapping of workflow ID to its current execution state.
        """
        states = {}
        for workflow in self._campaign["campaign"].workflows:
            states[workflow.id] = self._workflows_state[workflow.id]

        return states
