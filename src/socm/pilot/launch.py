import shlex
from math import ceil

from pydantic import BaseModel, Field

from .task import TaskDescription

# File, inside the task's output directory, where rank 0 records the SLURM
# ``<job_id>.<step_id>`` of the step that executes the task.
STEP_ID_FILE = "step_id"


class LaunchProfile(BaseModel):
    """
    Machine-specific settings for the pilot allocation and its job steps.

    Every :class:`~socm.core.models.Resource` carries one. New machines (or new
    partitions of an existing machine) only need a new profile; new kinds of
    resources need a new :class:`ResourceHandler` listed in ``handlers``.

    Attributes
    ----------
    handlers : list of str
        Names of the registered resource handlers applied to every task, in
        order. See :data:`registered_handlers`.
    cpu_bind : str or None
        Value for ``srun --cpu-bind``. ``None`` omits the flag.
    gpu_bind : str or None
        Value for ``srun --gpu-bind`` for GPU tasks. ``None`` omits the flag.
    default_mem_per_cpu : int or None
        ``srun --mem-per-cpu`` (MB) used for tasks without a memory request.
        ``None`` leaves the site default (``DefMemPerCPU``) in charge.
    srun_args : list of str
        Extra arguments appended to every ``srun``. They come last, so they can
        override the default ``--export=ALL``, which passes the agent's whole
        environment to the task. To add a variable and keep the rest, use
        ``--export=ALL,NAME=value``.
    account, partition, qos, constraint : str or None
        Passed to ``sbatch`` when set. ``qos`` is the fallback used when the
        planned QoS is not requested or the plan has none.
    request_qos : bool
        Whether the pilot requests the QoS chosen by the planner. The
        resource's ``QosPolicy`` names must then be real SLURM QoS names.
    sbatch_args : list of str
        Extra ``sbatch`` arguments for the pilot job.
    modules : list of str
        Environment modules loaded, in order, with ``module load`` before
        ``pre_exec`` and before the agent starts. Nothing is purged: the
        modules are added to the campaign manager's environment. When set,
        the agent runs with the ``python3`` these modules provide.
    pre_exec : list of str
        Shell lines run in the pilot job after ``modules`` are loaded and
        before the agent starts, e.g. activating a virtual environment. Each
        entry must be a complete command; an ``if`` or a loop split across
        several entries is not supported. An entry whose final exit status
        is non-zero stops the pilot.
    """

    handlers: list[str] = Field(default_factory=lambda: ["cpu", "memory"])
    cpu_bind: str | None = "cores"
    gpu_bind: str | None = "closest"
    default_mem_per_cpu: int | None = None
    srun_args: list[str] = Field(default_factory=list)
    account: str | None = None
    partition: str | None = None
    qos: str | None = None
    request_qos: bool = False
    constraint: str | None = None
    sbatch_args: list[str] = Field(default_factory=lambda: ["--exclusive"])
    modules: list[str] = Field(default_factory=list)
    pre_exec: list[str] = Field(default_factory=list)


class ResourceHandler:
    """
    Translate one kind of task resource into ``srun`` arguments and environment.

    Subclasses are registered with :func:`register_handler` and enabled per
    machine through :attr:`LaunchProfile.handlers`.
    """

    name: str = ""

    def validate(self, task: TaskDescription, profile: LaunchProfile) -> None:
        """Raise ``ValueError`` if ``task`` cannot be launched with ``profile``."""

    def srun_args(self, task: TaskDescription, profile: LaunchProfile) -> list[str]:
        """Return the ``srun`` arguments for ``task``."""
        return []

    def environment(
        self, task: TaskDescription, profile: LaunchProfile
    ) -> dict[str, str]:
        """Return environment variables required by ``task``."""
        return {}


registered_handlers: dict[str, type[ResourceHandler]] = {}


def register_handler(cls: type[ResourceHandler]) -> type[ResourceHandler]:
    """Class decorator that registers a :class:`ResourceHandler` by its ``name``."""
    registered_handlers[cls.name] = cls
    return cls


@register_handler
class CpuHandler(ResourceHandler):
    """Ranks, cores per rank and OpenMP threading."""

    name = "cpu"

    def srun_args(self, task, profile):
        args = [
            f"--ntasks={task.ranks}",
            f"--cpus-per-task={task.cores_per_rank}",
            "--exact",
        ]
        if profile.cpu_bind:
            args.append(f"--cpu-bind={profile.cpu_bind}")
        return args

    def environment(self, task, profile):
        if task.threading != "openmp":
            return {}
        return {
            "OMP_NUM_THREADS": str(task.cores_per_rank),
            "OMP_PLACES": "cores",
            "OMP_PROC_BIND": "close",
        }


@register_handler
class MemoryHandler(ResourceHandler):
    """
    Per-rank memory.

    SLURM's ``--mem`` is per node, which is wrong for steps spanning several
    nodes, so memory is requested per CPU, as in the patched RADICAL-Pilot
    ``srun`` launch method.
    """

    name = "memory"

    def srun_args(self, task, profile):
        if task.mem_per_rank:
            mem_per_cpu = ceil(task.mem_per_rank / task.cores_per_rank)
        elif profile.default_mem_per_cpu:
            mem_per_cpu = profile.default_mem_per_cpu
        else:
            return []
        return [f"--mem-per-cpu={mem_per_cpu}M"]


@register_handler
class GpuHandler(ResourceHandler):
    """GPUs per rank."""

    name = "gpu"

    def srun_args(self, task, profile):
        if not task.gpus_per_rank:
            return []
        args = [f"--gpus-per-task={task.gpus_per_rank}"]
        if profile.gpu_bind:
            args.append(f"--gpu-bind={profile.gpu_bind}")
        return args


class SrunLauncher:
    """
    Build the ``srun`` command that runs a task as a step of the allocation.

    Parameters
    ----------
    profile : LaunchProfile
        Machine settings, including the handlers to apply.

    Raises
    ------
    KeyError
        If the profile names a handler that is not registered.
    """

    def __init__(self, profile: LaunchProfile):
        self._profile = profile
        self._handlers = [registered_handlers[name]() for name in profile.handlers]

    @property
    def profile(self) -> LaunchProfile:
        return self._profile

    def validate(self, task: TaskDescription) -> None:
        """
        Check that the enabled handlers can satisfy every request of ``task``.

        Raises
        ------
        ValueError
            If the task cannot be launched on this machine.
        """
        if task.gpus_per_rank and "gpu" not in self._profile.handlers:
            raise ValueError(
                f"Task {task.uid} requests GPUs but the resource has no 'gpu' handler"
            )
        for handler in self._handlers:
            handler.validate(task, self._profile)

    def environment(self, task: TaskDescription) -> dict[str, str]:
        """Return the launcher environment for ``task``; task variables win."""
        env: dict[str, str] = {}
        for handler in self._handlers:
            env.update(handler.environment(task, self._profile))
        env.update(task.environment)
        return env

    def command(self, task: TaskDescription, output_dir: str) -> list[str]:
        """
        Return the ``srun`` argv for ``task``.

        The payload runs under ``bash -c``: rank 0 first writes the step's
        ``<job_id>.<step_id>`` to ``<output_dir>/step_id``, then the
        ``pre_exec`` lines run and the executable replaces the shell so its
        exit code is the step's exit code.

        Parameters
        ----------
        task : TaskDescription
            The task to launch.
        output_dir : str
            Directory where the step id file is written.

        Returns
        -------
        list of str
            The ``srun`` command line.
        """
        self.validate(task)
        cmd = ["srun", f"--job-name={task.uid}"]
        for handler in self._handlers:
            cmd += handler.srun_args(task, self._profile)
        # Explicit, so that SLURM_EXPORT_ENV cannot drop the agent's environment.
        cmd.append("--export=ALL")
        if task.sandbox:
            cmd.append(f"--chdir={task.sandbox}")
        cmd += list(self._profile.srun_args)

        step_file = shlex.quote(f"{output_dir}/{STEP_ID_FILE}")
        lines = [
            (
                'if [ "${SLURM_PROCID:-0}" = "0" ]; then '
                f'echo "${{SLURM_JOB_ID}}.${{SLURM_STEP_ID}}" > {step_file}; fi'
            ),
            "set -e",
        ]
        lines += task.pre_exec
        lines.append("exec " + shlex.join(shlex.split(task.executable) + task.arguments))
        cmd += ["bash", "-c", "\n".join(lines)]
        return cmd
