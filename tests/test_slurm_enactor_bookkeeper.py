"""Run a whole campaign through the Bookkeeper with the native SLURM enactor."""

import threading

from socm.bookkeeper import Bookkeeper
from socm.core.models import Campaign, ResourceSpec, Workflow
from socm.utils.states import States


class ShellWorkflow(Workflow):
    script: str = "true"

    def get_command(self, **kwargs) -> str:
        return f"sh -c '{self.script}'"

    def get_arguments(self, **kwargs):
        return ["-c", self.script]


def _campaign(tmp_path, fail=False):
    marker = tmp_path / "order.log"
    workflows = [
        ShellWorkflow(id=1, name="a", executable="sh", script=f"echo a >> {marker}",
                      resources=ResourceSpec(ranks=1, threads=2, memory=100, runtime=1)),
        ShellWorkflow(id=2, name="b", executable="sh", script=f"echo b >> {marker}",
                      resources=ResourceSpec(ranks=2, threads=1, memory=100, runtime=1)),
        ShellWorkflow(id=3, name="c", executable="sh", depends=["a", "b"],
                      script="exit 1" if fail else f"echo c >> {marker}",
                      resources=ResourceSpec(ranks=1, threads=1, memory=100, runtime=1)),
    ]
    campaign = Campaign(id=1, workflows=workflows, deadline="1h", execution_schema="remote",
                        requested_resources=8)
    return campaign, marker


def _run(campaign, tmp_path, monkeypatch):
    monkeypatch.setenv("SOCM_PILOT_SANDBOX", str(tmp_path / "sandbox"))
    bookkeeper = Bookkeeper(campaign=campaign, policy="time", target_resource="tiger3",
                            deadline=60, enactor="slurm")
    bookkeeper._enactor._poll_interval = 0.1
    runner = threading.Thread(target=bookkeeper.run, daemon=True)
    runner.start()
    runner.join(timeout=60)
    hung = runner.is_alive()
    if hung:
        # Let run() exit, so its threads do not block the test session.
        bookkeeper._campaign["state"] = States.FAILED
        runner.join(timeout=30)
    assert not hung, "campaign did not finish"
    return bookkeeper


def test_campaign_runs_with_dependencies(fake_module, tmp_path, monkeypatch):
    campaign, marker = _campaign(tmp_path)
    bookkeeper = _run(campaign, tmp_path, monkeypatch)

    assert bookkeeper.get_campaign_state() == States.DONE
    assert set(bookkeeper.get_workflows_state().values()) == {States.DONE}
    lines = marker.read_text().split()
    assert sorted(lines[:2]) == ["a", "b"] and lines[2] == "c"
    assert all(execid.startswith("4242.") for execid in bookkeeper._workflows_execids.values())
    assert (fake_module / "scancel.log").read_text().split() == ["4242"]
    # The tier planned for the 60-minute deadline.
    assert "#SBATCH --qos=test\n" in (fake_module / "last.sbatch").read_text()


def test_failed_workflow_fails_campaign(fake_module, tmp_path, monkeypatch):
    campaign, _ = _campaign(tmp_path, fail=True)
    bookkeeper = _run(campaign, tmp_path, monkeypatch)

    assert bookkeeper.get_campaign_state() == States.FAILED
    assert bookkeeper.get_workflows_state()[3] == States.FAILED


def test_rejected_pilot_job_fails_campaign(fake_slurm, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_SBATCH_FAIL", "Invalid account")
    campaign, marker = _campaign(tmp_path)
    bookkeeper = _run(campaign, tmp_path, monkeypatch)

    assert bookkeeper.get_campaign_state() == States.FAILED
    assert set(bookkeeper.get_workflows_state().values()) == {States.NEW}
    assert not marker.exists()
