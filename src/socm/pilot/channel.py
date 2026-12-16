import json
import os
import time
from typing import Any

from .task import TaskDescription

# Task states written by the agent. They match ``socm.utils.states.States``
# names so the enactor can map them with ``States[name]``.
EXECUTING = "EXECUTING"
DONE = "DONE"
FAILED = "FAILED"
FINAL_STATES = {DONE, FAILED}

# Pilot (agent) states reported in the heartbeat.
PILOT_RUNNING = "RUNNING"
PILOT_DONE = "DONE"


def atomic_write_json(path: str, data: dict[str, Any]) -> None:
    """
    Write ``data`` as JSON so readers never observe a partial file.

    The content is written to a temporary file in the same directory and then
    renamed over ``path``; a rename within a directory is atomic on POSIX
    filesystems, including GPFS.
    """
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path: str) -> dict[str, Any] | None:
    """Return the JSON content of ``path`` or ``None`` if it is missing or unreadable."""
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


class FileChannel:
    """
    File-based protocol between the enactor and a pilot agent.

    Both sides only need access to the same directory. Layout::

        <root>/pilot.json             agent configuration (written by the enactor)
        <root>/heartbeat.json         agent liveness and capacity
        <root>/control/stop           stop request (written by the enactor)
        <root>/tasks/new/<uid>.json   submitted tasks
        <root>/tasks/claimed/         tasks picked up by the agent
        <root>/state/<uid>.json       task states (written by the agent)
        <root>/outputs/<uid>/         step id, and the sandbox of a task that names none

    Every write is atomic (see :func:`atomic_write_json`) and every file has a
    single writer, so no locking is needed across hosts.

    Parameters
    ----------
    root : str
        The pilot sandbox. Created if it does not exist.
    """

    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self._new = os.path.join(self.root, "tasks", "new")
        self._claimed = os.path.join(self.root, "tasks", "claimed")
        self._state = os.path.join(self.root, "state")
        self._outputs = os.path.join(self.root, "outputs")
        self._control = os.path.join(self.root, "control")
        for path in (self._new, self._claimed, self._state, self._outputs, self._control):
            os.makedirs(path, exist_ok=True)

    @property
    def config_path(self) -> str:
        return os.path.join(self.root, "pilot.json")

    @property
    def heartbeat_path(self) -> str:
        return os.path.join(self.root, "heartbeat.json")

    # -- configuration --------------------------------------------------- #
    def write_config(self, config: dict[str, Any]) -> None:
        atomic_write_json(self.config_path, config)

    def read_config(self) -> dict[str, Any]:
        config = read_json(self.config_path)
        if config is None:
            raise FileNotFoundError(f"No pilot configuration at {self.config_path}")
        return config

    # -- tasks ------------------------------------------------------------ #
    def submit(self, task: TaskDescription) -> None:
        """Queue ``task`` for the agent."""
        atomic_write_json(os.path.join(self._new, f"{task.uid}.json"), task.model_dump())

    def claim(self) -> list[TaskDescription]:
        """
        Move all newly submitted tasks to ``claimed`` and return them.

        Tasks are returned in submission order (file modification time).
        """
        entries = []
        for name in os.listdir(self._new):
            if not name.endswith(".json"):
                continue  # temporary files of in-flight writes
            path = os.path.join(self._new, name)
            try:
                entries.append((os.stat(path).st_mtime, name))
            except FileNotFoundError:
                continue
        tasks = []
        for _, name in sorted(entries):
            src = os.path.join(self._new, name)
            dst = os.path.join(self._claimed, name)
            try:
                os.replace(src, dst)
            except FileNotFoundError:
                continue
            data = read_json(dst)
            if data is not None:
                tasks.append(TaskDescription(**data))
        return tasks

    def output_dir(self, uid: str) -> str:
        """Return (and create) the output directory of task ``uid``."""
        path = os.path.join(self._outputs, uid)
        os.makedirs(path, exist_ok=True)
        return path

    # -- task states ------------------------------------------------------ #
    def write_state(self, uid: str, state: str, **info: Any) -> None:
        """Record the state of task ``uid`` together with extra ``info``."""
        data = {"uid": uid, "state": state, "time": time.time()}
        data.update(info)
        atomic_write_json(os.path.join(self._state, f"{uid}.json"), data)

    def read_state(self, uid: str) -> dict[str, Any] | None:
        """Return the last recorded state of task ``uid``, or ``None``."""
        return read_json(os.path.join(self._state, f"{uid}.json"))

    # -- liveness and control -------------------------------------------- #
    def write_heartbeat(self, state: str, **info: Any) -> None:
        data = {"state": state, "time": time.time()}
        data.update(info)
        atomic_write_json(self.heartbeat_path, data)

    def read_heartbeat(self) -> dict[str, Any] | None:
        return read_json(self.heartbeat_path)

    def request_stop(self) -> None:
        with open(os.path.join(self._control, "stop"), "w") as fh:
            fh.write(str(time.time()))

    def stop_requested(self) -> bool:
        return os.path.exists(os.path.join(self._control, "stop"))
