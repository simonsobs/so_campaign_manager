"""Tests for socm.pilot.channel."""

import os
import time

import pytest

from socm.pilot.channel import DONE, PILOT_RUNNING, FileChannel, atomic_write_json, read_json
from socm.pilot.task import TaskDescription


def test_atomic_write_leaves_no_temporary_files(tmp_path):
    path = tmp_path / "x.json"
    atomic_write_json(str(path), {"a": 1})
    assert read_json(str(path)) == {"a": 1}
    assert os.listdir(tmp_path) == ["x.json"]
    assert read_json(str(tmp_path / "missing.json")) is None


def test_submit_and_claim_in_order(tmp_path):
    channel = FileChannel(str(tmp_path / "pilot"))
    for i in range(3):
        channel.submit(TaskDescription(uid=f"t{i}", executable="x"))
        # Distinct modification times keep the order deterministic.
        path = os.path.join(channel.root, "tasks", "new", f"t{i}.json")
        os.utime(path, (time.time() + i, time.time() + i))
    # In-flight writes are ignored.
    open(os.path.join(channel.root, "tasks", "new", "t9.json.tmp.1"), "w").close()

    assert [t.uid for t in channel.claim()] == ["t0", "t1", "t2"]
    assert channel.claim() == []
    assert sorted(os.listdir(os.path.join(channel.root, "tasks", "claimed"))) == ["t0.json", "t1.json", "t2.json"]


def test_task_states(tmp_path):
    channel = FileChannel(str(tmp_path))
    assert channel.read_state("t") is None
    channel.write_state("t", DONE, exit_code=0, step_id="1.2")
    state = channel.read_state("t")
    assert state["state"] == DONE
    assert state["exit_code"] == 0
    assert state["step_id"] == "1.2"


def test_config_heartbeat_and_stop(tmp_path):
    channel = FileChannel(str(tmp_path))
    with pytest.raises(FileNotFoundError):
        channel.read_config()
    channel.write_config({"walltime": 5})
    assert channel.read_config() == {"walltime": 5}

    assert channel.read_heartbeat() is None
    channel.write_heartbeat(PILOT_RUNNING, cores=8)
    assert channel.read_heartbeat()["cores"] == 8

    assert not channel.stop_requested()
    channel.request_stop()
    assert channel.stop_requested()


def test_output_dir_is_created(tmp_path):
    channel = FileChannel(str(tmp_path))
    assert os.path.isdir(channel.output_dir("t"))
