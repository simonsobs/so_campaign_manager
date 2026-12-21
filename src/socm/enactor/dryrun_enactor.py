# Imports from general packages
import os
import threading as mt
from copy import deepcopy
from datetime import UTC, datetime
from time import sleep

# Imports from dependent packages
import radical.utils as ru

from socm.core import Resource, Workflow
from socm.enactor.base import Enactor
from socm.utils.states import States


class DryrunEnactor(Enactor):
    """
    The DryrunEnactor is responsible for simulating the execution of workflows
    on resources without actually running them. It takes as input a list of
    tuples <workflow, resource> and emulates the execution of workflows on their
    selected resources for testing and validation purposes.
    """

    def __init__(self, sid: str):
        super().__init__(sid=sid)
        # List with all the workflows that are executing and require to be
        # monitored. This list is atomic and requires a lock
        self._to_monitor = []

        os.environ["RADICAL_CONFIG_USER_DIR"] = os.path.join(
            os.path.dirname(__file__) + "/../configs/"
        )
        self._prof.prof("enactor_setup", uid=self._uid)
        # Lock to provide atomicity in the monitoring data structure
        self._monitoring_lock = ru.RLock("cm.monitor_lock")
        self._cb_lock = ru.RLock("enactor.cb_lock")
        self._callbacks = {}

        # Creating a thread to execute the monitoring method.
        self._monitoring_thread = None  # Private attribute that will hold the thread
        self._terminate_monitor = mt.Event()  # Thread event to terminate.

        self._run = False
        self._resource = None
        self._prof.prof("enactor_started", uid=self._uid)
        self._logger.info("Enactor is ready")

    def setup(
        self,
        resource: Resource,
        walltime: int,
        cores: int,
        execution_schema: str | None = None,
        qos: str | None = None,
    ) -> None:
        """
        Set up the dry-run enactor with resource configuration.

        Parameters
        ----------
        resource : Resource
            The HPC resource definition.
        walltime : int
            Maximum walltime in minutes (unused in dry run).
        cores : int
            Number of cores (unused in dry run).
        execution_schema : str or None, optional
            The access schema (unused in dry run).
        qos : str or None, optional
            The planned QoS name (unused in dry run).
        """
        self._resource = resource


    def enact(self, workflows: list[Workflow]) -> None:
        """
        Simulate the submission of workflows for execution.

        Parameters
        ----------
        workflows : list of Workflow
            The workflows to simulate execution for.
        """

        self._prof.prof("enacting_start", uid=self._uid)
        for workflow in workflows:
            # If the enactor has already received a workflow issue a warning and
            # proceed.
            if workflow.id in self._execution_status:
                self._logger.info(
                    "Workflow {} is in state {}",
                    workflow,
                    self._get_workflow_state(workflow.id).name,
                )
                continue

            try:
                # Create a calculator task. This is equivalent because with
                # the emulated resources, a workflow is a number of operations
                # that need to be executed.

                with self._monitoring_lock:
                    self._to_monitor.append(workflow.id)
                    self._execution_status[workflow.id] = {
                        "state": States.EXECUTING,
                        "exec_thread": None,
                        "start_time": datetime.now(UTC),
                        "end_time": None,
                    }

                for cb in self._callbacks:
                    self._callbacks[cb](
                        workflow_ids=[workflow.id],
                        new_state=States.EXECUTING,
                        step_ids=[None],
                    )
                # Execute the task.
            except Exception:
                self._logger.exception(f"Workflow {workflow} could not be executed")

        self._prof.prof("enacting_stop", uid=self._uid)
        # If there is no monitoring tasks, start one.
        if self._monitoring_thread is None and self._to_monitor:
            self._logger.info("Starting monitor thread")
            self._monitoring_thread = mt.Thread(
                target=self._monitor, name="monitor-thread"
            )
            self._monitoring_thread.start()
        sleep(1)

    def _monitor(self):
        """
        Monitor simulated workflow execution in a background thread.

        Immediately marks all submitted workflows as DONE and invokes
        registered callbacks.
        """

        while not self._terminate_monitor.is_set():
            if self._to_monitor:
                workflows_executing = [f"workflow.{workflow_id}" for workflow_id in self._to_monitor]
                self._prof.prof("workflow_monitor_start", uid=self._uid)
                # with self._monitoring_lock:
                # It does not iterate correctly.
                monitoring_list = deepcopy(self._to_monitor)
                # self._logger.info("Monitoring workflows %s" % monitoring_list)
                to_remove_wfs = []
                to_remove_sids = []
                self._logger.debug(f"Executing workflows: {workflows_executing}, monitoring list: {monitoring_list}")
                for workflow_id in monitoring_list:
                    if f"workflow.{workflow_id}" in workflows_executing:
                        with self._monitoring_lock:
                            self._logger.debug(f"workflow.{workflow_id} Done")
                            self._execution_status[workflow_id]["state"] = States.DONE
                            self._execution_status[workflow_id][
                                "end_time"
                            ] = datetime.now(UTC)
                            self._logger.debug(
                                "Workflow {} finished: {}, step_id: {}",
                                workflow_id,
                                self._execution_status[workflow_id]["end_time"],
                                0,
                            )
                            to_remove_wfs.append(workflow_id)
                            to_remove_sids.append(0)
                        self._prof.prof("workflow_success", uid=self._uid)
                if to_remove_wfs:
                    for cb in self._callbacks:
                        self._callbacks[cb](
                            workflow_ids=to_remove_wfs,
                            new_state=States.DONE,
                            step_ids=to_remove_sids,
                        )
                    with self._monitoring_lock:
                        for wid in to_remove_wfs:
                            self._to_monitor.remove(wid)
                self._prof.prof("workflow_monitor_end", uid=self._uid)

    def get_status(self, workflows: str | list[str] | None = None) -> dict[str, States]:
        """
        Get the execution state of one or more workflows.

        Parameters
        ----------
        workflows : str, list of str, or None, optional
            A workflow ID, a list of workflow IDs, or None to get all.

        Returns
        -------
        dict
            A dictionary mapping workflow IDs to their current state.
        """

        status = {}
        if workflows is None:
            for workflow in self._execution_status:
                status[workflow] = self._execution_status[workflow]["state"]
        elif isinstance(workflows, list):
            for workflow in workflows:
                status[workflow] = self._execution_status[workflow]["state"]
        else:
            status[workflows] = self._execution_status[workflows]["state"]

        return status

    def update_status(self, workflow, new_state):
        """
        Update the execution state of a workflow.

        Parameters
        ----------
        workflow : str
            The workflow ID to update.
        new_state : States
            The new state to set for the workflow.
        """

        if workflow not in self._execution_status:
            self._logger.warning(
                "Has not enacted on workflow {} yet.",
                workflow,
            )
        else:
            self._execution_status[workflow]["state"] = new_state

    def terminate(self):
        """Terminate the dry-run Enactor and stop the monitor thread."""
        self._logger.info("Start terminating procedure")
        self._prof.prof("str_terminating", uid=self._uid)
        if self._monitoring_thread:
            self._prof.prof("monitor_terminate", uid=self._uid)
            self._terminate_monitor.set()
            self._monitoring_thread.join()
            self._prof.prof("monitor_terminated", uid=self._uid)
        self._logger.debug("Monitor thread terminated")
        self._logger.debug("Enactor thread terminated")

    def register_state_cb(self, cb):
        """
        Register a callback function for workflow state updates.

        Parameters
        ----------
        cb : callable
            A callback function invoked when workflow states change.
        """

        with self._cb_lock:
            cb_name = cb.__name__
            self._callbacks[cb_name] = cb

    def teardown(self):
        """Tear down the dry-run Enactor, ensuring all resources are cleaned up."""
        self._logger.info("Tearing down the Enactor")
