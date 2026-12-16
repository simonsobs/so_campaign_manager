import os
from math import ceil

from pydantic import BaseModel, Field


class TaskDescription(BaseModel):
    """
    Description of a single executable unit run by the pilot agent.

    A task is what crosses the shared filesystem between the enactor and the
    agent, so it is a plain, JSON-serialisable model. Resource fields follow
    the RADICAL-Pilot vocabulary the campaign manager already used.

    Attributes
    ----------
    uid : str
        Unique task identifier within a pilot, e.g. ``"workflow.3"``.
    executable : str
        Program to execute.
    arguments : list of str
        Arguments passed to ``executable``.
    sandbox : str or None
        Working directory of the task. Created by the agent if missing.
    environment : dict of str to str
        Extra environment variables. They override the variables set by the
        launcher (e.g. ``OMP_NUM_THREADS``).
    pre_exec : list of str
        Shell lines executed in every rank before ``executable``. A failing
        line fails the task.
    ranks : int
        Number of processes (MPI ranks), ``srun --ntasks``.
    cores_per_rank : int
        CPU cores per rank, ``srun --cpus-per-task``.
    mem_per_rank : int or None
        Memory per rank in MB. ``None`` lets the site default apply.
    gpus_per_rank : int
        GPUs per rank.
    threading : str
        ``"openmp"`` exports the OpenMP environment for ``cores_per_rank``
        threads; ``"none"`` leaves it untouched.
    """

    uid: str
    executable: str
    arguments: list[str] = Field(default_factory=list)
    sandbox: str | None = None
    environment: dict[str, str] = Field(default_factory=dict)
    pre_exec: list[str] = Field(default_factory=list)
    ranks: int = Field(default=1, ge=1)
    cores_per_rank: int = Field(default=1, ge=1)
    mem_per_rank: int | None = Field(default=None, ge=1)
    gpus_per_rank: int = Field(default=0, ge=0)
    threading: str = "openmp"

    @property
    def cores(self) -> int:
        """Total number of cores requested by the task."""
        return self.ranks * self.cores_per_rank

    @property
    def memory(self) -> int:
        """Total memory requested by the task in MB (``0`` when unspecified)."""
        return self.ranks * self.mem_per_rank if self.mem_per_rank else 0

    @property
    def stdout_path(self) -> str:
        """File in the sandbox that receives the task's standard output."""
        return os.path.join(self.sandbox or "", f"{self.uid}.out")

    @property
    def stderr_path(self) -> str:
        """File in the sandbox that receives the task's standard error."""
        return os.path.join(self.sandbox or "", f"{self.uid}.err")

    @classmethod
    def from_workflow(
        cls, workflow, uid: str | None = None, sandbox_root: str | None = None
    ) -> "TaskDescription":
        """
        Build a task from a campaign :class:`~socm.core.models.Workflow`.

        ``workflow.resources.memory`` is interpreted as the total memory of the
        workflow in MB (as produced by the ``socm`` CLI) and divided evenly
        across ranks.

        Parameters
        ----------
        workflow : Workflow
            The workflow to translate.
        uid : str, optional
            Task identifier. Defaults to ``"workflow.<id>"``.
        sandbox_root : str, optional
            Directory the task's sandbox, ``<workflow name>.<id>``, is created
            in when the workflow has no ``base_path``.

        Returns
        -------
        TaskDescription
            The task that executes the workflow.
        """
        resources = workflow.resources
        ranks = int(getattr(resources, "ranks", 1) or 1)
        threads = int(getattr(resources, "threads", 1) or 1)
        memory = getattr(resources, "memory", None)
        mem_per_rank = ceil(float(memory) / ranks) if memory else None

        arguments: list[str] = []
        if workflow.subcommand:
            arguments.append(workflow.subcommand)
        arguments += [str(arg) for arg in workflow.get_arguments()]

        sandbox = None
        root = getattr(workflow, "base_path", None) or sandbox_root
        if root:
            # Absolute, because the agent does not run where socm was started.
            sandbox = os.path.join(os.path.abspath(root), f"{workflow.name}.{workflow.id}")

        return cls(
            uid=uid or f"workflow.{workflow.id}",
            executable=workflow.executable,
            arguments=arguments,
            sandbox=sandbox,
            environment=dict(workflow.environment or {}),
            ranks=ranks,
            cores_per_rank=threads,
            mem_per_rank=mem_per_rank,
            gpus_per_rank=int(getattr(resources, "gpus", 0) or 0),
        )
