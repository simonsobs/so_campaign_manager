"""
Native pilot for the SO campaign manager.

The pilot replaces RADICAL-Pilot with three small pieces that only rely on the
system SLURM commands and a filesystem shared between the campaign manager and
the compute nodes:

* :mod:`socm.pilot.task` -- the :class:`TaskDescription` exchanged between the
  enactor and the agent.
* :mod:`socm.pilot.launch` -- translation of a task into an ``srun`` command
  through a registry of resource handlers.
* :mod:`socm.pilot.channel` -- the file-based protocol used to submit tasks and
  report their state.
* :mod:`socm.pilot.agent` -- the process that runs inside the SLURM allocation
  (``python -m socm.pilot.agent <sandbox>``).

The agent module is intentionally not imported here so that running it with
``python -m`` does not trigger a double import.
"""

from .channel import FileChannel  # noqa: F401
from .launch import (  # noqa: F401
    LaunchProfile,
    ResourceHandler,
    SrunLauncher,
    register_handler,
    registered_handlers,
)
from .task import TaskDescription  # noqa: F401
